"""System checks for django-q settings that undermine grouping tasks into runs.

A task queued while another is running gets the running task's id as its group, so the tasks a
command or request sets off form a run. These checks warn when django-q is set up in a way that
breaks runs apart or hides part of them.
"""

from django.core import checks as django_checks
from django_q.conf import Conf

from .broker import broker_is_redis


def save_limit_warning() -> str | None:
    """The warning about django-q's save_limit, or None when it's 0, keeping every task.

    This is the one place the words live: the system check uses it, and so can a page that shows
    runs.
    """
    limit = Conf.SAVE_LIMIT
    if limit == 0:
        return None
    if limit < 0:
        text = (
            f"django-q's save_limit is {limit}, so successful tasks aren't saved at all: a run shows only "
            "its failures, which appear without the tasks that queued them."
        )
    else:
        text = (
            f"django-q's save_limit is {limit}, so once {limit} successful tasks are saved, each new one "
            "deletes the oldest. It deletes tasks one at a time, not whole runs, so it can delete the task "
            "that started a run and keep the tasks it queued, leaving them orphaned."
        )
    if limit > 0 and Conf.SAVE_LIMIT_PER == "group":
        text += (
            ' And because save_limit_per is "group", each task\'s children are counted as a group of '
            f"their own, which rarely reaches {limit}, so runs are hardly ever pruned and the task "
            "table keeps growing."
        )
    text += " Set save_limit to 0 instead, and prune with an age-based cleanup that deletes whole runs."
    return text


@django_checks.register()
def check_save_limit(app_configs, **kwargs):
    """W001: django-q prunes successful tasks one at a time, or saves none, splitting runs."""
    text = save_limit_warning()
    if text is None:
        return []
    return [
        django_checks.Warning(
            text,
            hint=(
                'Set Q_CLUSTER["save_limit"] = 0 so django-q keeps every task, and schedule an age-based '
                "cleanup that deletes whole runs."
            ),
            id="coldfront_utils.task_context.W001",
        )
    ]


@django_checks.register()
def check_broker(app_configs, **kwargs):
    """W002: django-q's broker isn't Redis, so there are no markers for queued and running tasks."""
    if broker_is_redis():
        return []
    return [
        django_checks.Warning(
            "django-q's broker isn't Redis. Queued and running tasks are shown from markers kept in "
            "the broker's Redis, so with this broker there are none, and queued and running tasks "
            "can't be shown; only finished ones can.",
            hint=(
                "Use django-q's Redis broker: remove orm, sqs, mongo, iron_mq and broker_class from "
                'Q_CLUSTER and set Q_CLUSTER["redis"] (or "django_redis"). A custom broker_class '
                "counts if it subclasses django_q.brokers.redis_broker.Redis."
            ),
            id="coldfront_utils.task_context.W002",
        )
    ]
