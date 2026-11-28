"""Local PostgreSQL-only test harness with the normal isolated provider placeholders."""
import os

from .test_settings import *  # noqa: F401,F403

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("ARTISAN_TEST_PG_DB", "artisan_dev"),
        "USER": os.environ.get("ARTISAN_TEST_PG_USER", os.environ.get("USER", "")),
        "PASSWORD": os.environ.get("ARTISAN_TEST_PG_PASSWORD", ""),
        "HOST": os.environ.get("ARTISAN_TEST_PG_HOST", ""),
        "PORT": os.environ.get("ARTISAN_TEST_PG_PORT", ""),
    }
}
