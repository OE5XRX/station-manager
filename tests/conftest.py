import base64
import fcntl
import hashlib
import shutil
import time
import warnings
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from apps.accounts.models import User
from apps.api.models import DeviceKey
from apps.deployments.models import Deployment, DeploymentResult
from apps.monitoring.models import Alert, AlertRule
from apps.stations.models import Station

_LOCALE_DIR = Path(__file__).resolve().parent.parent / "locale"


def _translations_stale():
    for po in _LOCALE_DIR.glob("*/LC_MESSAGES/*.po"):
        mo = po.with_suffix(".mo")
        if not mo.exists() or mo.stat().st_mtime < po.stat().st_mtime:
            return True
    return False


@pytest.fixture(scope="session", autouse=True)
def _compiled_translations():
    """Compile locale/*/LC_MESSAGES/*.po when a .mo is missing or outdated.

    .mo files are gitignored, so a fresh checkout has none. The workers of a
    parallel run take turns: none of them may read a half-written .mo.
    """
    with open(__file__) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _compile_translations()


def _compile_translations():
    """Without msgfmt we only warn: tests that need German then fail visibly
    instead of the whole session aborting.
    """
    if not _translations_stale():
        return
    if shutil.which("msgfmt") is None:
        warnings.warn(
            "msgfmt (gettext) not found; German translations are not compiled "
            "and tests relying on them will fail. Install gettext.",
            stacklevel=1,
        )
        return
    from django.core.management import call_command

    call_command(
        "compilemessages",
        locale=["de"],
        ignore_patterns=[
            ".venv/*",
            "vendor/*",
            "staticfiles/*",
            "node_modules/*",
        ],
        verbosity=0,
    )


@pytest.fixture(autouse=True)
def _reset_active_language():
    """Start and leave every test without an active language.

    ``LocaleMiddleware`` activates the request's language on the thread and,
    as in production, never deactivates it. After a test that requested a
    ``/de/`` page, the next one would otherwise reverse ``/de/`` URLs and
    render German.
    """
    from django.utils import translation

    translation.deactivate()
    yield
    translation.deactivate()


@pytest.fixture(autouse=True)
def _reset_channel_layer():
    """Give every test its own in-memory channel layer.

    The layer is a process-wide singleton, so group memberships and queued
    messages of one test (a consumer it never disconnected) would otherwise
    be visible to the next one.
    """
    from channels.layers import channel_layers

    channel_layers.backends.clear()
    yield


@pytest.fixture(autouse=True)
def _reset_throttle_cache():
    """Start every test with an empty default cache.

    DRF's ScopedRateThrottle ("api-token": 120/min) keys on the user pk and
    lives in the default cache, which survives the per-test DB rollback.
    Users recreated with the same pk across tests would otherwise share one
    throttle bucket and hit 429 in a full-suite run.
    """
    from django.core.cache import cache

    cache.clear()
    yield


def _make_ed25519_keypair():
    """Generate an Ed25519 keypair for tests.

    Returns:
        tuple: (private_key, private_pem_bytes, public_key_b64_str)
    """
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=Encoding.PEM,
        format=PrivateFormat.PKCS8,
        encryption_algorithm=NoEncryption(),
    )
    public_raw = private_key.public_key().public_bytes(
        encoding=Encoding.Raw,
        format=PublicFormat.Raw,
    )
    public_b64 = base64.b64encode(public_raw).decode("ascii")
    return private_key, private_pem, public_b64


def _sign_body(private_key: Ed25519PrivateKey, body_bytes: bytes, timestamp=None):
    """Sign a request body and return signature headers values.

    Returns:
        tuple: (timestamp_str, signature_b64)
    """
    if timestamp is None:
        timestamp = str(time.time())
    else:
        timestamp = str(timestamp)
    body_hash = hashlib.sha256(body_bytes).hexdigest()
    signed_data = f"{timestamp}:{body_hash}".encode()
    signature = private_key.sign(signed_data)
    signature_b64 = base64.b64encode(signature).decode("ascii")
    return timestamp, signature_b64


def device_auth_headers(private_key: Ed25519PrivateKey, station_id: int, body_bytes: bytes = b""):
    """Build the three auth headers for a DeviceKey-authenticated request."""
    timestamp, signature_b64 = _sign_body(private_key, body_bytes)
    return {
        "HTTP_AUTHORIZATION": f"DeviceKey {station_id}",
        "HTTP_X_DEVICE_SIGNATURE": signature_b64,
        "HTTP_X_DEVICE_TIMESTAMP": timestamp,
    }


def _user_with_level(username, password, level):
    """Create a user with the given membership_level."""
    user = User.objects.create_user(username=username, password=password)
    user.membership_level = level
    user.save(update_fields=["membership_level"])
    return user


@pytest.fixture
def admin_user(db):
    return _user_with_level("admin", "testpass123", User.MembershipLevel.ADMIN)


