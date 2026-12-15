"""Fixtures that build ColdFront's objects, for a plugin's conftest.py to load:

    pytest_plugins = ["coldfront_utils.testing.fixtures"]

Each make_* fixture hands back a function, so a test can make as many as it needs. Status, role and type
rows are fetched by name or created, so they can be named freely and are never made twice. A plugin keeps
its own `project` or `pi` fixture, built on these, where its tests want particular values.
"""

import itertools

import pytest
from django.contrib.auth.models import Permission, User
from django_q.signals import pre_enqueue

from coldfront.core.allocation.models import Allocation, AllocationAttributeType, AllocationStatusChoice
from coldfront.core.allocation.models import AttributeType as AllocationAttributeKind
from coldfront.core.field_of_science.models import FieldOfScience
from coldfront.core.project.models import AttributeType as ProjectAttributeKind
from coldfront.core.project.models import (
    Project,
    ProjectAttribute,
    ProjectAttributeType,
    ProjectStatusChoice,
    ProjectUser,
    ProjectUserRoleChoice,
    ProjectUserStatusChoice,
)
from coldfront.core.resource.models import Resource, ResourceType


@pytest.fixture
def make_user(db):
    """A user by username, with an @example.edu address; staff, superuser and "app_label.codename" perms as asked."""

    def create_test_user(username, *, staff=False, superuser=False, perms=(), **fields):
        user = User.objects.create_user(
            username, f"{username}@example.edu", "secret", is_staff=staff, is_superuser=superuser, **fields
        )
        for name in perms:
            app_label, codename = name.split(".")
            user.user_permissions.add(Permission.objects.get(content_type__app_label=app_label, codename=codename))
        # has_perm caches a user's permissions on first use, so hand back a fresh copy
        return User.objects.get(pk=user.pk)

    return create_test_user


@pytest.fixture
def make_member(db, make_user):
    """Put a user, or a new user by username, on a project with the named role and status."""

    def add_project_member(project, user, role="User", status="Active"):
        if isinstance(user, str):
            user = make_user(user)
        return ProjectUser.objects.create(
            project=project,
            user=user,
            role=ProjectUserRoleChoice.objects.get_or_create(name=role)[0],
            status=ProjectUserStatusChoice.objects.get_or_create(name=status)[0],
        )

    return add_project_member


@pytest.fixture
def make_project(db, make_user, make_member):
    """A project, Active unless told, whose PI is also its Manager unless pi_as_manager=False.

    The PI is made if not given: pi01, pi02 and so on. ColdFront's own project form makes the PI a Manager, so
    a project made any other way would let them do less than they can on a real site.
    """
    numbers = itertools.count(1)

    def create_test_project(pi=None, title="Ocean Modelling", status="Active", *, pi_as_manager=True, **fields):
        number = next(numbers)
        project = Project.objects.create(
            title=title,
            pi=pi or make_user(f"pi{number:02d}"),
            description="a project made by the tests",
            field_of_science=FieldOfScience.objects.get_or_create(description="Other")[0],
            status=ProjectStatusChoice.objects.get_or_create(name=status)[0],
            **fields,
        )
        if pi_as_manager:
            make_member(project, project.pi, role="Manager")
        return project

    return create_test_project


@pytest.fixture
def make_project_attribute(db):
    """Give a project a Text attribute, creating its type the first time."""

    def add_project_attribute(project, name, value, is_private=False):
        attribute_type = ProjectAttributeType.objects.get_or_create(
            name=name,
            defaults={
                "attribute_type": ProjectAttributeKind.objects.get_or_create(name="Text")[0],
                "is_private": is_private,
            },
        )[0]
        return ProjectAttribute.objects.create(project=project, proj_attr_type=attribute_type, value=value)

    return add_project_attribute


@pytest.fixture
def make_resource(db):
    """A resource by name, of the named resource type (Storage unless told)."""

    def create_test_resource(name, resource_type="Storage"):
        return Resource.objects.create(
            name=name,
            description="a resource made by the tests",
            resource_type=ResourceType.objects.get_or_create(
                name=resource_type, defaults={"description": resource_type}
            )[0],
        )

    return create_test_resource


@pytest.fixture
def make_allocation_attribute_type(db):
    """An allocation attribute type by name, Text unless told, created the first time."""

    def get_or_create_allocation_attribute_type(name, attribute_type="Text", is_private=False):
        return AllocationAttributeType.objects.get_or_create(
            name=name,
            defaults={
                "attribute_type": AllocationAttributeKind.objects.get_or_create(name=attribute_type)[0],
                "is_private": is_private,
            },
        )[0]

    return get_or_create_allocation_attribute_type


@pytest.fixture
def make_allocation(db, make_allocation_attribute_type):
    """An allocation of a project on the given resources, Active unless told, with any {name: value} attributes."""

    def create_test_allocation(project, *resources, status="Active", attributes=None, **fields):
        allocation = Allocation.objects.create(
            project=project,
            status=AllocationStatusChoice.objects.get_or_create(name=status)[0],
            justification=fields.pop("justification", "made by the tests"),
            **fields,
        )
        allocation.resources.add(*resources)
        for name, value in (attributes or {}).items():
            allocation.allocationattribute_set.create(
                allocation_attribute_type=make_allocation_attribute_type(name), value=value
            )
        return allocation

    return create_test_allocation


@pytest.fixture
def queued_packages():
    """The packages of the tasks queued during a test, as the pre_enqueue receivers left them."""
    seen = []

    def record_package(sender, task, **kwargs):
        seen.append(dict(task))

    # connected after the apps' own receivers, so it sees the package they stamped
    pre_enqueue.connect(record_package, dispatch_uid="coldfront-utils-testing-queued-packages")
    yield seen
    pre_enqueue.disconnect(dispatch_uid="coldfront-utils-testing-queued-packages")
