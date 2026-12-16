"""Stop the storage-limitation clock of accounts that are only locked.

Until 0032 a club-app lock (state "locked") counted as a deactivation: it set
``deactivated_at`` and dropped the push subscriptions. A locked person is still a
member, so for every inactive, not soft-deleted, not yet purged account whose most
recent SSO audit entry carries ``state == "locked"`` the clock is reset and
``sso_locked`` set. Deleted push subscriptions cannot be restored.
"""

from django.db import migrations


def backfill(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    AccountAuditLog = apps.get_model("accounts", "AccountAuditLog")
    candidates = User.objects.filter(
        is_active=False, deleted_at__isnull=True, personal_data_purged_at__isnull=True
    )
    locked = []
    for pk in candidates.values_list("pk", flat=True).iterator():
        last = (
            AccountAuditLog.objects.filter(target_user_id=pk, details__has_key="state")
            .order_by("-created_at", "-pk")
            .values_list("details", flat=True)
            .first()
        )
        if last and last.get("state") == "locked":
            locked.append(pk)
    User.objects.filter(pk__in=locked).update(sso_locked=True, deactivated_at=None)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0032_user_sso_locked")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
