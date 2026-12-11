from unittest import mock

import pytest
from django.core.cache import cache
from django.test import override_settings

from coldfront.core.test_helpers import factories as f

from coldfront_utils.util.hpc_access import (
    REQUIRES_HPC_ACCOUNT_ATTRIBUTE_NAME,
    has_hpc_access,
    ldap_connection,
    project_requires_hpc_account,
)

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


def storage_resource(name, requires_hpc_account=None):
    """A resource, with its requires_hpc_account attribute set to `requires_hpc_account` ("Yes" or "No") if given."""
    resource = f.ResourceFactory(name=name)
    if requires_hpc_account is not None:
        f.ResourceAttributeFactory(
            resource=resource,
            resource_attribute_type=f.ResourceAttributeTypeFactory(
                name=REQUIRES_HPC_ACCOUNT_ATTRIBUTE_NAME, attribute_type__name="Yes/No"
            ),
            value=requires_hpc_account,
        )
    return resource


def allocation_on(project, *resources, status="Active"):
    allocation = f.AllocationFactory(project=project, status=f.AllocationStatusChoiceFactory(name=status))
    allocation.resources.set(resources)
    return allocation


@pytest.fixture
def hpc_storage(db):
    return storage_resource("Tier 1 HPC", requires_hpc_account="Yes")


@pytest.fixture
def research_project(db):
    return f.ProjectFactory()


def test_project_with_an_active_allocation_on_hpc_storage_requires_an_account(research_project, hpc_storage):
    allocation_on(research_project, hpc_storage)

    assert project_requires_hpc_account(research_project) is True


@pytest.mark.parametrize("status", ["New", "Renewal Requested"])
def test_an_allocation_on_its_way_to_active_counts(research_project, hpc_storage, status):
    """Members added while the request waits for approval will need the account once it's approved."""
    allocation_on(research_project, hpc_storage, status=status)

    assert project_requires_hpc_account(research_project) is True


@pytest.mark.parametrize("status", ["Denied", "Expired", "Revoked", "Inactive"])
def test_an_allocation_that_is_over_doesnt_count(research_project, hpc_storage, status):
    allocation_on(research_project, hpc_storage, status=status)

    assert project_requires_hpc_account(research_project) is False


def test_storage_that_says_no_doesnt_require_an_account(research_project):
    allocation_on(research_project, storage_resource("Tier 1 RStore", requires_hpc_account="No"))

    assert project_requires_hpc_account(research_project) is False


def test_storage_without_the_attribute_doesnt_require_an_account(research_project, hpc_storage):
    """hpc_storage makes the attribute type exist, so this is a resource that has no value for it."""
    allocation_on(research_project, storage_resource("Tier 2 Storage"))

    assert project_requires_hpc_account(research_project) is False


def test_without_the_attribute_type_nothing_requires_an_account(research_project):
    allocation_on(research_project, storage_resource("Tier 1 HPC"))

    assert project_requires_hpc_account(research_project) is False


def test_project_without_allocations_doesnt_require_an_account(research_project, hpc_storage):
    assert project_requires_hpc_account(research_project) is False


def test_one_hpc_allocation_among_others_is_enough(research_project, hpc_storage):
    allocation_on(research_project, storage_resource("Tier 1 RStore", requires_hpc_account="No"))
    allocation_on(research_project, hpc_storage)

    assert project_requires_hpc_account(research_project) is True


def test_the_active_allocation_must_be_the_one_on_hpc_storage(research_project, hpc_storage):
    """An Active allocation elsewhere and an Expired one on HPC storage don't add up to a requirement."""
    allocation_on(research_project, storage_resource("Tier 1 RStore", requires_hpc_account="No"))
    allocation_on(research_project, hpc_storage, status="Expired")

    assert project_requires_hpc_account(research_project) is False


def test_another_projects_hpc_allocation_doesnt_count(research_project, hpc_storage):
    allocation_on(f.ProjectFactory(), hpc_storage)
    allocation_on(research_project, storage_resource("Tier 1 RStore", requires_hpc_account="No"))

    assert project_requires_hpc_account(research_project) is False
