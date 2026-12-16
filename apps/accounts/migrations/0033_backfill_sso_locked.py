"""Stop the storage-limitation clock of accounts that are only locked.

Until 0032 a club-app lock (state "locked") counted as a deactivation: it set
``deactivated_at`` and dropped the push subscriptions. A locked person is still a
member, so for every inactive, not soft-deleted, not yet purged account whose most
recent SSO audit entry carries ``state == "locked"`` the clock is reset and
``sso_locked`` set. Deleted push subscriptions cannot be restored.

Best effort: the old code wrote no audit row for a locked→inactive push that
changed nothing else, so the latest "locked" row can be stale. When an applied
provisioning push for the account arrived after that row (events are kept 7 days),
the account is left alone — the clock keeps running (the privacy-safe side); same
after a later soft-delete or restore (a soft-delete drops the lock). The next push
for the account sets the state authoritatively either way.
"""

from django.db import migrations


def backfill(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    AccountAuditLog = apps.get_model("accounts", "AccountAuditLog")
    ProvisioningEvent = apps.get_model("accounts", "ProvisioningEvent")
    candidates = User.objects.filter(
        is_active=False, deleted_at__isnull=True, personal_data_purged_at__isnull=True
    )
    locked = []
    for pk, sub in candidates.values_list("pk", "oidc_sub").iterator():
        last = (
            AccountAuditLog.objects.filter(target_user_id=pk, details__has_key="state")
            .order_by("-created_at", "-pk")
            .values_list("details", "created_at")
            .first()
        )
        if not last or last[0].get("state") != "locked":
            continue
        later_push = ProvisioningEvent.objects.filter(
            sub__in={sub or str(pk), str(pk)}, outcome="applied", received_at__gt=last[1]
        )
        later_delete = AccountAuditLog.objects.filter(
            target_user_id=pk,
            event_type__in=("user_soft_deleted", "user_restored"),
            created_at__gt=last[1],
        )
        if not later_push.exists() and not later_delete.exists():
            locked.append(pk)
    User.objects.filter(pk__in=locked).update(sso_locked=True, deactivated_at=None)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0032_user_sso_locked")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
