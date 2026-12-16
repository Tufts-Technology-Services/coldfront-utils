"""coldfront_utils.testing.fixtures: the make_* fixtures plugins share, loaded through pytest_plugins in conftest.py."""

import pytest
from django_q.tasks import async_task

from coldfront.core.allocation.models import AllocationAttribute

pytestmark = pytest.mark.django_db


def test_make_user_gives_a_plain_user(make_user):
    user = make_user("jdoe01")

    assert (user.username, user.email, user.is_staff, user.is_superuser) == (
        "jdoe01",
        "jdoe01@example.edu",
        False,
        False,
    )


def test_make_user_can_make_staff_and_superusers(make_user):
    assert make_user("staff01", staff=True).is_staff
    assert make_user("admin01", superuser=True).is_superuser


def test_make_user_grants_permissions_and_sees_them_straight_away(make_user):
    user = make_user("viewer01", perms=["project.can_view_all_projects"])

    assert user.has_perm("project.can_view_all_projects")


def test_make_project_gives_an_active_project_whose_pi_is_a_manager(make_project, make_user):
    pi = make_user("asmith02")

    project = make_project(pi=pi)

    assert project.status.name == "Active"
    assert project.pi == pi
    member = project.projectuser_set.get(user=pi)
    assert (member.role.name, member.status.name) == ("Manager", "Active")


def test_make_project_takes_a_title_and_status_and_can_leave_the_pi_off_the_members(make_project):
    project = make_project(title="Smith Lab", status="New", pi_as_manager=False)

    assert (project.title, project.status.name) == ("Smith Lab", "New")
    assert not project.projectuser_set.exists()


def test_projects_made_one_after_another_dont_clash(make_project):
    first, second = make_project(), make_project()

    assert first.pi != second.pi


def test_make_member_puts_a_user_on_a_project(make_project, make_member):
    project = make_project()

    member = make_member(project, "jdoe01", role="Manager", status="Removed")

    assert (member.user.username, member.role.name, member.status.name) == ("jdoe01", "Manager", "Removed")


def test_make_member_takes_an_existing_user(make_project, make_member, make_user):
    project, user = make_project(), make_user("jdoe01")

    assert make_member(project, user).user == user


def test_make_project_attribute_creates_its_type_once(make_project, make_project_attribute):
    first, second = make_project(), make_project()

    one = make_project_attribute(first, "Group", "smith_lab")
    other = make_project_attribute(second, "Group", "jones_lab", is_private=True)

    assert one.proj_attr_type == other.proj_attr_type
    assert (one.value, one.project) == ("smith_lab", first)


def test_make_resource_gives_a_storage_resource_unless_told(make_resource):
    assert make_resource("Tier 1 HPC").resource_type.name == "Storage"
    assert make_resource("Research Cluster", resource_type="Cluster").resource_type.name == "Cluster"


def test_make_allocation_puts_an_active_allocation_on_the_resources(make_project, make_resource, make_allocation):
    project, storage = make_project(), make_resource("Tier 1 HPC")

    allocation = make_allocation(project, storage)

    assert allocation.project == project
    assert allocation.status.name == "Active"
    assert list(allocation.resources.all()) == [storage]


def test_make_allocation_takes_a_status_and_attributes(make_project, make_allocation):
    allocation = make_allocation(make_project(), status="New", attributes={"Storage Quota (TB)": "5"})

    assert allocation.status.name == "New"
    assert allocation.get_attribute("Storage Quota (TB)") == "5"


def test_make_allocation_attribute_type_creates_a_text_type_once(make_allocation_attribute_type):
    first = make_allocation_attribute_type("share_path")

    assert make_allocation_attribute_type("share_path") == first
    assert first.attribute_type.name == "Text"
    assert not AllocationAttribute.objects.exists()


def test_queued_packages_records_what_each_queued_task_carried(queued_packages):
    async_task("math.floor", 1.5, task_name="floor-it", sync=True)

    assert [package["name"] for package in queued_packages] == ["floor-it"]
