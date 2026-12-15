"""Short-lived markers for django-q tasks that are queued or running.

django-q saves a Task row only once a task has finished, so nothing in the database says what is
queued or running. These markers fill the gap, for the task report. Each task has one, kept in
django-q's broker Redis while it's in flight, and a set holds the ids in flight.

A marker is written when the task is queued, rewritten when it starts, and removed when it has
finished. Each expires on its own, so a task whose worker was killed doesn't stay in flight for
ever: a queued marker after a day, a running one when the task's timeout is past. A task with no
timeout at all drops out of the list after a day of running.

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
import math
import pickle

import redis
from django.utils import timezone
from django_q.conf import Conf
from django_q.utils import get_func_repr
from redis.backoff import NoBackoff
from redis.retry import Retry

from .broker import broker_is_redis

logger = logging.getLogger(__name__)

# a task can wait a long time in a backed-up queue, and should stay visible while it does
QUEUED_MARKER_SECONDS = 24 * 60 * 60
# how long a running marker outlives the task's timeout, for the monitor to save the task and clear it
RUNNING_MARKER_MARGIN_SECONDS = 60

# One set of markers per Redis database, shared by every cluster that uses it: whichever process
# queues a task, and whichever cluster runs it (q_options "cluster", or an explicit broker), they
# agree on its marker, and the report sees every cluster's tasks. django-q's own keys can't clash:
# its queues are django_q:<cluster>:q, its cluster stats django_q:<prefix>:cluster:<id>.
KEY_PREFIX = "django_q:task_context:"
IN_FLIGHT_KEY = f"{KEY_PREFIX}in_flight"

# The package key the task's timeout is kept under from when it's queued. The worker takes
# "timeout" out of the package before the task starts, and the running marker's expiry needs it.
TIMEOUT_PACKAGE_KEY = "task_context_timeout"

# how long reading the markers may wait on Redis, connecting or for an answer, before giving up
READ_TIMEOUT_SECONDS = 0.5

_NOT_LOOKED_UP = object()
_connection = _NOT_LOOKED_UP
# the client in_flight_reader() made for each broker client, by its id
_readers = {}


def marker_key(task_id: str) -> str:
    return f"{KEY_PREFIX}marker:{task_id}"


def broker_connection():
    """The broker's Redis client, or None when django-q's broker isn't Redis.

    Looked up once per process: django-q's get_broker() opens a new connection each time it's
    called, and the broker can't change while the process runs. redis-py's connection pool starts
    afresh in a process forked from this one.
    """
    global _connection
    if _connection is _NOT_LOOKED_UP:
        from django_q.brokers import get_broker

        _connection = get_broker().connection if broker_is_redis() else None
    return _connection


def in_flight_reader():
    """A client for reading the markers that gives up at once when Redis can't be reached.

    The task report reads the markers on every poll, and with redis-py's defaults an unreachable
    Redis stalls each one for seconds: no connect timeout, and retries with backoff. This client
    shares the broker's settings, in a pool of its own, with READ_TIMEOUT_SECONDS and no retries.
    The broker's client keeps its own, for the workers writing markers and for queueing tasks. A
    client without a redis-py pool is used as it is. None when the broker isn't Redis.
    """
    connection = broker_connection()
    pool = getattr(connection, "connection_pool", None)
    if pool is None:
        return connection
    if id(connection) not in _readers:
        kwargs = {
            **pool.connection_kwargs,
            "socket_connect_timeout": READ_TIMEOUT_SECONDS,
            "socket_timeout": READ_TIMEOUT_SECONDS,
        }
        reader = redis.Redis(connection_pool=type(pool)(connection_class=pool.connection_class, **kwargs))
        reader.set_retry(Retry(NoBackoff(), 0))
        _readers[id(connection)] = reader
    return _readers[id(connection)]


def _has_no_marker(task: dict) -> bool:
    return bool(task.get("cached") or task.get("sync"))


def _write_marker(task: dict, state: str, expiry: int, started: str | None = None) -> None:
    """Write the task's marker and add it to the set in flight, both or neither."""
    queued = task.get("started")
    marker = {
        "id": task.get("id"),
        "name": task.get("name"),
        "func": get_func_repr(task.get("func")),
        "group": task.get("group"),
        "acting_user": task.get("acting_user"),
        "state": state,
        "queued": queued.isoformat() if hasattr(queued, "isoformat") else queued,
        "started": started,
    }
    pipe = broker_connection().pipeline()
    pipe.set(marker_key(marker["id"]), json.dumps(marker), ex=expiry)
    pipe.sadd(IN_FLIGHT_KEY, marker["id"])
    pipe.execute()


def mark_queued(task: dict) -> None:
    """Write a queued marker for the task django-q is about to queue, and remember its timeout.

    Not for a task django-q will fail to sign, as it does when an argument can't be pickled: it
    raises to the caller and never queues the task, which would otherwise show as queued for a day.
    Finding out costs pickling the package twice; django-q's signing, the HMAC and compression, isn't
    repeated. A broker that fails to take the package leaves such a marker, but that's Redis failing,
    and the marker was written to the same Redis just before.
    """
    if _has_no_marker(task):
        return
    try:
        task[TIMEOUT_PACKAGE_KEY] = task.get("timeout")
        if broker_connection() is None:
            return
        try:
            pickle.dumps(task)
        except Exception:
            return
        _write_marker(task, "queued", QUEUED_MARKER_SECONDS)
    except Exception:
        logger.exception(f"Couldn't mark {task.get('name')} as queued")


def mark_running(task: dict) -> None:
    """Rewrite the task's marker as running, to expire a little after its timeout."""
    if _has_no_marker(task):
        return
    try:
        if broker_connection() is None:
            return
        timeout = task.get(TIMEOUT_PACKAGE_KEY) or Conf.TIMEOUT
        # Redis takes whole seconds only
        expiry = (
            math.ceil(timeout) + RUNNING_MARKER_MARGIN_SECONDS if timeout and timeout > 0 else QUEUED_MARKER_SECONDS
        )
        _write_marker(task, "running", expiry, started=timezone.now().isoformat())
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
        pipe = connection.pipeline()
        pipe.srem(IN_FLIGHT_KEY, task.get("id"))
        pipe.delete(marker_key(task.get("id")))
        pipe.execute()
    except Exception:
        logger.exception(f"Couldn't clear {task.get('name')}'s in-flight marker")


def tasks_in_flight() -> list[dict]:
    """The markers of every task queued or running now, in any cluster, oldest queued first.

    An id whose marker has expired (its worker was killed, say) is dropped from the set here.
    """
    try:
        connection = in_flight_reader()
        if connection is None:
            return []
        # bytes, unless the connection was made with decode_responses
        task_ids = [
            member.decode() if isinstance(member, bytes) else member for member in connection.smembers(IN_FLIGHT_KEY)
        ]
        if not task_ids:
            return []
        found = []
        expired = []
        for task_id, value in zip(task_ids, connection.mget([marker_key(task_id) for task_id in task_ids])):
            if value is None:
                expired.append(task_id)
                continue
            try:
                found.append(json.loads(value))
            except ValueError:
                # one bad marker mustn't hide the rest
                logger.warning(f"Skipped the unreadable in-flight marker of task {task_id}")
        if expired:
            connection.srem(IN_FLIGHT_KEY, *expired)
        return sorted(found, key=lambda marker: marker.get("queued") or "")
    except Exception:
        logger.exception("Couldn't read the markers of the tasks in flight")
        return []
