"""task_context: short-lived markers for tasks that are queued or running.

django-q saves a Task row only when a task finishes, so the task report can't see a task that is
queued or running. task_context keeps a marker for each one in django-q's broker Redis, and a set of
the ids in flight. The tests have no Redis: FakeRedis below stands in for the broker's connection,
with the few commands the markers use, returning bytes as redis-py does.

A task run with sync=True has no marker: it never waits in the broker. So these tests queue tasks
the cluster's way, to a broker that keeps what's queued (QueueKeeper), then run them through
django-q's own worker and monitor, as the cluster would.
"""

import json
from multiprocessing import Queue, Value
from unittest import mock

import pytest
from django_q.models import Task
from django_q.monitor import monitor
from django_q.signals import pre_enqueue
from django_q.signing import SignedPackage
from django_q.tasks import async_task
from django_q.worker import worker

from coldfront_utils.task_context import acting_as, markers
from coldfront_utils.task_context.markers import tasks_in_flight

HERE = "tests.test_task_markers"


class FakeRedis:
    """The Redis commands the markers use, in memory. Values and set members come back as bytes."""

    def __init__(self):
        self.values = {}
        self.expiries = {}
        self.sets = {}

    def set(self, key, value, ex=None):
        self.values[key] = value.encode() if isinstance(value, str) else value
        self.expiries[key] = ex

    def get(self, key):
        return self.values.get(key)

    def mget(self, keys):
        return [self.values.get(key) for key in keys]

    def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.expiries.pop(key, None)

    def sadd(self, key, *members):
        self.sets.setdefault(key, set()).update(member.encode() for member in members)

    def srem(self, key, *members):
        self.sets.setdefault(key, set()).difference_update(member.encode() for member in members)

    def smembers(self, key):
        return set(self.sets.get(key, set()))


class BrokenRedis(FakeRedis):
    def set(self, key, value, ex=None):
        raise ConnectionError("Redis is down")

    def smembers(self, key):
        raise ConnectionError("Redis is down")


class QueueKeeper:
    """A broker that keeps the packages queued to it, for run_queued() to run."""

    list_key = "test-markers"

    def __init__(self):
        self.packages = []

    def enqueue(self, package):
        self.packages.append(package)
        return len(self.packages)


# the broker of the test running now, so tasks can queue to it too
keeper = None


def queue(func, **options):
    return async_task(f"{HERE}.{func}", broker=keeper, **options)


def run_queued():
    """Run every task queued so far, and any they queue, through django-q's worker and monitor."""
    while keeper.packages:
        task_queue, result_queue = Queue(), Queue()
        task_queue.put(SignedPackage.loads(keeper.packages.pop(0)))
        task_queue.put("STOP")
        # the worker closes stale database connections, the test's own among them
        with mock.patch("django_q.worker.close_old_django_connections"):
            worker(task_queue, result_queue, Value("f", -1))
        result_queue.put("STOP")
        monitor(result_queue)


@pytest.fixture(autouse=True)
def queue_keeper():
    global keeper
    keeper = QueueKeeper()
    yield keeper
    keeper = None


@pytest.fixture
def redis():
    fake = FakeRedis()
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=fake):
        yield fake


@pytest.fixture
def expiries(redis):
    """Each marker written, as (state, expiry in seconds)."""
    written = []
    real_set = redis.set

    def record_set(key, value, ex=None):
        written.append((json.loads(value)["state"], ex))
        real_set(key, value, ex=ex)

    redis.set = record_set
    return written


@pytest.fixture
def seen_when_queued():
    """What tasks_in_flight() said just after each task was queued."""
    snapshots = []

    def snapshot(sender, task, **kwargs):
        snapshots.append({marker["id"]: marker for marker in tasks_in_flight()})

    # connected after the app's own receivers, so the marker has been written
    pre_enqueue.connect(snapshot, dispatch_uid="test-markers-snapshot")
    yield snapshots
    pre_enqueue.disconnect(dispatch_uid="test-markers-snapshot")


def report_in_flight():
    return {"in_flight": tasks_in_flight()}


def queue_child():
    return {"child": queue("report_in_flight")}


def do_nothing():
    return {}


def fail_loudly():
    raise RuntimeError("the task broke")


# --- queued ------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_queued_task_has_a_marker(redis):
    with acting_as("tphimm01"):
        task_id = queue("report_in_flight", task_name="add_sf_tags_alloc_activate_2361")

    [marker] = tasks_in_flight()
    assert marker["id"] == task_id
    assert marker["state"] == "queued"
    assert marker["name"] == "add_sf_tags_alloc_activate_2361"
    assert marker["func"] == f"{HERE}.report_in_flight"
    assert marker["acting_user"] == "tphimm01"
    assert marker["group"] is None
    assert marker["queued"]
    assert marker["started"] is None


