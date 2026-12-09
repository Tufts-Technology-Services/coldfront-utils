"""Whether a user can log in to the cluster, for the plugins to share. Needs the `ad` extra.

Asked of LDAP, over ColdFront's LDAP user search connection (the LDAP_USER_SEARCH_* settings), with
the Django setting HPC_ACCESS_LDAP_FILTER: a search filter with `{username}` where the username goes
(escaped), that finds an entry only for a user with access. It searches under HPC_ACCESS_LDAP_BASE,
else LDAP_USER_SEARCH_BASE.
"""

import logging

from django.conf import settings

from coldfront_utils.cache import ttl_cache

logger = logging.getLogger(__name__)


def ldap_connection():
    """A bound ldap3 Connection for ColdFront's LDAP_USER_SEARCH_* settings."""
    from coldfront.plugins.ldap_user_search.utils import LDAPUserSearch

    return LDAPUserSearch(user_search_string=None, search_by="username_only").conn


@ttl_cache(timeout=5 * 60)  # short, so a just-provisioned or removed user shows as such soon after
def has_hpc_access(username):
    """Whether `username` can log in to the cluster: HPC_ACCESS_LDAP_FILTER finds them (see the module
    docstring).

    None if that couldn't be checked (LDAP failed, or the filter isn't set), so a caller can tell
    "couldn't check" from "no". ttl_cache doesn't keep None, so the next call asks again.
    """
    try:
        return found_by_ldap_filter(username)
    except Exception as e:
        logger.error("Couldn't check HPC access for %s: %s", username, e)
        return None


def found_by_ldap_filter(username) -> bool:
    """Whether HPC_ACCESS_LDAP_FILTER, with `username` in it, finds an entry. Raises if it can't say."""
    import ldap.filter

    template = getattr(settings, "HPC_ACCESS_LDAP_FILTER", None)
    if not template:
        raise ValueError("HPC_ACCESS_LDAP_FILTER is not set")
    search_base = getattr(settings, "HPC_ACCESS_LDAP_BASE", None) or settings.LDAP_USER_SEARCH_BASE
    connection = ldap_connection()
    connection.search(
        search_base=search_base,
        search_filter=template.format(username=ldap.filter.escape_filter_chars(username)),
        attributes=[],
        size_limit=1,
    )
    return bool(connection.entries)
