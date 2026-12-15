"""Which broker django-q is configured to use."""

import importlib

from django_q.conf import Conf


def broker_is_redis() -> bool:
    """True when django-q's broker is its Redis broker, or a custom broker_class built on it.

    This makes the same choice ``django_q.brokers.get_broker`` does, in the same order, from
    ``Conf``, but without calling it: get_broker builds the broker, and some brokers connect when
    they're built (SQS, Mongo and IronMQ do), so a check that called it could hang or fail when the
    broker is down. Reading Conf needs nothing running. A custom ``broker_class`` is imported, as
    get_broker would, but not instantiated; it counts as Redis only if it's django-q's Redis broker
    or a subclass of it, since only then is its ``connection`` a Redis client. One that can't be
    imported isn't Redis: django-q itself will fail on it.
    """
    if Conf.BROKER_CLASS:
        module_name, _, class_name = Conf.BROKER_CLASS.rpartition(".")
        try:
            broker_class = getattr(importlib.import_module(module_name), class_name)
            from django_q.brokers.redis_broker import Redis
        except (ImportError, AttributeError, ValueError):
            return False
        return isinstance(broker_class, type) and issubclass(broker_class, Redis)
    return not (Conf.IRON_MQ or isinstance(Conf.SQS, dict) or Conf.ORM or Conf.MONGO)
