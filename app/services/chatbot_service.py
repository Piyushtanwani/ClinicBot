"""Platform-independent AI dental receptionist chatbot service.

Flow:
    Message -> Gemini intent extraction -> Python conversation workflow
    -> Existing clinic/booking services -> PostgreSQL -> ChatbotResponse

This module contains zero Telegram, WhatsApp, or FastAPI code.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.gemini_service import GeminiAIService
from app.models import Appointment, AppointmentStatus, Clinic, Patient, Service
from app.schemas.booking import AppointmentCreate, AppointmentReschedule, PatientInput
from app.schemas.chatbot import (
    ChatbotRequest,
    ChatbotResponse,
    ChatIntent,
    ConfirmationIntent,
    ParsedPatientIntent,
)
from app.services import booking_service, clinic_service, conversation_service
from app.services.booking_service import (
    BookingConflictError,
    find_available_dentist,
    validate_slot_within_clinic_hours,
)
from app.services.clinic_service import InvalidOperationError, ResourceNotFoundError

WEEKDAY_NAMES = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]


class ChatbotService:
    """Orchestrates multi-turn English/Hinglish conversations for any clinic."""

    def __init__(self, ai_service: GeminiAIService) -> None:
        self.ai_service = ai_service

    def handle_message(
        self,
        db: Session,
        request: ChatbotRequest,
        *,
        now: datetime | None = None,
    ) -> ChatbotResponse:
        """Process one incoming message within an explicit clinic context."""
        try:
            clinic = clinic_service.get_clinic(db, request.clinic_id)
        except ResourceNotFoundError:
            return ChatbotResponse(
                reply="Sorry, this clinic could not be found.",
                status="error",
            )

        if not clinic.is_active:
            return ChatbotResponse(
                reply=f"Sorry, {clinic.name} is currently unavailable.",
                status="error",
            )

        clinic_tz = ZoneInfo(clinic.timezone)
        now_utc = (
            now.astimezone(timezone.utc)
            if now is not None and now.tzinfo is not None
            else (
                now.replace(tzinfo=timezone.utc)
                if now is not None
                else datetime.now(timezone.utc)
            )
        )
        now_local = now_utc.astimezone(clinic_tz)

        services = clinic_service.list_services(db, clinic.id)
        session = conversation_service.get_or_create_session(
            db,
            clinic_id=clinic.id,
            platform=request.platform,
            external_user_id=request.external_user_id,
        )
        state = dict(session.conversation_state or {})

        parsed = self.ai_service.extract_intent(
            request.message,
            clinic_name=clinic.name,
            current_date_iso=now_local.date().isoformat(),
            available_services=[s.name for s in services],
            conversation_state=state,
        )

        # 1. If awaiting explicit confirmation, handle confirm/decline first.
        if state.get("status") == "awaiting_confirmation":
            return self._handle_confirmation(
                db,
                session=session,
                state=state,
                parsed=parsed,
                clinic=clinic,
                request=request,
                now_utc=now_utc,
            )

        # 2. Informational intents always read live PostgreSQL data.
        if parsed.intent in (ChatIntent.ASK_SERVICES, ChatIntent.ASK_PRICE):
            return self._reply_services(clinic, services, parsed.service_name)
        if parsed.intent == ChatIntent.ASK_HOURS:
            return self._reply_hours(clinic)
        if parsed.intent == ChatIntent.GENERAL_QUESTION:
            return self._reply_general(clinic, parsed.reply_hint)

        # 3. Continue an active workflow if the user is supplying missing details.
        active_workflow = state.get("workflow")
        if parsed.intent == ChatIntent.BOOK_APPOINTMENT or (
            active_workflow == "book"
            and parsed.intent
            not in (
                ChatIntent.RESCHEDULE_APPOINTMENT,
                ChatIntent.CANCEL_APPOINTMENT,
            )
        ):
            # If the user explicitly declines during an active booking draft, clear it.
            if (
                active_workflow == "book"
                and parsed.intent != ChatIntent.BOOK_APPOINTMENT
                and parsed.confirmation == ConfirmationIntent.DECLINE
            ):
                conversation_service.clear_state(db, session)
                return ChatbotResponse(
                    reply="Okay, I have cancelled that booking request. Let me know if you need anything else.",
                    status="cancelled_draft",
                )

            # Fallback for bare-name replies (e.g. "Piyush Tanwani") when Gemini
            # returns intent="unknown" and patient_name=None while collecting the name.
            if (
                active_workflow == "book"
                and state.get("service_id")
                and state.get("appointment_date")
                and state.get("appointment_time")
                and not state.get("patient_name")
                and not parsed.patient_name
                and not self._has_booking_fields(parsed)
                and parsed.intent == ChatIntent.UNKNOWN
                and parsed.confirmation == ConfirmationIntent.NONE
            ):
                candidate_name = request.message.strip()
                if 1 <= len(candidate_name) <= 120 and not candidate_name.startswith("/"):
                    parsed = parsed.model_copy(update={"patient_name": candidate_name})

            return self._handle_booking_flow(
                db,
                session=session,
                state=state if active_workflow == "book" else {"workflow": "book"},
                parsed=parsed,
                clinic=clinic,
                services=services,
                clinic_tz=clinic_tz,
                now_utc=now_utc,
            )

        if parsed.intent == ChatIntent.RESCHEDULE_APPOINTMENT or (
            active_workflow == "reschedule" and self._has_reschedule_fields(parsed)
        ):
            return self._handle_reschedule_flow(
                db,
                session=session,
                state=state
                if active_workflow == "reschedule"
                else {"workflow": "reschedule"},
                parsed=parsed,
                clinic=clinic,
                request=request,
                clinic_tz=clinic_tz,
                now_utc=now_utc,
            )

        if parsed.intent == ChatIntent.CANCEL_APPOINTMENT or (
            active_workflow == "cancel" and parsed.appointment_id is not None
        ):
            return self._handle_cancel_flow(
                db,
                session=session,
                state=state if active_workflow == "cancel" else {"workflow": "cancel"},
                parsed=parsed,
                clinic=clinic,
                request=request,
            )

        return ChatbotResponse(
            reply=(
                f"Welcome to {clinic.name}! I'm your AI dental receptionist. I can help you book, reschedule, or cancel "
                "an appointment, or share our services, prices, and opening hours. "
                "How can I help you today?"
            ),
            status="idle",
        )

    # ------------------------------------------------------------------
    # Deterministic command entry point (used by messaging adapters)
    # ------------------------------------------------------------------
    def handle_command(
        self,
        db: Session,
        *,
        clinic_id: int,
        platform: str,
        external_user_id: str,
        command: str,
        now: datetime | None = None,
    ) -> ChatbotResponse:
        """Handle explicit slash commands without bypassing confirmation or ownership rules."""
        try:
            clinic = clinic_service.get_clinic(db, clinic_id)
        except ResourceNotFoundError:
            return ChatbotResponse(
                reply="Sorry, this clinic could not be found.",
                status="error",
            )

        if not clinic.is_active:
            return ChatbotResponse(
                reply=f"Sorry, {clinic.name} is currently unavailable.",
                status="error",
            )

        clinic_tz = ZoneInfo(clinic.timezone)
        now_utc = (
            now.astimezone(timezone.utc)
            if now is not None and now.tzinfo is not None
            else (
                now.replace(tzinfo=timezone.utc)
                if now is not None
                else datetime.now(timezone.utc)
            )
        )
        services = clinic_service.list_services(db, clinic.id)
        session = conversation_service.get_or_create_session(
            db,
            clinic_id=clinic.id,
            platform=platform,
            external_user_id=external_user_id,
        )
        req = ChatbotRequest(
            clinic_id=clinic.id,
            platform=platform,
            external_user_id=external_user_id,
            message=command,
        )

        if command == "/services":
            return self._reply_services(clinic, services, None)
        if command == "/hours":
            return self._reply_hours(clinic)
        if command == "/contact":
            closed = (
                ", ".join(WEEKDAY_NAMES[d] for d in clinic.closed_days)
                if clinic.closed_days
                else "None"
            )
            return ChatbotResponse(
                reply=(
                    f"{clinic.name} contact details:\n"
                    f"- Hours ({clinic.timezone}): "
                    f"{clinic.opening_time.strftime('%H:%M')} - {clinic.closing_time.strftime('%H:%M')}\n"
                    f"- Closed on: {closed}\n"
                    "- Phone & street address are not configured in our database yet. "
                    "You can message me directly here to book, reschedule, or cancel an appointment."
                ),
                status="answered",
            )
        if command == "/mybookings":
            return self._reply_my_bookings(
                db,
                clinic=clinic,
                platform=platform,
                external_user_id=external_user_id,
                now_utc=now_utc,
            )
        if command == "/book":
            conversation_service.update_state(
                db, session, {"workflow": "book", "status": "collecting_info"}
            )
            service_list = ", ".join(s.name for s in services) or "none currently"
            return ChatbotResponse(
                reply=(
                    f"Let's book an appointment at {clinic.name}.\n"
                    f"Which service would you like? Available services: {service_list}."
                ),
                status="collecting_info",
                action="start_booking",
            )
        if command == "/reschedule":
            state: dict[str, Any] = {"workflow": "reschedule", "status": "collecting_info"}
            conversation_service.update_state(db, session, state)
            appt = self._resolve_owned_appointment(db, clinic.id, req, None)
            if isinstance(appt, ChatbotResponse):
                return appt
            state["appointment_id"] = appt.id
            conversation_service.update_state(db, session, state)
            when = appt.start_time.astimezone(clinic_tz).strftime("%Y-%m-%d %H:%M")
            return ChatbotResponse(
                reply=(
                    f"Let's reschedule appointment #{appt.id} "
                    f"({appt.service.name} on {when}).\n"
                    "Which new date and time would you prefer?"
                ),
                status="collecting_info",
                action="start_reschedule",
                appointment_id=appt.id,
            )
        if command == "/cancel":
            state = {"workflow": "cancel", "status": "collecting_info"}
            conversation_service.update_state(db, session, state)
            return self._handle_cancel_flow(
                db,
                session=session,
                state=state,
                parsed=ParsedPatientIntent(intent=ChatIntent.CANCEL_APPOINTMENT),
                clinic=clinic,
                request=req,
            )

        return ChatbotResponse(
            reply="Sorry, I don't recognize that command.",
            status="idle",
        )

    def _reply_my_bookings(
        self,
        db: Session,
        *,
        clinic: Clinic,
        platform: str,
        external_user_id: str,
        now_utc: datetime,
    ) -> ChatbotResponse:
        clinic_tz = ZoneInfo(clinic.timezone)
        upcoming = list(
            db.scalars(
                select(Appointment)
                .join(Patient, Appointment.patient_id == Patient.id)
                .where(
                    Appointment.clinic_id == clinic.id,
                    Appointment.status == AppointmentStatus.CONFIRMED.value,
                    Appointment.start_time >= now_utc,
                    Patient.clinic_id == clinic.id,
                    Patient.platform == platform,
                    Patient.external_user_id == external_user_id,
                )
                .order_by(Appointment.start_time.asc(), Appointment.id.asc())
            ).all()
        )
        if not upcoming:
            return ChatbotResponse(
                reply=(
                    f"You have no upcoming confirmed appointments at {clinic.name}. "
                    "Send /book to schedule one."
                ),
                status="answered",
            )

        lines = [
            (
                f"- #{a.id}: {a.service.name} with {a.dentist.name} on "
                f"{a.start_time.astimezone(clinic_tz).strftime('%Y-%m-%d %H:%M')} "
                f"({a.service.currency} {a.service.price})"
            )
            for a in upcoming
        ]
        return ChatbotResponse(
            reply=f"Your upcoming appointments at {clinic.name}:\n" + "\n".join(lines),
            status="answered",
        )

    # ------------------------------------------------------------------
    # Confirmation handler
    # ------------------------------------------------------------------
    def _handle_confirmation(
        self,
        db: Session,
        *,
        session,
        state: dict[str, Any],
        parsed: ParsedPatientIntent,
        clinic: Clinic,
        request: ChatbotRequest,
        now_utc: datetime,
    ) -> ChatbotResponse:
        if parsed.confirmation == ConfirmationIntent.DECLINE:
            conversation_service.clear_state(db, session)
            return ChatbotResponse(
                reply="Okay, I have cancelled that request. Let me know if you need anything else.",
                status="cancelled_draft",
            )

        if parsed.confirmation != ConfirmationIntent.CONFIRM:
            return ChatbotResponse(
                reply="Please reply 'Yes, confirm' to proceed or 'No' to cancel this request.",
                status="awaiting_confirmation",
            )

        workflow = state.get("workflow")
        if workflow == "book":
            return self._execute_booking(db, session, state, clinic, request, now_utc)
        if workflow == "reschedule":
            return self._execute_reschedule(db, session, state, clinic, request, now_utc)
        if workflow == "cancel":
            return self._execute_cancel(db, session, state, clinic, request)

        conversation_service.clear_state(db, session)
        return ChatbotResponse(
            reply="Sorry, there is no pending request to confirm. How can I help you?",
            status="idle",
        )

    # ------------------------------------------------------------------
    # Booking workflow
    # ------------------------------------------------------------------
    def _handle_booking_flow(
        self,
        db: Session,
        *,
        session,
        state: dict[str, Any],
        parsed: ParsedPatientIntent,
        clinic: Clinic,
        services: list[Service],
        clinic_tz: ZoneInfo,
        now_utc: datetime,
    ) -> ChatbotResponse:
        if parsed.service_name:
            matched = self._match_service(services, parsed.service_name)
            if matched is None:
                service_list = ", ".join(s.name for s in services) or "none"
                return ChatbotResponse(
                    reply=(
                        f"Sorry, we don't offer '{parsed.service_name}' at {clinic.name}. "
                        f"Available services: {service_list}."
                    ),
                    status="collecting_info",
                )
            state["service_id"] = matched.id
            state["service_name"] = matched.name
        if parsed.appointment_date:
            state["appointment_date"] = parsed.appointment_date
        if parsed.appointment_time:
            state["appointment_time"] = parsed.appointment_time
        if parsed.patient_name:
            state["patient_name"] = parsed.patient_name.strip()
        if parsed.phone:
            state["phone"] = parsed.phone.strip()

        state["status"] = "collecting_info"
        conversation_service.update_state(db, session, state)

        if not state.get("service_id"):
            service_list = ", ".join(s.name for s in services) or "none currently"
            return ChatbotResponse(
                reply=f"Which service would you like to book? Available services: {service_list}.",
                status="collecting_info",
            )
        if not state.get("appointment_date"):
            return ChatbotResponse(
                reply="Which date would you prefer for your appointment? (e.g., tomorrow or YYYY-MM-DD)",
                status="collecting_info",
            )
        if not state.get("appointment_time"):
            return ChatbotResponse(
                reply="What time would you prefer? (e.g., 11:00 AM)",
                status="collecting_info",
            )
        if not state.get("patient_name"):
            return ChatbotResponse(
                reply="May I have your full name to prepare the booking?",
                status="collecting_info",
            )

        start_local = self._parse_local_datetime(
            state["appointment_date"], state["appointment_time"], clinic_tz
        )
        if start_local is None:
            state.pop("appointment_date", None)
            state.pop("appointment_time", None)
            conversation_service.update_state(db, session, state)
            return ChatbotResponse(
                reply="I could not understand that date or time. Please share a date (YYYY-MM-DD) and time (HH:MM).",
                status="collecting_info",
            )

        try:
            service = clinic_service.get_service(db, clinic.id, state["service_id"])
            end_local = start_local + timedelta(minutes=service.duration_minutes)
            validate_slot_within_clinic_hours(
                clinic, start_local, end_local, now_utc=now_utc
            )
            find_available_dentist(db, clinic.id, start_local, end_local)
        except (InvalidOperationError, BookingConflictError) as exc:
            state.pop("appointment_time", None)
            conversation_service.update_state(db, session, state)
            return ChatbotResponse(
                reply=f"{exc} Please choose another date or time.",
                status="collecting_info",
            )

        state["status"] = "awaiting_confirmation"
        conversation_service.update_state(db, session, state)

        return ChatbotResponse(
            reply=(
                f"Please confirm your appointment at {clinic.name}:\n"
                f"- Patient: {state['patient_name']}\n"
                f"- Service: {service.name} ({service.duration_minutes} min, {service.currency} {service.price})\n"
                f"- Date & Time: {start_local.strftime('%Y-%m-%d %H:%M')} ({clinic.timezone})\n"
                "Reply 'Yes, confirm' to book or 'No' to cancel."
            ),
            status="awaiting_confirmation",
            action="confirm_booking",
        )

    def _execute_booking(
        self,
        db: Session,
        session,
        state: dict[str, Any],
        clinic: Clinic,
        request: ChatbotRequest,
        now_utc: datetime,
    ) -> ChatbotResponse:
        clinic_tz = ZoneInfo(clinic.timezone)
        start_local = self._parse_local_datetime(
            state["appointment_date"], state["appointment_time"], clinic_tz
        )
        if start_local is None:
            conversation_service.clear_state(db, session)
            return ChatbotResponse(
                reply="The saved date or time was invalid. Please start the booking again.",
                status="error",
            )

        try:
            appt = booking_service.book_appointment(
                db,
                AppointmentCreate(
                    clinic_id=clinic.id,
                    service_id=state["service_id"],
                    patient=PatientInput(
                        name=state["patient_name"],
                        phone=state.get("phone"),
                        platform=request.platform,
                        external_user_id=request.external_user_id,
                    ),
                    start_time=start_local,
                ),
                now=now_utc,
            )
        except (InvalidOperationError, BookingConflictError, ResourceNotFoundError) as exc:
            state["status"] = "collecting_info"
            state.pop("appointment_time", None)
            conversation_service.update_state(db, session, state)
            return ChatbotResponse(
                reply=f"Could not complete the booking: {exc} Please choose another time.",
                status="collecting_info",
            )

        conversation_service.clear_state(db, session)
        return ChatbotResponse(
            reply=(
                f"Your appointment at {clinic.name} is confirmed!\n"
                f"- Appointment ID: #{appt.id}\n"
                f"- Dentist: {appt.dentist.name}\n"
                f"- Service: {appt.service.name} ({appt.service.currency} {appt.service.price})\n"
                f"- Date & Time: {appt.start_time.astimezone(clinic_tz).strftime('%Y-%m-%d %H:%M')}"
            ),
            status="completed",
            action="booked",
            appointment_id=appt.id,
        )

    # ------------------------------------------------------------------
    # Reschedule workflow
    # ------------------------------------------------------------------
    def _handle_reschedule_flow(
        self,
        db: Session,
        *,
        session,
        state: dict[str, Any],
        parsed: ParsedPatientIntent,
        clinic: Clinic,
        request: ChatbotRequest,
        clinic_tz: ZoneInfo,
        now_utc: datetime,
    ) -> ChatbotResponse:
        if parsed.appointment_id is not None:
            state["appointment_id"] = parsed.appointment_id
        if parsed.appointment_date:
            state["appointment_date"] = parsed.appointment_date
        if parsed.appointment_time:
            state["appointment_time"] = parsed.appointment_time

        appt = self._resolve_owned_appointment(
            db, clinic.id, request, state.get("appointment_id")
        )
        if isinstance(appt, ChatbotResponse):
            conversation_service.update_state(db, session, state)
            return appt

        state["appointment_id"] = appt.id
        state["status"] = "collecting_info"
        conversation_service.update_state(db, session, state)

        if not state.get("appointment_date"):
            return ChatbotResponse(
                reply=f"Which new date would you like for appointment #{appt.id}?",
                status="collecting_info",
            )
        if not state.get("appointment_time"):
            return ChatbotResponse(
                reply=f"What new time would you like for appointment #{appt.id}?",
                status="collecting_info",
            )

        start_local = self._parse_local_datetime(
            state["appointment_date"], state["appointment_time"], clinic_tz
        )
        if start_local is None:
            state.pop("appointment_date", None)
            state.pop("appointment_time", None)
            conversation_service.update_state(db, session, state)
            return ChatbotResponse(
                reply="I could not understand the new date or time. Please try again.",
                status="collecting_info",
            )

        try:
            end_local = start_local + timedelta(minutes=appt.service.duration_minutes)
            validate_slot_within_clinic_hours(
                clinic, start_local, end_local, now_utc=now_utc
            )
            find_available_dentist(
                db,
                clinic.id,
                start_local,
                end_local,
                exclude_appointment_id=appt.id,
            )
        except (InvalidOperationError, BookingConflictError) as exc:
            state.pop("appointment_time", None)
            conversation_service.update_state(db, session, state)
            return ChatbotResponse(
                reply=f"{exc} Please choose another date or time.",
                status="collecting_info",
            )

        state["status"] = "awaiting_confirmation"
        conversation_service.update_state(db, session, state)
        old_time = appt.start_time.astimezone(clinic_tz).strftime("%Y-%m-%d %H:%M")
        new_time = start_local.strftime("%Y-%m-%d %H:%M")
        return ChatbotResponse(
            reply=(
                f"Please confirm rescheduling appointment #{appt.id} ({appt.service.name}):\n"
                f"- Current: {old_time}\n"
                f"- New: {new_time} ({clinic.timezone})\n"
                "Reply 'Yes, confirm' to reschedule or 'No' to keep your current appointment."
            ),
            status="awaiting_confirmation",
            action="confirm_reschedule",
            appointment_id=appt.id,
        )

    def _execute_reschedule(
        self,
        db: Session,
        session,
        state: dict[str, Any],
        clinic: Clinic,
        request: ChatbotRequest,
        now_utc: datetime,
    ) -> ChatbotResponse:
        owned = self._resolve_owned_appointment(
            db, clinic.id, request, state.get("appointment_id")
        )
        if isinstance(owned, ChatbotResponse):
            conversation_service.clear_state(db, session)
            return owned

        clinic_tz = ZoneInfo(clinic.timezone)
        start_local = self._parse_local_datetime(
            state["appointment_date"], state["appointment_time"], clinic_tz
        )
        if start_local is None:
            conversation_service.clear_state(db, session)
            return ChatbotResponse(
                reply="The saved date or time was invalid. Please try rescheduling again.",
                status="error",
            )

        try:
            updated = booking_service.reschedule_appointment(
                db,
                owned.id,
                AppointmentReschedule(start_time=start_local),
                clinic_id=clinic.id,
                now=now_utc,
            )
        except (InvalidOperationError, BookingConflictError, ResourceNotFoundError) as exc:
            state["status"] = "collecting_info"
            state.pop("appointment_time", None)
            conversation_service.update_state(db, session, state)
            return ChatbotResponse(
                reply=f"Could not reschedule: {exc} Please choose another time.",
                status="collecting_info",
            )

        conversation_service.clear_state(db, session)
        return ChatbotResponse(
            reply=(
                f"Appointment #{updated.id} has been rescheduled to "
                f"{updated.start_time.astimezone(clinic_tz).strftime('%Y-%m-%d %H:%M')}."
            ),
            status="completed",
            action="rescheduled",
            appointment_id=updated.id,
        )

    # ------------------------------------------------------------------
    # Cancellation workflow
    # ------------------------------------------------------------------
    def _handle_cancel_flow(
        self,
        db: Session,
        *,
        session,
        state: dict[str, Any],
        parsed: ParsedPatientIntent,
        clinic: Clinic,
        request: ChatbotRequest,
    ) -> ChatbotResponse:
        if parsed.appointment_id is not None:
            state["appointment_id"] = parsed.appointment_id

        appt = self._resolve_owned_appointment(
            db, clinic.id, request, state.get("appointment_id")
        )
        if isinstance(appt, ChatbotResponse):
            conversation_service.update_state(db, session, state)
            return appt

        clinic_tz = ZoneInfo(clinic.timezone)
        state["appointment_id"] = appt.id
        state["status"] = "awaiting_confirmation"
        conversation_service.update_state(db, session, state)

        when = appt.start_time.astimezone(clinic_tz).strftime("%Y-%m-%d %H:%M")
        return ChatbotResponse(
            reply=(
                f"Are you sure you want to cancel appointment #{appt.id} "
                f"({appt.service.name} on {when})?\n"
                "Reply 'Yes, confirm' to cancel or 'No' to keep it."
            ),
            status="awaiting_confirmation",
            action="confirm_cancel",
            appointment_id=appt.id,
        )

    def _execute_cancel(
        self,
        db: Session,
        session,
        state: dict[str, Any],
        clinic: Clinic,
        request: ChatbotRequest,
    ) -> ChatbotResponse:
        owned = self._resolve_owned_appointment(
            db, clinic.id, request, state.get("appointment_id")
        )
        if isinstance(owned, ChatbotResponse):
            conversation_service.clear_state(db, session)
            return owned

        try:
            cancelled = booking_service.cancel_appointment(
                db, owned.id, clinic_id=clinic.id
            )
        except (InvalidOperationError, ResourceNotFoundError) as exc:
            conversation_service.clear_state(db, session)
            return ChatbotResponse(
                reply=f"Could not cancel appointment: {exc}",
                status="error",
            )

        conversation_service.clear_state(db, session)
        return ChatbotResponse(
            reply=f"Your appointment #{cancelled.id} at {clinic.name} has been cancelled.",
            status="completed",
            action="cancelled",
            appointment_id=cancelled.id,
        )

    # ------------------------------------------------------------------
    # Ownership & info helpers
    # ------------------------------------------------------------------
    def _resolve_owned_appointment(
        self,
        db: Session,
        clinic_id: int,
        request: ChatbotRequest,
        appointment_id: int | None,
    ) -> Appointment | ChatbotResponse:
        stmt = (
            select(Appointment)
            .join(Patient, Appointment.patient_id == Patient.id)
            .where(
                Appointment.clinic_id == clinic_id,
                Appointment.status == AppointmentStatus.CONFIRMED.value,
                Patient.clinic_id == clinic_id,
                Patient.platform == request.platform,
                Patient.external_user_id == request.external_user_id,
            )
            .order_by(Appointment.start_time.asc())
        )
        if appointment_id is not None:
            appt = db.scalar(stmt.where(Appointment.id == appointment_id))
            if appt is None:
                return ChatbotResponse(
                    reply="I could not find an active appointment with that ID under your account at this clinic.",
                    status="error",
                )
            return appt

        owned_list = list(db.scalars(stmt).all())
        if not owned_list:
            return ChatbotResponse(
                reply="I could not find any upcoming confirmed appointments under your account at this clinic.",
                status="error",
            )
        if len(owned_list) > 1:
            options = ", ".join(f"#{a.id}" for a in owned_list)
            return ChatbotResponse(
                reply=f"You have multiple confirmed appointments ({options}). Please specify the appointment ID.",
                status="collecting_info",
            )
        return owned_list[0]

    def _reply_services(
        self,
        clinic: Clinic,
        services: list[Service],
        service_name: str | None,
    ) -> ChatbotResponse:
        if not services:
            return ChatbotResponse(
                reply=f"{clinic.name} currently has no active services listed.",
                status="answered",
            )
        if service_name:
            matched = self._match_service(services, service_name)
            if matched is not None:
                return ChatbotResponse(
                    reply=(
                        f"{matched.name} at {clinic.name} takes {matched.duration_minutes} minutes "
                        f"and costs {matched.currency} {matched.price}."
                    ),
                    status="answered",
                )
        lines = [
            f"- {s.name}: {s.duration_minutes} min, {s.currency} {s.price}"
            for s in services
        ]
        return ChatbotResponse(
            reply=f"Services at {clinic.name}:\n" + "\n".join(lines),
            status="answered",
        )

    def _reply_hours(self, clinic: Clinic) -> ChatbotResponse:
        closed = (
            ", ".join(WEEKDAY_NAMES[d] for d in clinic.closed_days)
            if clinic.closed_days
            else "None"
        )
        return ChatbotResponse(
            reply=(
                f"{clinic.name} hours ({clinic.timezone}): "
                f"{clinic.opening_time.strftime('%H:%M')} - {clinic.closing_time.strftime('%H:%M')}. "
                f"Closed on: {closed}."
            ),
            status="answered",
        )

    def _reply_general(
        self, clinic: Clinic, reply_hint: str | None
    ) -> ChatbotResponse:
        note = reply_hint.strip() if reply_hint else ""
        disclaimer = (
            "Please note that I cannot diagnose dental conditions—for personalized advice, "
            f"please consult a dentist at {clinic.name}."
        )
        reply = f"{note} {disclaimer}".strip()
        return ChatbotResponse(reply=reply, status="answered")

    @staticmethod
    def _match_service(services: list[Service], name: str) -> Service | None:
        target = name.strip().lower()
        for service in services:
            if target == service.slug.lower() or target == service.name.lower():
                return service
        for service in services:
            if target in service.name.lower() or service.slug.lower() in target:
                return service
        return None

    @staticmethod
    def _parse_local_datetime(
        date_str: str, time_str: str, clinic_tz: ZoneInfo
    ) -> datetime | None:
        try:
            d = date.fromisoformat(date_str)
            t = time.fromisoformat(time_str)
            return datetime.combine(d, t, tzinfo=clinic_tz)
        except ValueError:
            return None

    @staticmethod
    def _has_booking_fields(parsed: ParsedPatientIntent) -> bool:
        return any(
            [
                parsed.service_name,
                parsed.appointment_date,
                parsed.appointment_time,
                parsed.patient_name,
                parsed.phone,
            ]
        )

    @staticmethod
    def _has_reschedule_fields(parsed: ParsedPatientIntent) -> bool:
        return any(
            [
                parsed.appointment_id is not None,
                parsed.appointment_date,
                parsed.appointment_time,
            ]
        )
