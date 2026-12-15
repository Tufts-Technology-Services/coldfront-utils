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
import pickle
import time
from multiprocessing import Queue, Value
from unittest import mock

import pytest
import redis
from django_q.models import Task
from django_q.monitor import monitor
from django_q.signals import pre_enqueue
from django_q.signing import SignedPackage
from django_q.tasks import async_task
from django_q.tasks import result as task_result
from django_q.worker import worker

from coldfront_utils.task_context import acting_as, markers
from coldfront_utils.task_context.markers import tasks_in_flight

HERE = "tests.test_task_markers"


class FakeRedis:
    """The Redis commands the markers use, in memory. Values and set members come back as bytes."""

    def __init__(self, decode_responses=False):
        self.decode_responses = decode_responses
        self.values = {}
        self.sets = {}

    def pipeline(self):
        return FakePipeline(self)

    def set(self, key, value, ex=None):
        if ex is not None and type(ex) is not int:
            # as redis-py does
            raise TypeError("ex must be datetime.timedelta or int")
        self.values[key] = value.encode() if isinstance(value, str) else value

    def mget(self, keys):
        return [self.values.get(key) for key in keys]

    def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)

    def sadd(self, key, *members):
        self.sets.setdefault(key, set()).update(member.encode() for member in members)

    def srem(self, key, *members):
        self.sets.setdefault(key, set()).difference_update(member.encode() for member in members)

    def smembers(self, key):
        members = set(self.sets.get(key, set()))
        return {member.decode() for member in members} if self.decode_responses else members


class FakePipeline:
    """Queues commands and runs them on the FakeRedis at execute(), as redis-py's pipeline does."""

    def __init__(self, redis):
        self.redis = redis
        self.commands = []

    def __getattr__(self, command):
        return lambda *args, **kwargs: self.commands.append((command, args, kwargs))

    def execute(self):
        return [getattr(self.redis, command)(*args, **kwargs) for command, args, kwargs in self.commands]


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


def queue_to_keeper(func, **options):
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
def fake_redis():
    fake = FakeRedis()
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=fake):
        yield fake


@pytest.fixture
def expiries(fake_redis):
    """Each marker written, as (state, expiry in seconds)."""
    written = []
    real_set = fake_redis.set

    def record_set(key, value, ex=None):
        written.append((json.loads(value)["state"], ex))
        real_set(key, value, ex=ex)

    fake_redis.set = record_set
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
    return {"child": queue_to_keeper("report_in_flight")}


def do_nothing():
    return {}


def fail_loudly():
    raise RuntimeError("the task broke")


# --- queued ------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_queued_task_has_a_marker(fake_redis):
    with acting_as("tphimm01"):
        task_id = queue_to_keeper("report_in_flight", task_name="add_sf_tags_alloc_activate_2361")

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
def test_a_task_queued_inside_a_task_has_its_parent_as_group(fake_redis, seen_when_queued):
    parent = queue_to_keeper("queue_child")
    run_queued()

    child_marker = next(marker for marker in seen_when_queued[1].values() if marker["id"] != parent)
    assert child_marker["group"] == parent


@pytest.mark.django_db
def test_a_queued_marker_lasts_a_day(expiries):
    """A task can wait in a backed-up queue for a long time, and should stay visible while it does."""
    queue_to_keeper("report_in_flight")

    assert expiries == [("queued", 24 * 60 * 60)]


# --- running ------------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_running_task_sees_itself_running(fake_redis):
    task_id = queue_to_keeper("report_in_flight")
    run_queued()

    [marker] = task_result(task_id)["in_flight"]
    assert marker["id"] == task_id
    assert marker["state"] == "running"
    assert marker["started"]
    assert marker["queued"]


@pytest.mark.django_db
def test_a_running_marker_expires_after_the_tasks_timeout(expiries):
    """The worker takes the timeout out of the package before the task starts, so it's kept from queuing."""
    queue_to_keeper("report_in_flight", timeout=30)
    run_queued()

    assert ("running", 30 + markers.RUNNING_MARKER_MARGIN_SECONDS) in expiries


