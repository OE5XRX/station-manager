"""System checks for SSO client mode (no-ops in provider mode)."""

from django.conf import settings
from django.core.checks import Error, Tags, Warning, register

from apps.accounts.oidc.mode import is_client_mode


@register(Tags.security)
def check_sso_client_config(app_configs, **kwargs):
    if not is_client_mode():
        return []
    messages = []
    if not settings.OIDC_RP_CLIENT_ID or not settings.OIDC_RP_CLIENT_SECRET:
        messages.append(
            Error(
                "SSO client mode needs OIDC_RP_CLIENT_ID and OIDC_RP_CLIENT_SECRET.",
                id="accounts.E101",
            )
        )
    if not settings.SSO_PROVISIONING_SECRET:
        messages.append(
            Error(
                "SSO client mode needs SSO_PROVISIONING_SECRET.",
                id="accounts.E102",
            )
        )
    if not settings.EMERGENCY_ADMIN_USERNAME:
        messages.append(
            Warning(
                "EMERGENCY_ADMIN_USERNAME is empty: there is no password-login "
                "fallback if the SSO is down.",
                id="accounts.W103",
            )
        )
    return messages
