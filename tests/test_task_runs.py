"""task_context: the running task, and the group a task queued inside it gets.

A task queued while another runs, with no group of its own, gets the running task's id as its group,
so the task report can list it beneath that task (a run). The tasks run through django-q's sync mode,
which signals pre_enqueue, pre_execute and post_execute_in_worker as the cluster does, but runs the
worker in this process.
"""

from unittest import mock

import pytest
from django_q.models import Task
from django_q.signals import pre_enqueue
from django_q.tasks import async_chain, async_task

from coldfront_utils.task_context import current_task_id

HERE = "tests.test_task_runs"


def report_task_id():
    return {"running": current_task_id()}


def queue_child():
    """A task that queues another, as storage's nightly dispatchers do."""
    return {"child": async_task(f"{HERE}.report_task_id", sync=True)}


def queue_child_with_group():
    return {"child": async_task(f"{HERE}.report_task_id", sync=True, group="starfish")}


def queue_cached_child():
    return {"child": async_task(f"{HERE}.report_task_id", sync=True, cached=60)}


def queue_child_then_another():
    """Queues a task that queues its own child, then a second child of its own."""
    first = async_task(f"{HERE}.queue_child", sync=True)
    second = async_task(f"{HERE}.report_task_id", sync=True)
    return {"first": first, "second": second, "running_after": current_task_id()}


def queue_chain():
    """A task that starts a chain: the chain's links keep the chain's group."""
    return {"chain_group": async_chain([(f"{HERE}.report_task_id",), (f"{HERE}.report_task_id",)], sync=True)}


@pytest.fixture
def packages():
    """The packages of the tasks queued during a test, as the pre_enqueue receivers left them."""
    seen = []

    def record_package(sender, task, **kwargs):
        seen.append(dict(task))

    # connected after the app's own receivers, so it sees the package they stamped
    pre_enqueue.connect(record_package, dispatch_uid="test-task-runs-record-package")
    yield seen
    pre_enqueue.disconnect(dispatch_uid="test-task-runs-record-package")


def result_of(task_id):
    return Task.objects.get(id=task_id).result


# --- the running task ----------------------------------------------------------------------------


def test_no_task_is_running_outside_a_task():
    assert current_task_id() is None


@pytest.mark.django_db
def test_a_task_sees_its_own_id():
    task_id = async_task(f"{HERE}.report_task_id", sync=True)

    assert result_of(task_id)["running"] == task_id
    # and nothing is left behind once it's done
    assert current_task_id() is None


@pytest.mark.django_db
def test_a_task_run_inline_inside_another_puts_the_outer_one_back():
    task_id = async_task(f"{HERE}.queue_child_then_another", sync=True)

    assert result_of(task_id)["running_after"] == task_id


# --- the group a task gets ------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_task_queued_inside_a_task_goes_beneath_it():
    parent = async_task(f"{HERE}.queue_child", sync=True)

    child = result_of(parent)["child"]
    assert Task.objects.get(id=child).group == parent


@pytest.mark.django_db
def test_each_task_goes_beneath_the_task_that_queued_it():
    parent = async_task(f"{HERE}.queue_child_then_another", sync=True)

    result = result_of(parent)
    first = Task.objects.get(id=result["first"])
    grandchild = Task.objects.get(id=first.result["child"])
    assert first.group == parent
    assert grandchild.group == first.id
    assert Task.objects.get(id=result["second"]).group == parent


@pytest.mark.django_db
def test_a_task_queued_outside_a_task_gets_no_group(packages):
    async_task(f"{HERE}.report_task_id", sync=True)

    assert "group" not in packages[0]


@pytest.mark.django_db
def test_a_group_the_caller_gives_is_kept():
    parent = async_task(f"{HERE}.queue_child_with_group", sync=True)

    assert Task.objects.get(id=result_of(parent)["child"]).group == "starfish"


@pytest.mark.django_db
def test_a_cached_task_is_left_without_a_group(packages):
    """django-q keeps a cached task's group as a list in the cache, and the report never sees it."""
    async_task(f"{HERE}.queue_cached_child", sync=True)

    child_package = packages[1]
    assert child_package["cached"] == 60
    assert "group" not in child_package


@pytest.mark.django_db
def test_a_chain_started_inside_a_task_keeps_its_own_group():
    parent = async_task(f"{HERE}.queue_chain", sync=True)

    chain_group = result_of(parent)["chain_group"]
    links = Task.objects.filter(group=chain_group)
    assert links.count() == 2
    assert chain_group != parent


@pytest.mark.django_db
def test_a_task_is_still_queued_when_its_group_cant_be_worked_out():
    """pre_enqueue runs in whoever queues the task: a failure there mustn't stop it being queued."""
    with mock.patch("coldfront_utils.task_context.receivers.current_task_id", side_effect=RuntimeError("broken")):
        parent = async_task(f"{HERE}.queue_child", sync=True)

    child = result_of(parent)["child"]
    assert Task.objects.get(id=child).group is None