@pytest.fixture
def staff_user(db):
    """A user at the STAFF membership level."""
    return _user_with_level("staff", "testpass123", User.MembershipLevel.STAFF)


@pytest.fixture
def member_user(db):
    return _user_with_level("member", "testpass123", User.MembershipLevel.MEMBER)


@pytest.fixture
def applicant_user(db):
    return _user_with_level("applicant", "testpass123", User.MembershipLevel.APPLICANT)


@pytest.fixture
def station(db):
    return Station.objects.create(name="Test Station", callsign="OE5XRX")


@pytest.fixture
def station_factory(db):
    """Factory producing distinct Station rows (unique names) per call."""
    counter = {"n": 0}

    def _make(**kwargs):
        counter["n"] += 1
        defaults = {
            "name": f"Station {counter['n']}",
            "callsign": f"OE5X{counter['n']:02d}",
        }
        defaults.update(kwargs)
        return Station.objects.create(**defaults)

    return _make


@pytest.fixture
def station_with_key(station):
    """Station with a DeviceKey linked. Returns (station, private_key)."""
    private_key, _, public_b64 = _make_ed25519_keypair()
    DeviceKey.objects.create(
        station=station,
        current_public_key=public_b64,
    )
    return station, private_key


@pytest.fixture
def image_release(db):
    """An ImageRelease marked as latest for qemux86-64."""
    from apps.images.models import ImageRelease

    return ImageRelease.objects.create(
        tag="v1-alpha",
        machine="qemux86-64",
        s3_key="images/v1-alpha/qemux86-64.wic.bz2",
        sha256="a" * 64,
        size_bytes=1000,
        is_latest=True,
        # NEW: make the fixture OTA-ready by default.
        rootfs_s3_key="images/v1-alpha/qemux86-64.rootfs.bz2",
        rootfs_sha256="b" * 64,
        rootfs_size_bytes=500,
    )


@pytest.fixture
def make_station_tag(db):
    """Factory to create StationTag with slug defaulted to slugify(name).

    Mirrors how production flows (admin form + import scripts) generate
    slugs, so tests can't accidentally create tags with names that
    would be rejected by the `<slug:tag_slug>` URL converter.
    """
    from django.utils.text import slugify

    from apps.stations.models import StationTag

    def _make(name, **kwargs):
        kwargs.setdefault("slug", slugify(name))
        return StationTag.objects.create(name=name, **kwargs)

    return _make


@pytest.fixture
def make_rollout_group(db):
    """Factory to create a RolloutGroup with slug defaulted to slugify(name)."""
    from django.utils.text import slugify

    from apps.stations.models import RolloutGroup

    def _make(name, **kwargs):
        kwargs.setdefault("slug", slugify(name))
        return RolloutGroup.objects.create(name=name, **kwargs)

    return _make


@pytest.fixture
def deployment(image_release, station, staff_user):
    """An in-progress Deployment targeting a single station."""
    dep = Deployment.objects.create(
        image_tag=image_release.tag,
        image_channel=image_release.channel,
        target_type=Deployment.TargetType.STATION,
        target_station=station,
        status=Deployment.Status.IN_PROGRESS,
        created_by=staff_user,
    )
    return dep


@pytest.fixture
def deployment_result(deployment, station, image_release):
    """A pending DeploymentResult for the deployment/station pair."""
    return DeploymentResult.objects.create(
        deployment=deployment,
        station=station,
        image_release=image_release,
        status=DeploymentResult.Status.PENDING,
        previous_version="0.9.0",
    )


@pytest.fixture
def offline_alert_rule(db):
    """An active AlertRule for station_offline.

    Uses update_or_create so it coexists with the seed migration
    (apps/monitoring/migrations/0002_seed_default_rules.py) that creates
    this row at session start. defaults= forces the fixture's documented
    values regardless of any per-test mutation from earlier tests in the
    same session — pytest-django's auto-rollback only undoes the test's
    own writes, not migration data.
    """
    rule, _ = AlertRule.objects.update_or_create(
        alert_type=AlertRule.AlertType.STATION_OFFLINE,
        defaults={
            "threshold": 0,
            "severity": AlertRule.Severity.CRITICAL,
            "is_active": True,
            "description": "Station offline check",
        },
    )
    return rule


@pytest.fixture
def cpu_temp_alert_rule(db):
    """The active threshold rule ``cpu.temp_c gte 80`` (converted from the
    legacy cpu_temperature rule by monitoring.0006)."""
    rule, _ = AlertRule.objects.update_or_create(
        alert_type=AlertRule.AlertType.THRESHOLD,
        metric_key="cpu.temp_c",
        operator=AlertRule.Operator.GTE,
        defaults={
            "name": "CPU temperature",
            "threshold": 80.0,
            "aggregate": AlertRule.Aggregate.AVG,
            "duration_seconds": 0,
            "severity": AlertRule.Severity.WARNING,
            "is_active": True,
            "description": "CPU temperature check",
        },
    )
    return rule


