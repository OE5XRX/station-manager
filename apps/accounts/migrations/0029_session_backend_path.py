"""Re-point stored sessions from ``ModelBackend`` to ``EmergencyModelBackend``.

``AUTHENTICATION_BACKENDS`` replaced Django's ``ModelBackend`` by
``apps.accounts.oidc.backends.EmergencyModelBackend``. Django resolves a
session's user through the backend path stored in it
(``_auth_user_backend``); a path that is no longer configured makes every
existing session anonymous, i.e. the deploy would log everyone out.
"""


from django.conf import settings
from django.db import migrations

OLD = "django.contrib.auth.backends.ModelBackend"
NEW = "apps.accounts.oidc.backends.EmergencyModelBackend"
DB_ENGINES = (
    "django.contrib.sessions.backends.db",
    "django.contrib.sessions.backends.cached_db",
)


def _rewrite(apps, old, new):
    if settings.SESSION_ENGINE not in DB_ENGINES:
        return
    from django.contrib.sessions.backends.db import SessionStore

    Session = apps.get_model("sessions", "Session")
    store = SessionStore()
    for row in Session.objects.all().iterator():
        try:
            data = store.decode(row.session_data)
        except Exception:  # noqa: BLE001 - undecodable sessions are left alone
            continue
        if not isinstance(data, dict) or data.get("_auth_user_backend") != old:
            continue
        data["_auth_user_backend"] = new
        row.session_data = store.encode(data)
        row.save(update_fields=["session_data"])


def forwards(apps, schema_editor):
    _rewrite(apps, OLD, NEW)


def backwards(apps, schema_editor):
    _rewrite(apps, NEW, OLD)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0028_provisioningevent"),
        ("sessions", "0001_initial"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
