"""Carry the acting user from where a task is queued into the worker that runs it.

django-q signals pre_enqueue with the task package just before signing and queuing it, in
whichever process queues it, and pre_execute and post_execute_in_worker around the function in
the worker. The package is a dict that reaches the worker as it was sent, so a key added here
travels with the task.

django-q sends pre_execute and post_execute_in_worker with send(), not send_robust(), so an
exception here would stop the worker. The receivers that run there log their failures instead:
a task that can't be told who's acting still runs.
"""

import logging
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.dispatch import receiver
from django_q.signals import post_execute, post_execute_in_worker, pre_enqueue, pre_execute
from simple_history.models import HistoricalRecords
from simple_history.signals import pre_create_historical_record

from . import markers
from .context import (
    ACTING_USER_ARGUMENT,
    current_task_id,
    get_acting_username,
    get_impersonated_username,
    reset_acting_username,
    reset_current_task_id,
    set_acting_username,
    set_current_task_id,
)

logger = logging.getLogger(__name__)

# the package key the acting user travels under, and the result key it's reported under
PACKAGE_KEY = "acting_user"

_NOTHING = object()

# Each running task's state, by task id: the token that puts back whoever was acting before it
# ran, and what simple_history's request was before this replaced it (_NOTHING if it didn't).
# Kept per task, not in one slot, because a task can run another inline with async_task(...,
# sync=True): the inner task's receivers run between the outer task's, and must neither overwrite
# nor clear the outer task's state. Each entry is removed when its task has run.
_running_tasks = {}

# The token that puts back the running task's id from before each task ran, by task id. Kept per
# task for the same reason as _running_tasks.
_task_id_tokens = {}


@receiver(pre_enqueue, dispatch_uid="coldfront_utils.task_context.place_beneath_running_task")
def place_beneath_running_task(sender, task, **kwargs):
    """Give a task queued while another runs that task's id as its group, unless it has a group.

    That puts the task beneath the one that queued it on the task report: its parent is the task
    whose id is its group. Only a task without a group of its own: a group the caller gave, such as a
    chain's, is never replaced, so django-q's own reading of groups (a Chain's results, count_group)
    still sees only what was put in them. A cached task is left alone too: django-q keeps a cached
    task's group as a list in the cache, and its result never reaches the Task table the report reads.

    Sent where the task is queued, perhaps a web request: a failure is logged, and the task is
    queued without a group.
    """
    try:
        running = current_task_id()
        if running is not None and not task.get("group") and not task.get("cached"):
            task["group"] = running
    except Exception:
        logger.exception(f"Couldn't place {task.get('name')} beneath the task that queued it")


@receiver(pre_execute, dispatch_uid="coldfront_utils.task_context.start_running_task")
def start_running_task(sender, func, task, **kwargs):
    """Make the task the running one while it runs, for current_task_id()."""
    try:
        _task_id_tokens[task.get("id")] = set_current_task_id(task.get("id"))
    except Exception:
        logger.exception(f"Couldn't record {task.get('name')} as the running task")


@receiver(post_execute_in_worker, dispatch_uid="coldfront_utils.task_context.stop_running_task")
def stop_running_task(sender, func, task, **kwargs):
    """Put back whichever task was running before this one: the outer task, for one run inline."""
    token = _task_id_tokens.pop(task.get("id"), None)
    try:
        if token is not None:
            reset_current_task_id(token)
    except Exception:
        logger.exception(f"Couldn't stop recording {task.get('name')} as the running task")


def _given_acting_user(arguments):
    """The user a task was given with the _acting_user keyword, or _NOTHING if it wasn't given one."""
    return arguments.get(ACTING_USER_ARGUMENT, _NOTHING) if isinstance(arguments, dict) else _NOTHING


@receiver(pre_enqueue, dispatch_uid="coldfront_utils.task_context.stamp_acting_user")
def stamp_acting_user(sender, task, **kwargs):
    """Put the acting user in the package of a task being queued: None if there's nobody.

    That's the user the task was given with ACTING_USER_ARGUMENT, or else whoever is acting
    where it's queued, which inside a running task is that task's user.
    """
    given = _given_acting_user(task.get("kwargs"))
    username = get_acting_username() if given is _NOTHING else given
    task[PACKAGE_KEY] = username

    # the monitor queues the next link when this one is done: give each link the user now
    if username is not None and task.get("chain"):
        task["chain"] = [_link_acting_as(link, username) for link in task["chain"]]


def _link_acting_as(link, username):
    """A chain link given the acting user, read the way django-q's async_chain reads it.

    async_chain takes (func, args, kwargs), or a shorter tuple, or a bare function; it checks for
    exactly a tuple, so this does too. A link given a user already keeps it: the monitor queues
    each link through here again, by then carrying the keyword.
    """
    if type(link) is not tuple:
        link = (link,)
    link_kwargs = dict(link[2]) if len(link) > 2 else {}
    link_kwargs.setdefault(ACTING_USER_ARGUMENT, username)
    return (link[0], link[1] if len(link) > 1 else (), link_kwargs)


