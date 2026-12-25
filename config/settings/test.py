"""Test settings — uses SQLite for fast local testing without PostgreSQL."""

import os

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

os.environ.setdefault("DJANGO_SECRET_KEY", "test-secret-key-not-for-production")

from .base import *  # noqa: E402, F401, F403
from .base import OAUTH2_PROVIDER  # noqa: E402

DEBUG = True

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

ALLOWED_HOSTS = ["*"]

# In-memory, but not Django's default shared-cache database: there, a connection that meets
# another one's open write fails at once ("database table is locked"), and no busy timeout
# applies. Consumers write from pool threads while the tests read on another connection, so
# that made tests flaky. SQLite's memdb VFS shares the database between connections with
# ordinary locking: they wait for each other. IMMEDIATE lets read-then-write transactions
# queue as well, instead of failing when they upgrade their lock.
# The price: an open transaction blocks every other connection (for up to ``timeout``), so a
# test that uses the database from another thread needs django_db(transaction=True) and must
# not wait for that thread inside atomic().
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
        "OPTIONS": {"timeout": 30, "transaction_mode": "IMMEDIATE"},
        # Django recognises in-memory databases by "mode=memory" in the name; SQLite ignores
        # the unknown "django" parameter (a real mode=memory would be private per connection).
        "TEST": {"NAME": "file:/station-manager-test?vfs=memdb&django=mode=memory"},
    }
}

AUTH_PASSWORD_VALIDATORS = []

SECURE_CSP = None

# Privacy-ack gate off by default so the existing suite is unaffected;
# tests that exercise the gate opt in via ``settings.PRIVACY_POLICY_VERSION``.
PRIVACY_POLICY_VERSION = 0

# Use simple static file storage for tests (no manifest)
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.InMemoryStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

# Faster password hashing for tests
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

# In-memory RSA key for tests — no filesystem dependency, so the
# suite runs in any environment without setup_oidc_keys having been
# called first. Imports are hoisted to the module top so ruff E402
# (module-level imports not at top of file) stays clean.
_test_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OAUTH2_PROVIDER["OIDC_RSA_PRIVATE_KEY"] = _test_key.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode()
