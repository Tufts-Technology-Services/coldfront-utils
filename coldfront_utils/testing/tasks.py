"""Helpers for tests that run django-q tasks."""

from datetime import timedelta
from unittest import mock

from django.utils import timezone
from django_q.conf import Conf
from django_q.models import Schedule
from django_q.scheduler import scheduler


def run_due_schedules():
    """Run every schedule now, the way a cluster's scheduler would, in this process (sync mode)."""
    Schedule.objects.update(next_run=timezone.now() - timedelta(minutes=1))
    with mock.patch.object(Conf, "SYNC", True):
        scheduler()
