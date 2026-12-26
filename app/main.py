"""FastAPI application entry point."""

from fastapi import FastAPI

from app.api import bookings, clinics, services, webhooks
from app.core.config import get_settings


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings = get_settings()

    application = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        description=(
            "Multi-tenant AI dental receptionist backend supporting appointment booking, "
            "rescheduling, cancellation, and English/Hinglish patient conversations."
        ),
        debug=settings.DEBUG,
    )

    @application.get("/health", tags=["System"])
    def health_check() -> dict[str, str]:
        """Basic liveness endpoint."""
        return {
            "status": "ok",
            "app": settings.APP_NAME,
            "version": settings.APP_VERSION,
            "environment": settings.ENVIRONMENT,
            "timezone": settings.TIMEZONE,
        }

    application.include_router(clinics.router)
    application.include_router(services.router)
    application.include_router(bookings.router)
    application.include_router(bookings.clinic_bookings_router)
    application.include_router(webhooks.router)

    return application


app = create_app()
