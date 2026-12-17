"""NetStudio project configuration: settings, URLs, WSGI/ASGI entry points and Celery app."""

from config.celery import app as celery_app

__all__ = ["celery_app"]
