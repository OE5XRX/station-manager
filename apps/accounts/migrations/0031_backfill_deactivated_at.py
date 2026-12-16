"""Start the storage-limitation clock for accounts that are already inactive.

``deactivated_at`` = migration time (never retroactive: the deadline begins with
the deploy). Their push subscriptions go and ``notify_channel`` falls back to
e-mail, exactly as ``User.save()`` does on deactivation. Active users untouched.
"""

from django.db import migrations
from django.utils import timezone


def backfill(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    PushSubscription = apps.get_model("webpush", "PushSubscription")
    inactive = User.objects.filter(is_active=False, deactivated_at__isnull=True)
    PushSubscription.objects.filter(user__in=inactive).delete()
    inactive.update(deactivated_at=timezone.now(), notify_channel="email")


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0030_user_deactivated_at"),
        ("webpush", "0001_initial"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
