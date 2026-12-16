"""coldfront_utils.testing.settings: ColdFront's settings, made safe and fast for a test run."""

import importlib

import pytest

from coldfront_utils.testing import settings as shared_settings


@pytest.fixture(scope="module")
def test_settings():
    """The module as it was written: this suite's own settings import it, and Django's test runner then
    edits the DATABASES dict they share in place."""
    return importlib.reload(shared_settings)


def test_the_database_is_in_memory_whatever_db_url_says(test_settings):
    assert test_settings.DATABASES == {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}


def test_passwords_use_a_fast_hasher(test_settings):
    assert test_settings.PASSWORD_HASHERS == ["django.contrib.auth.hashers.MD5PasswordHasher"]


def test_mail_stays_in_memory(test_settings):
    assert test_settings.EMAIL_BACKEND == "django.core.mail.backends.locmem.EmailBackend"


def test_the_cache_is_private_to_the_process(test_settings):
    assert test_settings.CACHES == {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def test_debug_is_off_whatever_the_environment_says(test_settings):
    assert test_settings.DEBUG is False


def test_coldfronts_own_settings_come_through(test_settings):
    assert "coldfront.core.project" in test_settings.INSTALLED_APPS
    assert test_settings.ROOT_URLCONF == "coldfront.config.urls"
