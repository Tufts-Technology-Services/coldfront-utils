"""Short-lived markers for django-q tasks that are queued or running.

django-q saves a Task row only once a task has finished, so nothing in the database says what is
queued or running. These markers fill the gap, for the task report. Each task has one, kept in
django-q's broker Redis while it's in flight, and a set holds the ids in flight.

A marker is written when the task is queued, rewritten when it starts, and removed when it has
finished. Each expires on its own, so a task whose worker was killed doesn't stay in flight for
ever: a queued marker after a day, a running one when the task's timeout is past.

Two kinds of task have no marker. A cached task's result never reaches the Task table, so the
report can't follow it there. A task run with sync=True never waits in the broker: it runs inline
where it's queued, in a test or a task already in flight, so there's nothing to show, and every
plugin's test suite, which runs tasks so, never reaches for a Redis it doesn't have.

Only with django-q's Redis broker: with any other, there are no markers and tasks_in_flight() is
empty. Every failure is logged, never raised: the receivers that call these run in the worker,
where an exception would stop it.
"""

import json
import logging

from django.utils import timezone
from django_q.conf import Conf
from django_q.utils import get_func_repr

logger = logging.getLogger(__name__)

# a task can wait a long time in a backed-up queue, and should stay visible while it does
QUEUED_MARKER_SECONDS = 24 * 60 * 60
# how long a running marker outlives the task's timeout, for the monitor to save the task and clear it
RUNNING_MARKER_MARGIN_SECONDS = 60

MARKER_KEY_SUFFIX = "task_context:marker"
IN_FLIGHT_KEY_SUFFIX = "task_context:in_flight"

# The package key the task's timeout is kept under from when it's queued. The worker takes
# "timeout" out of the package before the task starts, and the running marker's expiry needs it.
TIMEOUT_PACKAGE_KEY = "task_context_timeout"

_connection = None


def _has_no_marker(task: dict) -> bool:
    return bool(task.get("cached") or task.get("sync"))


def broker_connection():
    """The broker's Redis client, or None when django-q's broker isn't Redis.

    Made once per process: django-q's get_broker() opens a new connection each time it's called.
    redis-py's connection pool starts afresh in a process forked from this one.
    """
    global _connection
    from .broker import broker_is_redis

    if not broker_is_redis():
        return None
    if _connection is None:
        from django_q.brokers import get_broker

        _connection = get_broker().connection
    return _connection


def _key_prefix() -> str:
    # beneath the Redis broker's queue, the list it names django_q:<cluster name>:q
    return f"django_q:{Conf.CLUSTER_NAME}:q:"


def marker_key(task_id: str) -> str:
    return f"{_key_prefix()}{MARKER_KEY_SUFFIX}:{task_id}"


def in_flight_key() -> str:
    return f"{_key_prefix()}{IN_FLIGHT_KEY_SUFFIX}"


def _marker_for(task: dict, state: str) -> dict:
    queued = task.get("started")
    return {
        "id": task.get("id"),
        "name": task.get("name"),
        "func": get_func_repr(task.get("func")),
        "group": task.get("group"),
        "acting_user": task.get("acting_user"),
        "state": state,
        "queued": queued.isoformat() if hasattr(queued, "isoformat") else queued,
        "started": None,
    }


def mark_queued(task: dict) -> None:
    """Write a queued marker for the task django-q is about to queue, and remember its timeout."""
    if _has_no_marker(task):
        return
    try:
        task[TIMEOUT_PACKAGE_KEY] = task.get("timeout")
        connection = broker_connection()
        if connection is None:
            return
        marker = _marker_for(task, "queued")
        connection.set(marker_key(marker["id"]), json.dumps(marker), ex=QUEUED_MARKER_SECONDS)
        connection.sadd(in_flight_key(), marker["id"])
    except Exception:
        logger.exception(f"Couldn't mark {task.get('name')} as queued")


def mark_running(task: dict) -> None:
    """Rewrite the task's marker as running, to expire a little after its timeout."""
    if _has_no_marker(task):
        return
    try:
        connection = broker_connection()
        if connection is None:
            return
        marker = _marker_for(task, "running")
        marker["started"] = timezone.now().isoformat()
        timeout = task.get(TIMEOUT_PACKAGE_KEY) or Conf.TIMEOUT
        expiry = timeout + RUNNING_MARKER_MARGIN_SECONDS if timeout and timeout > 0 else QUEUED_MARKER_SECONDS
        connection.set(marker_key(marker["id"]), json.dumps(marker), ex=expiry)
        connection.sadd(in_flight_key(), marker["id"])
    except Exception:
        logger.exception(f"Couldn't mark {task.get('name')} as running")


def clear_marker(task: dict) -> None:
    """Remove the marker of a task that has finished."""
    if _has_no_marker(task):
        return
    try:
        connection = broker_connection()
        if connection is None:
            return
        connection.srem(in_flight_key(), task.get("id"))
        connection.delete(marker_key(task.get("id")))
    except Exception:
        logger.exception(f"Couldn't clear {task.get('name')}'s in-flight marker")


def tasks_in_flight() -> list[dict]:
    """The markers of every task queued or running now, oldest queued first.

    An id whose marker has expired (its worker was killed, say) is dropped from the set here.
    """
    try:
        connection = broker_connection()
        if connection is None:
            return []
        task_ids = [member.decode() for member in connection.smembers(in_flight_key())]
        if not task_ids:
            return []
        values = connection.mget([marker_key(task_id) for task_id in task_ids])
        found = []
        expired = []
        for task_id, value in zip(task_ids, values):
            if value is None:
                expired.append(task_id)
            else:
                found.append(json.loads(value))
        if expired:
            connection.srem(in_flight_key(), *expired)
        return sorted(found, key=lambda marker: marker.get("queued") or "")
    except Exception:
        logger.exception("Couldn't read the markers of the tasks in flight")
        return []
