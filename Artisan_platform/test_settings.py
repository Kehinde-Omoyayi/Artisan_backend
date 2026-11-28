"""Isolated API test settings; never reads live provider values from the environment."""
import os
from cryptography.fernet import Fernet

_test_values = {
    "ENVIRONMENT": "test",
    "DEBUG": "true",
    "SECRET_KEY": "test-only-key-do-not-use-in-production",
    "ALLOWED_HOSTS": "localhost,127.0.0.1,testserver",
    "CSRF_TRUSTED_ORIGINS": "http://localhost,http://127.0.0.1",
    "DB_ENGINE": "sqlite",
    "REDIS_URL": "redis://127.0.0.1:6379/0",
    "USE_S3": "false",
    "MONO_SECRET_KEY": "test-only-placeholder",
    "KYC_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
    "FLW_API_BASE_URL": "https://flutterwave.example.test/v3",
    "FLW_SECRET_KEY": "test-only-placeholder",
    "FLW_PUBLIC_KEY": "test-only-placeholder",
    "FLW_SECRET_HASH": "test-only-placeholder",
    "FLW_REDIRECT_URL": "http://localhost/payments/callback",
    "FLW_TRANSFER_CALLBACK_URL": "http://localhost/payments/transfer",
    "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
}
os.environ.update(_test_values)
del _test_values

from .api_settings import *  # noqa: F401,F403,E402

# File-backed SQLite (test_db.sqlite3, created and removed by the test runner)
# instead of a shared in-memory database: it exercises the same WAL +
# busy_timeout configuration the local development database uses, and it is the
# only configuration under which cross-thread writers observe production-like
# locking behaviour. The shared in-memory cache fails threads instantly with
# SQLITE_LOCKED, which no amount of busy_timeout can wait out.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
        # SQLite's test database is in-memory shared-cache by default, which
        # fails cross-thread writers with SQLITE_LOCKED. Pin a file instead.
        "TEST": {"NAME": BASE_DIR / "test_db.sqlite3"},
        "OPTIONS": {"timeout": 20},
    }
}
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "api-package-test-cache",
    }
}
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