def _user_named(username):
    """The user whose login name is `username`, looked up the way logging in looks them up."""
    user_model = get_user_model()
    try:
        return user_model._default_manager.get_by_natural_key(username)
    except user_model.DoesNotExist:
        return None


@receiver(pre_execute, dispatch_uid="coldfront_utils.task_context.restore_acting_user")
def restore_acting_user(sender, func, task, **kwargs):
    """Act as the task's user while it runs, for get_acting_username() and for simple_history.

    simple_history takes a history row's user from the web request HistoryRequestMiddleware
    keeps on HistoricalRecords.context, and a worker has none, so every row a task wrote had no
    user. A stand-in request with the acting user's User gives each row they lead to their name.
    """
    # taken out here, not when queued, so it can't reach the function whichever process queued it
    given = _given_acting_user(task.get("kwargs"))
    if given is not _NOTHING:
        task["kwargs"].pop(ACTING_USER_ARGUMENT)
        task[PACKAGE_KEY] = given
    username = task.get(PACKAGE_KEY)
    token = set_acting_username(username)
    previous_request = _NOTHING
    try:
        user = _user_named(username) if username else None
        if user is not None:
            previous_request = getattr(HistoricalRecords.context, "request", None)
            HistoricalRecords.context.request = SimpleNamespace(user=user)
    except Exception:
        logger.exception(f"Couldn't give {task.get('name')}'s history rows the acting user {username}")
    _running_tasks[task.get("id")] = (token, previous_request)


@receiver(post_execute_in_worker, dispatch_uid="coldfront_utils.task_context.report_acting_user")
def report_acting_user(sender, func, task, **kwargs):
    """Stop acting as the task's user, and name them in its result if the result is a dict.

    The Task table has no column for it, so this is where the task report shows who queued the
    task. A copy, so a dict the function shares with other code isn't changed.
    """
    state = _running_tasks.pop(task.get("id"), None)
    try:
        if state is not None:
            token, previous_request = state
            reset_acting_username(token)
            if previous_request is None:
                del HistoricalRecords.context.request
            elif previous_request is not _NOTHING:
                HistoricalRecords.context.request = previous_request
    except Exception:
        logger.exception(f"Couldn't stop acting as {task.get(PACKAGE_KEY)} after {task.get('name')}")
    result = task.get("result")
    if task.get("success") and isinstance(result, dict) and PACKAGE_KEY not in result:
        task["result"] = {**result, PACKAGE_KEY: task.get(PACKAGE_KEY)}


@receiver(pre_create_historical_record, dispatch_uid="coldfront_utils.task_context.note_who_is_signed_in_as")
def note_who_is_signed_in_as(sender, instance, history_instance, **kwargs):
    """Record the acting administrator on a history row written while signed in as someone else.

    simple_history takes the row's user from the web request, which is the account the administrator
    signed in as. The administrator did it, so the row names them, and its change reason says whose
    account they were in. A user the code set on the instance itself is left alone.

    simple_history sends this with send(), not send_robust(), so an error here would stop the save:
    it is logged instead, and the row keeps the request's user.
    """
    try:
        impersonated = get_impersonated_username()
        acting = get_acting_username()
        if impersonated is None or acting is None or hasattr(instance, "_history_user"):
            return
        administrator = _user_named(acting)
        if administrator is None:
            return
        note = f"signed in as {impersonated}"
        existing = history_instance.history_change_reason
        limit = history_instance._meta.get_field("history_change_reason").max_length
        if existing:
            suffix = f" ({note})"
            reason = f"{existing[: limit - len(suffix)] if limit else existing}{suffix}"
        else:
            reason = note[:limit] if limit else note
        history_instance.history_user = administrator
        history_instance.history_change_reason = reason
    except Exception:
        logger.exception("Couldn't record who the acting user was signed in as on a history row")


# The in-flight markers' receivers come last, so a queued marker has the group and acting user the
# receivers above stamp on the package, and a running one the user restore_acting_user takes out.


@receiver(pre_enqueue, dispatch_uid="coldfront_utils.task_context.mark_task_queued")
def mark_task_queued(sender, task, **kwargs):
    markers.mark_queued(task)


@receiver(pre_execute, dispatch_uid="coldfront_utils.task_context.mark_task_running")
def mark_task_running(sender, func, task, **kwargs):
    markers.mark_running(task)


@receiver(post_execute, dispatch_uid="coldfront_utils.task_context.clear_finished_task")
def clear_finished_task(sender, task, **kwargs):
    """Sent by the monitor once it has saved the task, timed out or not, so the report never loses it."""
    markers.clear_marker(task)
