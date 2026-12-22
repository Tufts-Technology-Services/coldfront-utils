import functools
import hashlib
import inspect

from django.core.cache import cache


def ttl_cache(timeout=5 * 60):  # noqa: C901 - a decorator; ruff counts its closures in
    """Cache a function's results in Django's cache framework. Defaults to a 5 minute timeout.

    Results are keyed by the function's module and qualified name and by its arguments, so
    different functions and arguments are cached separately -- including same-named functions in
    different modules. Arguments are matched to the function's parameters, defaults included, so a
    call passing them by position and one passing them by keyword share an entry. They are
    identified by their repr(), so they need a stable one. A result of None is not cached.

    The wrapped function gains two methods, taking the same arguments as the function:
    `invalidate(...)` drops the cached result, so the next call fetches it again, and
    `refresh(...)` calls the function and caches its result in place of the old one, for when the
    caller knows the cached result is out of date.
    """

    def decorator(func):  # noqa: C901 - its closures are counted in
        key_prefix = f"ttl_cache:{func.__module__}.{func.__qualname__}:"
        signature = inspect.signature(func)

        def cache_key_for(args, kwargs):
            # raises TypeError, as calling the function would, for arguments it doesn't take
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            arguments = []
            for name, value in bound.arguments.items():
                if signature.parameters[name].kind is inspect.Parameter.VAR_KEYWORD:
                    # extra keyword arguments are keyed regardless of the order they're passed in
                    value = sorted(value.items())
                arguments.append((name, value))
            # Hashed so the key stays short and free of the spaces and control characters that
            # memcached rejects, whatever the arguments contain.
            return key_prefix + hashlib.sha256(repr(arguments).encode()).hexdigest()

        def store(cache_key, result):
            if result is None:
                cache.delete(cache_key)
            else:
                cache.set(cache_key, result, timeout=timeout)

        @functools.wraps(func)
        def wrapper_cache(*args, **kwargs):
            cache_key = cache_key_for(args, kwargs)
            cached_value = cache.get(cache_key)
            if cached_value is not None:
                return cached_value
            result = func(*args, **kwargs)
            store(cache_key, result)
            return result

        def invalidate(*args, **kwargs):
            """Drop the cached result for these arguments, so the next call fetches it again."""
            cache.delete(cache_key_for(args, kwargs))

        def refresh(*args, **kwargs):
            """Call the function, cache its result for these arguments in place of any cached one, and return it."""
            cache_key = cache_key_for(args, kwargs)
            result = func(*args, **kwargs)
            store(cache_key, result)
            return result

        wrapper_cache.invalidate = invalidate
        wrapper_cache.refresh = refresh
        return wrapper_cache

    return decorator
