"""Retention step ``sstv_diagnostic_captures`` (SSTV spec §5.8): saved recordings after
``SSTV_DIAG_RETENTION_DAYS`` (default 14), pending/failed leftovers after 1 h — files
included, dry-run counts only, legal hold kept."""

from datetime import timedelta

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from apps.accounts.models import User
from apps.audit import retention
from apps.audit.retention import RetentionConfig, run_retention
from apps.sstv.models import SstvDiagnosticCapture

pytestmark = pytest.mark.django_db

NOW = timezone.now()
S = SstvDiagnosticCapture.State
KEY = "sstv_diagnostic_captures"


def _cfg(enforce=True, batch_size=1000):
    return RetentionConfig(
        now=NOW, audit_days=365, ip_days=90, enforce=enforce, batch_size=batch_size
    )


def _cap(station, age, state=S.DONE, **kw):
    cap = SstvDiagnosticCapture(station=station, state=state, **kw)
    if state == S.DONE:
        cap.audio.save("d.wav", ContentFile(b"RIFF"), save=False)
    cap.save()
    SstvDiagnosticCapture.objects.filter(pk=cap.pk).update(created_at=NOW - age)
    return cap


def _exists(obj):
    return type(obj).objects.filter(pk=obj.pk).exists()


def test_default_is_fourteen_days(settings):
    from django.conf import settings as dj

    assert dj.SSTV_DIAG_RETENTION_DAYS == 14


def test_done_captures_older_than_retention_deleted_with_files(
    station, django_capture_on_commit_callbacks
):
    old = _cap(station, timedelta(days=14, minutes=1))
    young = _cap(station, timedelta(days=13, hours=23))
    name = old.audio.name
    with django_capture_on_commit_callbacks(execute=True):
        result = run_retention(_cfg())
    assert result.errors == []
    assert result.counts[KEY] == 1
    assert not _exists(old) and _exists(young)
    assert not default_storage.exists(name) and default_storage.exists(young.audio.name)


def test_setting_controls_the_days(station, settings):
    settings.SSTV_DIAG_RETENTION_DAYS = 3
    old = _cap(station, timedelta(days=4))
    young = _cap(station, timedelta(days=2))
    assert run_retention(_cfg()).counts[KEY] == 1
    assert not _exists(old) and _exists(young)


@pytest.mark.parametrize("days", [0, -5])
def test_days_below_one_count_as_one(station, settings, days):
    settings.SSTV_DIAG_RETENTION_DAYS = days
    today = _cap(station, timedelta(hours=12))
    old = _cap(station, timedelta(days=2))
    assert run_retention(_cfg()).counts[KEY] == 1
    assert _exists(today) and not _exists(old)


def test_huge_days_do_not_overflow(station, settings):
    settings.SSTV_DIAG_RETENTION_DAYS = 2_000_000_000
    young = _cap(station, timedelta(days=100))
    result = run_retention(_cfg())
    assert result.errors == [] and result.counts[KEY] == 0
    assert _exists(young)


@pytest.mark.parametrize("state", [S.PENDING, S.FAILED])
def test_pending_and_failed_go_after_one_hour(station, state):
    stale = _cap(station, timedelta(hours=1, minutes=1), state=state)
    fresh = _cap(station, timedelta(minutes=59), state=state)
    assert run_retention(_cfg()).counts[KEY] == 1
    assert not _exists(stale) and _exists(fresh)


def test_dry_run_counts_only(station, django_capture_on_commit_callbacks):
    cap = _cap(station, timedelta(days=20))
    failed = _cap(station, timedelta(hours=2), state=S.FAILED)
    with django_capture_on_commit_callbacks(execute=True):
        result = run_retention(_cfg(enforce=False))
    assert result.counts[KEY] == 2
    assert _exists(cap) and _exists(failed)
    assert default_storage.exists(cap.audio.name)


def test_second_run_is_zero_and_batches(station, django_capture_on_commit_callbacks):
    for _ in range(5):
        _cap(station, timedelta(days=20))
    with django_capture_on_commit_callbacks(execute=True):
        assert run_retention(_cfg(batch_size=2)).counts[KEY] == 5
    assert run_retention(_cfg()).counts[KEY] == 0


def test_held_user_captures_are_kept(monkeypatch, station):
    held = User.objects.create_user(username="held", password="x", membership_level="admin")
    monkeypatch.setattr(retention, "held_user_ids", lambda: frozenset({held.pk}))
    kept = _cap(station, timedelta(days=20), created_by=held)
    kept_failed = _cap(station, timedelta(hours=2), state=S.FAILED, created_by=held)
    gone = _cap(station, timedelta(days=20))
    assert run_retention(_cfg()).counts[KEY] == 1
    assert _exists(kept) and _exists(kept_failed) and not _exists(gone)