@pytest.fixture
def ota_failed_alert_rule(db):
    """An active AlertRule for ota_failed."""
    rule, _ = AlertRule.objects.update_or_create(
        alert_type=AlertRule.AlertType.OTA_FAILED,
        defaults={
            "threshold": 0,
            "severity": AlertRule.Severity.CRITICAL,
            "is_active": True,
            "description": "OTA failure check",
        },
    )
    return rule


@pytest.fixture
def alert(station, offline_alert_rule):
    """An unresolved alert for the station."""
    return Alert.objects.create(
        station=station,
        alert_rule=offline_alert_rule,
        severity=AlertRule.Severity.CRITICAL,
        title=f"Station offline: {station.name}",
        message="Test alert message",
    )


@pytest.fixture
def control_agent_auth(monkeypatch):
    """Bypass Ed25519 verification for AgentControlConsumer in tests."""
    from apps.control import consumers

    async def _ok(self, station, params):
        return True

    monkeypatch.setattr(consumers.AgentControlConsumer, "_verify_agent", _ok)


@pytest.fixture
def audio_agent_auth(monkeypatch):
    """Bypass Ed25519 verification for AgentAudioConsumer in tests."""
    from apps.audio import consumers

    async def _ok(self, station, params):
        return True

    monkeypatch.setattr(consumers.AgentAudioConsumer, "_verify_agent", _ok)


# --- user/automation API permission-matrix fixtures (Phase 3) ---
@pytest.fixture
def api_topology(db):
    """Two regions/stations ('in' = scoped user may see, 'out' = not) plus a
    user at every role. Mirrors tests/test_api_read_fixtures.topology so read
    and write matrix tests share one shape."""
    from apps.stations.models import Region, RegionAssignment, Station, StationAssignment

    region_in = Region.objects.create(name="In", slug="in")
    region_out = Region.objects.create(name="Out", slug="out")
    station_in = Station.objects.create(name="S-in", callsign="OE1AAA", region=region_in)
    station_out = Station.objects.create(name="S-out", callsign="OE1BBB", region=region_out)
    admin = _user_with_level("api_admin", "x", User.MembershipLevel.ADMIN)
    staff = _user_with_level("api_staff", "x", User.MembershipLevel.STAFF)
    region_mgr = _user_with_level("api_rmgr", "x", User.MembershipLevel.MEMBER)
    RegionAssignment.objects.create(user=region_mgr, region=region_in, role="manager")
    station_user = _user_with_level("api_suser", "x", User.MembershipLevel.MEMBER)
    StationAssignment.objects.create(user=station_user, station=station_in, role="maintainer")
    applicant = _user_with_level("api_appl", "x", User.MembershipLevel.APPLICANT)
    return {
        "region_in": region_in,
        "region_out": region_out,
        "station_in": station_in,
        "station_out": station_out,
        "admin": admin,
        "staff": staff,
        "region_mgr": region_mgr,
        "station_user": station_user,
        "applicant": applicant,
    }


@pytest.fixture
def bearer():
    """Return a factory: bearer(user) -> token-authenticated APIClient."""
    from rest_framework.test import APIClient

    from apps.api.models import PersonalAccessToken

    def _make(user):
        _, raw = PersonalAccessToken.issue(user=user, name="test")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        return client

    return _make


@pytest.fixture
def anon_client():
    from rest_framework.test import APIClient

    return APIClient()


@pytest.fixture
def require_postgres(db):
    """Skip unless the test DB is PostgreSQL (history partitioning tests).

    The normal suite runs on SQLite; the ``test-history-postgres`` CI job runs
    ``tests/test_history_*.py`` with ``config.settings.test_postgres``.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        pytest.skip(
            "requires PostgreSQL (run with DJANGO_SETTINGS_MODULE=config.settings.test_postgres)"
        )


@pytest.fixture(autouse=True)
def _force_login_matches_sso_mode(monkeypatch):
    """``Client.force_login`` picks the first backend with ``get_user``.

    In SSO client mode real sessions of ordinary users come from ``OidcBackend``
    (``EmergencyModelBackend.get_user`` only keeps the emergency account), so
    tests that flip to client mode must log in the same way.
    """
    from django.conf import settings as dj_settings
    from django.test import Client

    original = Client.force_login

    def force_login(self, user, backend=None):
        if backend is None and dj_settings.SSO_MODE == "client":
            from apps.accounts.oidc.sync import is_emergency_account

            if not is_emergency_account(user):
                backend = "apps.accounts.oidc.backends.OidcBackend"
        return original(self, user, backend)

    monkeypatch.setattr(Client, "force_login", force_login)