@pytest.mark.django_db
def test_a_task_queued_inside_a_task_has_its_parent_as_group(redis, seen_when_queued):
    parent = queue("queue_child")
    run_queued()

    child_marker = next(marker for marker in seen_when_queued[1].values() if marker["id"] != parent)
    assert child_marker["group"] == parent


@pytest.mark.django_db
def test_a_queued_marker_lasts_a_day(expiries):
    """A task can wait in a backed-up queue for a long time, and should stay visible while it does."""
    queue("report_in_flight")

    assert expiries == [("queued", 24 * 60 * 60)]


# --- running ------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_running_task_sees_itself_running(redis):
    task_id = queue("report_in_flight")
    run_queued()

    [marker] = Task.objects.get(id=task_id).result["in_flight"]
    assert marker["id"] == task_id
    assert marker["state"] == "running"
    assert marker["started"]
    assert marker["queued"]


@pytest.mark.django_db
def test_a_running_marker_expires_after_the_tasks_timeout(expiries):
    """The worker takes the timeout out of the package before the task starts, so it's kept from queuing."""
    queue("report_in_flight", timeout=30)
    run_queued()

    assert ("running", 30 + markers.RUNNING_MARKER_MARGIN_SECONDS) in expiries


@pytest.mark.django_db
def test_a_task_without_a_timeout_uses_the_clusters(expiries):
    with mock.patch("coldfront_utils.task_context.markers.Conf.TIMEOUT", 120):
        queue("report_in_flight")
        run_queued()

    assert ("running", 120 + markers.RUNNING_MARKER_MARGIN_SECONDS) in expiries


@pytest.mark.django_db
def test_a_task_with_no_timeout_anywhere_runs_for_up_to_a_day(expiries):
    with mock.patch("coldfront_utils.task_context.markers.Conf.TIMEOUT", None):
        queue("report_in_flight")
        run_queued()

    assert ("running", markers.QUEUED_MARKER_SECONDS) in expiries


# --- finished -----------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_finished_task_leaves_nothing_in_flight(redis):
    queue("report_in_flight")
    run_queued()

    assert tasks_in_flight() == []
    assert redis.smembers(markers.in_flight_key()) == set()
    assert redis.values == {}


@pytest.mark.django_db
def test_a_failed_task_leaves_nothing_in_flight(redis):
    task_id = queue("fail_loudly")
    run_queued()

    assert not Task.objects.get(id=task_id).success
    assert tasks_in_flight() == []


def test_an_id_whose_marker_has_expired_is_dropped(redis):
    """A worker killed mid-task never clears its marker; Redis expires it, and the set is tidied on read."""
    redis.sadd(markers.in_flight_key(), "0f3a9c")

    assert tasks_in_flight() == []
    assert redis.smembers(markers.in_flight_key()) == set()


def test_tasks_in_flight_come_oldest_first(redis):
    for task_id, queued in [("b", "2026-12-14T10:05:00"), ("a", "2026-12-14T10:00:00")]:
        redis.set(markers.marker_key(task_id), json.dumps({"id": task_id, "queued": queued}))
        redis.sadd(markers.in_flight_key(), task_id)

    assert [marker["id"] for marker in tasks_in_flight()] == ["a", "b"]


# --- what's left alone -------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_cached_task_has_no_marker(redis):
    queue("report_in_flight", cached=60)

    assert tasks_in_flight() == []


@pytest.mark.django_db
def test_a_sync_task_has_no_marker(redis):
    """It runs inline where it's queued and never waits in the broker; every plugin's tests run tasks so."""
    task_id = async_task(f"{HERE}.report_in_flight", sync=True)

    assert Task.objects.get(id=task_id).result["in_flight"] == []
    assert redis.values == {}


@pytest.mark.django_db
def test_a_sync_task_never_asks_for_the_broker():
    with mock.patch("coldfront_utils.task_context.markers.broker_connection") as broker_connection:
        async_task(f"{HERE}.do_nothing", sync=True)

    broker_connection.assert_not_called()


@pytest.mark.django_db
def test_without_a_redis_broker_there_are_no_markers():
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=None):
        task_id = queue("report_in_flight")
        assert tasks_in_flight() == []
        run_queued()

    assert Task.objects.get(id=task_id).result["in_flight"] == []


@pytest.mark.django_db
def test_a_task_still_runs_when_redis_fails():
    """The receivers in the worker are sent with send(): an error there would stop the worker."""
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=BrokenRedis()):
        task_id = queue("report_in_flight")
        run_queued()
        assert tasks_in_flight() == []

    assert Task.objects.get(id=task_id).success


def test_marker_keys_cant_collide_with_the_queue():
    from django_q.brokers import get_broker

    list_key = get_broker().list_key
    assert markers.in_flight_key() != list_key
    assert markers.marker_key("0f3a9c") != list_key
    assert markers.in_flight_key().startswith(f"{list_key}:")
    assert markers.marker_key("0f3a9c").startswith(f"{list_key}:")
