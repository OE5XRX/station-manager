"""Create the emergency admin account or reset its password.

``manage.py emergency_admin --username NAME [--password-stdin]``
"""

import getpass
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import AccountAuditLog, User

MIN_PASSWORD_LENGTH = 24


class Command(BaseCommand):
    help = "Create the local emergency admin (EMERGENCY_ADMIN_USERNAME) or set its password."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True)
        parser.add_argument(
            "--password-stdin", action="store_true", help="Read the password from stdin."
        )

    def handle(self, *args, **options):
        username = options["username"]
        configured = settings.EMERGENCY_ADMIN_USERNAME
        if not configured or username != configured:
            raise CommandError("--username must equal the configured EMERGENCY_ADMIN_USERNAME.")
        if User.objects.filter(username=username, deleted_at__isnull=False).exists():
            raise CommandError(
                "A soft-deleted account with this username exists - purge or rename it first."
            )
        user = User.objects.filter(username=username).first()
        if user is not None and user.oidc_sub is not None:
            raise CommandError("This account is linked to the club app (oidc_sub) - refusing.")
        password = self._read_password(options["password_stdin"])
        if len(password) < MIN_PASSWORD_LENGTH:
            raise CommandError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
        if user is None:
            user = User(username=username)
            created = True
        else:
            created = False
        user.membership_level = User.MembershipLevel.ADMIN
        user.oidc_sub = None
        user.is_active = True
        user.set_password(password)
        user.save()
        AccountAuditLog.log(
            event_type=AccountAuditLog.EventType.PASSWORD_CHANGED,
            target_user=user,
            message="Emergency admin password " + ("set (created)" if created else "reset"),
        )
        self.stdout.write(f"Emergency admin {'created' if created else 'updated'}.")

    def _read_password(self, from_stdin):
        if from_stdin:
            return sys.stdin.readline().rstrip("\r\n")
        first = getpass.getpass("Password: ")
        if first != getpass.getpass("Password (again): "):
            raise CommandError("Passwords do not match.")
        return first