@pytest.mark.django_db
def test_a_fractional_timeout_is_rounded_up(expiries):
    """Redis takes whole seconds only."""
    queue_to_keeper("report_in_flight", timeout=30.5)
    run_queued()

    assert ("running", 31 + markers.RUNNING_MARKER_MARGIN_SECONDS) in expiries


@pytest.mark.django_db
def test_a_task_without_a_timeout_uses_the_clusters(expiries):
    with mock.patch("coldfront_utils.task_context.markers.Conf.TIMEOUT", 120):
        queue_to_keeper("report_in_flight")
        run_queued()

    assert ("running", 120 + markers.RUNNING_MARKER_MARGIN_SECONDS) in expiries


@pytest.mark.django_db
def test_a_task_with_no_timeout_anywhere_runs_for_up_to_a_day(expiries):
    with mock.patch("coldfront_utils.task_context.markers.Conf.TIMEOUT", None):
        queue_to_keeper("report_in_flight")
        run_queued()

    assert ("running", markers.QUEUED_MARKER_SECONDS) in expiries


# --- finished -----------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_finished_task_leaves_nothing_in_flight(fake_redis):
    queue_to_keeper("report_in_flight")
    run_queued()

    assert tasks_in_flight() == []
    assert fake_redis.smembers(markers.IN_FLIGHT_KEY) == set()
    assert fake_redis.values == {}


@pytest.mark.django_db
def test_a_failed_task_leaves_nothing_in_flight(fake_redis):
    task_id = queue_to_keeper("fail_loudly")
    run_queued()

    assert not Task.objects.get(id=task_id).success
    assert tasks_in_flight() == []


def test_an_id_whose_marker_has_expired_is_dropped(fake_redis):
    """A worker killed mid-task never clears its marker; Redis expires it, and the set is tidied on read."""
    fake_redis.sadd(markers.IN_FLIGHT_KEY, "0f3a9c")

    assert tasks_in_flight() == []
    assert fake_redis.smembers(markers.IN_FLIGHT_KEY) == set()


@pytest.mark.django_db
def test_a_task_django_q_cant_queue_leaves_nothing_in_flight(fake_redis):
    """Its package can't be pickled, so async_task raises after pre_enqueue, and the task never runs."""
    with (
        mock.patch.object(markers, "mark_queued", wraps=markers.mark_queued) as mark_queued,
        # the message differs between Python versions; reaching mark_queued shows it's the pickling
        pytest.raises((pickle.PicklingError, AttributeError)),
    ):
        queue_to_keeper("report_in_flight", callback=lambda: None)

    assert mark_queued.called
    assert tasks_in_flight() == []
    assert keeper.packages == []


@pytest.mark.django_db
def test_a_task_for_another_cluster_is_listed_with_the_rest(fake_redis):
    """Markers are kept per Redis database, not per cluster: whichever cluster runs it clears it."""
    task_id = queue_to_keeper("report_in_flight", cluster="long")

    assert [marker["id"] for marker in tasks_in_flight()] == [task_id]

    with mock.patch("coldfront_utils.task_context.markers.Conf.CLUSTER_NAME", "long"):
        run_queued()
    assert tasks_in_flight() == []
    assert fake_redis.values == {}


def test_markers_are_read_from_a_connection_that_decodes_responses():
    decoding = FakeRedis(decode_responses=True)
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=decoding):
        decoding.set(markers.marker_key("a"), json.dumps({"id": "a", "queued": "2026-12-14T10:00:00"}))
        decoding.sadd(markers.IN_FLIGHT_KEY, "a")

        assert [marker["id"] for marker in tasks_in_flight()] == ["a"]


def test_an_unreadable_marker_is_skipped_and_the_rest_are_listed(fake_redis):
    fake_redis.set(markers.marker_key("good"), json.dumps({"id": "good", "queued": "2026-12-14T10:00:00"}))
    fake_redis.set(markers.marker_key("bad"), "not json")
    fake_redis.sadd(markers.IN_FLIGHT_KEY, "good", "bad")

    assert [marker["id"] for marker in tasks_in_flight()] == ["good"]


