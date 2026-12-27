"""WSGI entrypoint (kept for completeness; ASGI is the primary entrypoint)."""
import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "xpistol.settings")
application = get_wsgi_application()
