"""ColdFront's settings, made safe and fast for a test run.

A plugin's tests/settings.py star-imports this in place of coldfront.config.settings, then adds itself to
INSTALLED_APPS and sets its own settings:

    from coldfront_utils.testing.settings import *  # noqa: F403

    INSTALLED_APPS = [*INSTALLED_APPS, "my_plugin"]  # noqa: F405
"""

from coldfront.config.settings import *  # noqa: F403

# In memory, whatever DB_URL says: ColdFront's settings take the database from it, and in a shell where it
# names a real server, the tests would create their database there.
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}

# a deliberately weak hasher: creating users is much faster, and nothing here checks its strength
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# ColdFront sends through SMTP; a test never should, even outside pytest-django's own override
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# ttl_cache stores through django.core.cache: keep it in this process, whatever a site's settings name
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# ColdFront reads DEBUG from the environment; tests should see what production does
DEBUG = False
