"""The test database must tolerate concurrent connections the way production does.

The SSTV handlers write from pool threads (``_BLOB_IO`` in ``apps.control.consumers``)
while the consumers and the tests use the thread-sensitive thread, each with its own
connection. SQLite's shared-cache in-memory database (Django's default for tests) answers
that with an immediate ``database table is locked`` that no busy timeout covers.
"""

import threading

import pytest
from django.db import connection, transaction

from apps.stations.models import Station

pytestmark = pytest.mark.django_db(transaction=True)


class _OpenWrite:
    """A second connection holding an uncommitted write until ``release`` is set."""

    def __init__(self, name):
        self.name = name
        self.written = threading.Event()
        self.release = threading.Event()
        self.error = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            with transaction.atomic():
                Station.objects.create(name=self.name)
                self.written.set()
                assert self.release.wait(10), "never released"
        except BaseException as exc:
            self.error = exc
        finally:
            connection.close()

    def __enter__(self):
        self._thread.start()
        assert self.written.wait(10), self.error
        return self

    def __exit__(self, *exc_info):
        self.release.set()
        self._thread.join(10)
        assert not self._thread.is_alive()
        assert self.error is None


def test_reader_waits_for_an_open_write():
    with _OpenWrite("pending") as other:
        threading.Timer(0.2, other.release.set).start()
        Station.objects.filter(name="pending").exists()  # must not raise
    assert Station.objects.filter(name="pending").exists()


def test_writer_waits_for_an_open_write():
    with _OpenWrite("first") as other:
        threading.Timer(0.2, other.release.set).start()
        with transaction.atomic():  # read, then write: the shape of our row-locking code
            count = Station.objects.count()
            Station.objects.create(name="second")
    # The transactions ran one after the other, so this one saw the other's row.
    assert count == 1
    assert set(Station.objects.values_list("name", flat=True)) == {"first", "second"}
