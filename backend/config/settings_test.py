"""Test settings: run automated tests against in-memory SQLite."""

from .settings import *  # noqa: F401,F403

# Deterministic test-only signing secret. This is not a production fallback.
TICKET_SIGNING_SECRET = "test-only-ticket-signing-secret"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    },
}
