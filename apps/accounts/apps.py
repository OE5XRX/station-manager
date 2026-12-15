from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.accounts"
    verbose_name = _("Accounts")

    def ready(self):
        from django.contrib.auth.signals import user_logged_in

        from apps.accounts.oidc.emergency import on_user_logged_in

        from . import checks  # noqa: F401  (registers the system checks)

        user_logged_in.connect(on_user_logged_in, dispatch_uid="emergency_login_audit")
