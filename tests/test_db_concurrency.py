"""Concurrent connections to the test database wait for each other instead of failing.

The SSTV handlers write from pool threads (``_BLOB_IO`` in ``apps.control.consumers``)
while the consumers and the tests use the thread-sensitive thread, each with its own
connection. SQLite's shared-cache in-memory database (Django's default for tests) answers
that with an immediate ``database table is locked`` that no busy timeout covers.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, transaction

from apps.stations.models import Station

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def other_thread():
    """Runs a function on a second thread, i.e. on its own database connection."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        yield pool
        pool.submit(lambda: connection.close()).result(10)  # resolved on that thread


def test_reader_waits_for_an_open_write(other_thread):
    written, release = threading.Event(), threading.Event()

    def write():
        with transaction.atomic():
            Station.objects.create(name="pending")
            written.set()
            assert release.wait(10), "never released"

    writer = other_thread.submit(write)
    assert written.wait(10)
    threading.Timer(0.2, release.set).start()
    assert Station.objects.filter(name="pending").exists()  # waited for the commit
    writer.result(10)


def test_overlapping_read_then_write_transactions_queue(other_thread):
    """Needs ``transaction_mode=IMMEDIATE``: deferred transactions would both read first and
    then fail to upgrade to a write lock."""
    main_read, other_read = threading.Event(), threading.Event()

    def read_then_write():
        assert main_read.wait(10)
        with transaction.atomic():
            count = Station.objects.count()
            other_read.set()
            Station.objects.create(name="second")
        return count

    other = other_thread.submit(read_then_write)
    with transaction.atomic():
        assert Station.objects.count() == 0
        main_read.set()
        assert not other_read.wait(0.5)  # queued behind this transaction
        Station.objects.create(name="first")
    assert other.result(10) == 1  # it ran afterwards and saw this transaction's row
    assert set(Station.objects.values_list("name", flat=True)) == {"first", "second"}
