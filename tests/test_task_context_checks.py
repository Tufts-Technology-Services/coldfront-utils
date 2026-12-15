"""coldfront_utils.task_context.checks: warn about django-q settings that undermine task runs."""

import socket

import pytest
from django.core import checks as django_checks
from django_q.brokers import Broker, redis_broker
from django_q.conf import Conf

from coldfront_utils.task_context import checks
from coldfront_utils.task_context.broker import broker_is_redis


class RedisSubclassBroker(redis_broker.Redis):
    """A custom broker_class built on django-q's Redis broker."""


class OtherBroker(Broker):
    """A custom broker_class that has nothing to do with Redis."""


@pytest.fixture
def no_network(monkeypatch):
    """Fail any attempt to open a connection, and any attempt by the Redis broker to make one."""

    def refuse(*args, **kwargs):
        raise AssertionError("tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(redis_broker.Redis, "get_connection", staticmethod(refuse))


@pytest.fixture
def redis_conf(monkeypatch, no_network):
    """django-q configured with no broker settings, so it falls back to Redis."""
    for name in ("BROKER_CLASS", "IRON_MQ", "SQS", "ORM", "MONGO"):
        monkeypatch.setattr(Conf, name, None)
    return monkeypatch


def set_save_limit(monkeypatch, limit, per=None):
    monkeypatch.setattr(Conf, "SAVE_LIMIT", limit)
    monkeypatch.setattr(Conf, "SAVE_LIMIT_PER", per)


# save_limit


def test_no_pruning_means_no_warning(monkeypatch):
    set_save_limit(monkeypatch, 0)

    assert checks.save_limit_warning() is None
    assert checks.check_save_limit(None) == []


def test_a_negative_save_limit_warns_that_successes_arent_saved(monkeypatch):
    """django-q saves no successful task at all then, so a run shows only its failures."""
    set_save_limit(monkeypatch, -1)

    text = checks.save_limit_warning()

    assert "-1" in text
    assert "successful tasks aren't saved" in text
    assert "Set save_limit to 0" in text
    [warning] = checks.check_save_limit(None)
    assert warning.msg == text


def test_a_positive_save_limit_warns_of_orphaned_children_and_says_what_to_do(monkeypatch):
    set_save_limit(monkeypatch, 250)

    text = checks.save_limit_warning()

    assert "save_limit" in text
    assert "250" in text
    assert "orphan" in text
    assert "0" in text
    assert "age-based cleanup that deletes whole runs" in text
    assert "group" not in text


def test_save_limit_per_group_also_says_runs_are_hardly_ever_pruned(monkeypatch):
    set_save_limit(monkeypatch, 250, per="group")

    text = checks.save_limit_warning()

    assert "orphan" in text
    assert 'save_limit_per is "group"' in text
    assert "keeps growing" in text


@pytest.mark.parametrize("per", ["name", "func"])
def test_save_limit_per_name_or_func_gets_the_base_warning_only(monkeypatch, per):
    set_save_limit(monkeypatch, 250, per=per)

    text = checks.save_limit_warning()

    assert "orphan" in text
    assert "keeps growing" not in text


def test_the_save_limit_check_is_a_warning_with_the_same_words_and_a_hint(monkeypatch):
    set_save_limit(monkeypatch, 100, per="group")

    [warning] = checks.check_save_limit(None)

    assert isinstance(warning, django_checks.Warning)
    assert warning.id == "coldfront_utils.task_context.W001"
    assert warning.msg == checks.save_limit_warning()
    assert "save_limit" in warning.hint and "0" in warning.hint


# broker


def test_no_broker_settings_means_redis(redis_conf):
    assert broker_is_redis() is True
    assert checks.check_broker(None) == []


def test_django_redis_is_still_the_redis_broker(redis_conf):
    redis_conf.setattr(Conf, "DJANGO_REDIS", "default")

    assert broker_is_redis() is True


@pytest.mark.parametrize(
    "name, value",
    [
        ("ORM", "default"),
        ("SQS", {"aws_region": "us-east-1"}),
        ("MONGO", {"host": "localhost"}),
        ("IRON_MQ", {"token": "x", "project_id": "y"}),
        ("BROKER_CLASS", f"{__name__}.OtherBroker"),
    ],
)
def test_any_other_broker_is_not_redis_and_is_warned_about(redis_conf, name, value):
    redis_conf.setattr(Conf, name, value)

    assert broker_is_redis() is False
    [warning] = checks.check_broker(None)
    assert isinstance(warning, django_checks.Warning)
    assert warning.id == "coldfront_utils.task_context.W002"
    assert "Redis" in warning.msg
    assert "queued and running tasks" in warning.msg
    assert warning.hint


def test_a_custom_broker_class_built_on_the_redis_broker_counts_as_redis(redis_conf):
    redis_conf.setattr(Conf, "BROKER_CLASS", f"{__name__}.RedisSubclassBroker")

    assert broker_is_redis() is True


def test_a_broker_class_that_cannot_be_imported_is_not_redis(redis_conf):
    redis_conf.setattr(Conf, "BROKER_CLASS", "no_such_module.Broker")

    assert broker_is_redis() is False


# registration


def test_both_checks_are_registered():
    registered = django_checks.registry.registry.get_checks()

    assert checks.check_save_limit in registered
    assert checks.check_broker in registered
