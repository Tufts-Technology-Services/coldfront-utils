from unittest import mock

import pytest
from django.core.cache import cache
from django.test import override_settings

from coldfront_utils.util.hpc_access import has_hpc_access, ldap_connection

LDAP_FILTER = "(&(sAMAccountName={username})(memberOf=CN=hpc_users,OU=Groups,DC=example,DC=edu))"


@pytest.fixture(autouse=True)
def empty_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def ldap():
    """The LDAP connection has_hpc_access searches, finding nothing unless a test sets `entries`."""
    with (
        mock.patch("coldfront_utils.util.hpc_access.ldap_connection") as connect,
        override_settings(LDAP_USER_SEARCH_BASE="DC=example,DC=edu", HPC_ACCESS_LDAP_FILTER=LDAP_FILTER),
    ):
        connection = connect.return_value
        connection.entries = []
        yield connection


def test_entry_found_means_access(ldap):
    ldap.entries = [mock.Mock()]

    assert has_hpc_access("jdoe01") is True
    ldap.search.assert_called_once_with(
        search_base="DC=example,DC=edu",
        search_filter="(&(sAMAccountName=jdoe01)(memberOf=CN=hpc_users,OU=Groups,DC=example,DC=edu))",
        attributes=[],
        size_limit=1,
    )


def test_nothing_found_means_no_access(ldap):
    assert has_hpc_access("jdoe01") is False


def test_username_is_escaped_in_the_filter(ldap):
    """A username can't widen the filter: *, ( and ) are escaped."""
    has_hpc_access("j*doe(01)")

    assert ldap.search.call_args.kwargs["search_filter"].startswith(r"(&(sAMAccountName=j\2adoe\2801\29)")


@override_settings(HPC_ACCESS_LDAP_BASE="OU=Groups,DC=example,DC=edu")
def test_search_base_can_be_set_apart_from_the_user_search(ldap):
    """For a filter that finds groups (posixGroup memberUid), which often live elsewhere."""
    has_hpc_access("jdoe01")

    assert ldap.search.call_args.kwargs["search_base"] == "OU=Groups,DC=example,DC=edu"


@pytest.mark.parametrize("found", [True, False])
def test_answer_is_cached_for_five_minutes(ldap, found):
    ldap.entries = [mock.Mock()] if found else []

    with mock.patch.object(cache, "set", wraps=cache.set) as cache_set:
        has_hpc_access("jdoe01")
        has_hpc_access("jdoe01")

    ldap.search.assert_called_once()
    assert cache_set.call_args.kwargs["timeout"] == 5 * 60


def test_without_a_filter_it_cant_check(ldap):
    with override_settings(HPC_ACCESS_LDAP_FILTER=None):
        assert has_hpc_access("jdoe01") is None
    ldap.search.assert_not_called()


def test_a_failed_search_cant_check_and_isnt_cached(ldap):
    ldap.search.side_effect = OSError("LDAP is down")

    assert has_hpc_access("jdoe01") is None
    assert has_hpc_access("jdoe01") is None
    assert ldap.search.call_count == 2


def test_a_failed_connection_cant_check(ldap):
    with mock.patch("coldfront_utils.util.hpc_access.ldap_connection", side_effect=OSError("can't bind")):
        assert has_hpc_access("jdoe01") is None


def test_connection_is_coldfronts_ldap_user_search():
    with mock.patch("coldfront.plugins.ldap_user_search.utils.LDAPUserSearch") as search_class:
        assert ldap_connection() is search_class.return_value.conn
