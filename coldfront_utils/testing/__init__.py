"""Test helpers shared by ColdFront plugins.

Only imported by test suites: `settings` for a plugin's tests/settings.py to build on, `fixtures` as a
pytest plugin, and `tasks` for tests that run django-q tasks. They need pytest and pytest-django,
which a plugin's dev group has; coldfront_utils doesn't depend on them.
"""
