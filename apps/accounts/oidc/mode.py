"""SSO mode switch. Read at runtime (never cached) so tests can override it."""

from django.conf import settings


def is_client_mode() -> bool:
    return settings.SSO_MODE == "client"