def test_tasks_in_flight_come_oldest_first(fake_redis):
    for task_id, queued in [("b", "2026-12-14T10:05:00"), ("a", "2026-12-14T10:00:00")]:
        fake_redis.set(markers.marker_key(task_id), json.dumps({"id": task_id, "queued": queued}))
        fake_redis.sadd(markers.IN_FLIGHT_KEY, task_id)

    assert [marker["id"] for marker in tasks_in_flight()] == ["a", "b"]


# --- what's left alone -------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_cached_task_has_no_marker(fake_redis):
    queue_to_keeper("report_in_flight", cached=60)

    assert tasks_in_flight() == []


@pytest.mark.django_db
def test_a_sync_task_has_no_marker(fake_redis):
    """It runs inline where it's queued and never waits in the broker; every plugin's tests run tasks so."""
    task_id = async_task(f"{HERE}.report_in_flight", sync=True)

    assert task_result(task_id)["in_flight"] == []
    assert fake_redis.values == {}


@pytest.mark.django_db
def test_a_sync_task_never_asks_for_the_broker():
    with mock.patch("coldfront_utils.task_context.markers.broker_connection") as broker_connection:
        async_task(f"{HERE}.do_nothing", sync=True)

    broker_connection.assert_not_called()


@pytest.mark.django_db
def test_without_a_redis_broker_there_are_no_markers():
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=None):
        task_id = queue_to_keeper("report_in_flight")
        assert tasks_in_flight() == []
        run_queued()

    assert task_result(task_id)["in_flight"] == []


@pytest.mark.django_db
def test_a_task_still_runs_when_redis_fails():
    """The receivers in the worker are sent with send(): an error there would stop the worker."""
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=BrokenRedis()):
        task_id = queue_to_keeper("report_in_flight")
        run_queued()
        assert tasks_in_flight() == []

    assert Task.objects.get(id=task_id).success


def test_marker_keys_cant_collide_with_django_qs_own():
    """Its queues are django_q:<cluster>:q, and its cluster stats sit beneath django_q:<prefix>:cluster,
    so even a cluster named task_context can't clash."""
    assert markers.IN_FLIGHT_KEY == "django_q:task_context:in_flight"
    assert markers.marker_key("0f3a9c") == "django_q:task_context:marker:0f3a9c"


# --- an unreachable Redis ----------------------------------------------------------------------------


@pytest.fixture
def unreachable_broker():
    """A real redis-py client for a port nothing listens on, with redis-py's default retries."""
    client = redis.Redis(host="127.0.0.1", port=1)
    markers._readers.clear()
    with mock.patch("coldfront_utils.task_context.markers.broker_connection", return_value=client):
        yield client
    markers._readers.clear()


def test_an_unreachable_redis_gives_nothing_in_flight_at_once(unreachable_broker):
    """The task report polls every few seconds: redis-py's retries would stall each poll for seconds."""
    start = time.monotonic()

    assert tasks_in_flight() == []
    assert time.monotonic() - start < 0.5


def test_the_read_gives_up_quickly_on_a_host_that_doesnt_answer(unreachable_broker):
    """A host that drops packets, rather than refusing, would otherwise block until the OS gives up."""
    reader = markers.in_flight_reader()

    kwargs = reader.connection_pool.connection_kwargs
    assert kwargs["socket_connect_timeout"] == markers.READ_TIMEOUT_SECONDS
    assert kwargs["socket_timeout"] == markers.READ_TIMEOUT_SECONDS
    assert reader.get_retry()._retries == 0


def test_the_brokers_own_client_keeps_its_retries(unreachable_broker):
    """Writing markers and queueing tasks go through it, and should ride out a blip as before."""
    retries = unreachable_broker.get_retry()._retries
    kwargs = dict(unreachable_broker.connection_pool.connection_kwargs)

    markers.in_flight_reader()

    assert unreachable_broker.get_retry()._retries == retries > 0
    assert unreachable_broker.connection_pool.connection_kwargs == kwargs


def test_the_reader_is_made_once(unreachable_broker):
    assert markers.in_flight_reader() is markers.in_flight_reader()
