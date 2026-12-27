"""Django settings for X Pistol 2.0 backend (Phase 1 skeleton).

Security notes:
- SECRET_KEY must come from the environment in production; the default here is
  only for local tests and the sandbox.
- DEBUG defaults to False; enable explicitly for development.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-local-dev-only-key-change-me",
)

DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"

# Real hostnames are set per environment; tests use testserver.
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

INSTALLED_APPS = [
    "daphne",  # at top so runserver uses ASGI
    "django.contrib.admin",
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "channels",
    "core",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

ROOT_URLCONF = "xpistol.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    },
]

# Custom user model (staff/admin logins; end-user identity is XAccount).
AUTH_USER_MODEL = "core.User"

ASGI_APPLICATION = "xpistol.asgi.application"
WSGI_APPLICATION = "xpistol.wsgi.application"

# Phase 1 default: local Postgres in Docker (docker-compose.yml at repo root).
# Falls back to SQLite so `pytest` works in the sandbox without Docker.
if os.environ.get("DATABASE_URL"):
    import dj_database_url  # noqa: F401  (see requirements.txt)
    DATABASES = {"default": dj_database_url.config(
        default=os.environ["DATABASE_URL"], conn_max_age=60)}
elif os.environ.get("PGHOST"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("PGDATABASE", "xpistol"),
            "USER": os.environ.get("PGUSER", "xpistol"),
            "PASSWORD": os.environ.get("PGPASSWORD", "xpistol"),
            "HOST": os.environ.get("PGHOST", "db"),
            "PORT": os.environ.get("PGPORT", "5432"),
            "CONN_MAX_AGE": 60,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# Channels layer: in-memory for tests/dev single process; Redis for production
# (docker-compose runs Redis next to the app containers).
if os.environ.get("REDIS_URL"):
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {"hosts": [os.environ["REDIS_URL"]]},
        },
    }
else:
    CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
    }

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# WhiteNoise serves /static/ (Django Admin assets) from STATIC_ROOT with
# far-future caching and compression — no external CDN, no nginx needed.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- X Pistol domain settings ------------------------------------------------
# Rate / retention limits from the Phase 0 report.
XP_SHOT_RATE_PER_MINUTE = 30          # per sender
XP_SHOT_RATE_PER_HOUR_PAIR = 5        # per (sender, target) pair
XP_SHOT_PER_TWEET_PER_DAY = 1         # per (sender, tweet) — announced-by-client id
XP_RETENTION_DAYS = 30                # ShotEvent TTL
XP_PENDING_MAX_ATTEMPTS = 3           # worker attempts before a PendingShot dies
# Registration (Phase 2): proof-of-post code lifetime and attempt throttle.
XP_REG_CODE_TTL_MINUTES = 15
XP_REG_MAX_ATTEMPTS_PER_HOUR = 5
# Per-IP cap across ALL handles (oEmbed abuse guard; the pair cap above is
# per (handle, IP), so a stranger cannot lock out someone else's handle).
XP_REG_MAX_STARTS_PER_IP_PER_HOUR = 15
# App-issued tokens (Phase 2).
XP_ACCESS_TOKEN_MINUTES = 15
XP_REFRESH_TOKEN_DAYS = 30
# WebSocket tickets (Phase 4): single-use, consumed at connect.
XP_WS_TICKET_TTL_SECONDS = 60
