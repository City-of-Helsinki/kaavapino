from datetime import date

import pytest
from django.test import RequestFactory
from django.urls import reverse
from rest_framework.test import APIClient

from projects.models import (
    Attribute,
    Deadline,
    OverviewFilter,
    OverviewFilterAttribute,
    Project,
    ProjectDeadline,
)
from projects.views import ProjectViewSet


@pytest.mark.unit
def test_parse_date_range_swaps_reversed_dates():
    result = ProjectViewSet()._parse_date_range(
        "2026-12-31", "2026-01-01", today=date(2026, 6, 15)
    )

    assert result == (date(2026, 1, 1), date(2026, 12, 31), 2026)


@pytest.mark.unit
def test_parse_date_range_defaults_invalid_dates():
    result = ProjectViewSet()._parse_date_range(
        "invalid", None, today=date(2026, 6, 15)
    )

    assert result == (date(2026, 1, 1), date(2026, 12, 31), 2026)


@pytest.mark.unit
def test_parse_date_range_preserves_valid_dates():
    result = ProjectViewSet()._parse_date_range(
        "2026-03-10", "2027-02-20", today=date(2026, 6, 15)
    )

    assert result == (date(2026, 3, 10), date(2027, 2, 20), 2027)


@pytest.mark.django_db
def test_project_list_filters_status_and_hides_other_users_private_projects(
    f_user, f_user2, project_factory
):
    client = APIClient()
    client.force_authenticate(user=f_user)
    public_active = project_factory(public=True)
    own_private_active = project_factory(user=f_user, public=False)
    project_factory(user=f_user2, public=False)
    public_onhold = project_factory(onhold=True)
    public_archived = project_factory(archived=True)
    url = reverse("projects-list")

    active_response = client.get(url, {"status": "active"})
    assert active_response.status_code == 200
    assert {project["id"] for project in active_response.json()["results"]} == {
        public_active.pk,
        own_private_active.pk,
    }

    onhold_response = client.get(url, {"status": "onhold"})
    assert {project["id"] for project in onhold_response.json()["results"]} == {
        public_onhold.pk,
    }

    archived_response = client.get(url, {"status": "archived"})
    assert {project["id"] for project in archived_response.json()["results"]} == {
        public_archived.pk,
    }


@pytest.mark.django_db
def test_project_list_filters_own_and_included_users(f_user, f_user2, project_factory):
    client = APIClient()
    client.force_authenticate(user=f_user)
    own_project = project_factory(user=f_user)
    other_project = project_factory(user=f_user2)
    url = reverse("projects-list")

    own_response = client.get(url, {"status": "own"})
    assert own_response.status_code == 200
    assert {project["id"] for project in own_response.json()["results"]} == {
        own_project.pk,
    }

    included_users_response = client.get(url, {"includes_users": str(f_user2.uuid)})
    assert included_users_response.status_code == 200
    assert {project["id"] for project in included_users_response.json()["results"]} == {
        other_project.pk,
    }


@pytest.mark.django_db
def test_project_list_includes_projects_with_matching_user_attribute(
    f_user, f_user2, f_user_attribute, project_factory
):
    client = APIClient()
    client.force_authenticate(user=f_user)
    project = project_factory(
        user=f_user,
        attribute_data={f_user_attribute.identifier: str(f_user2.uuid)},
    )

    response = client.get(
        reverse("projects-list"), {"includes_users": str(f_user2.uuid)}
    )

    assert response.status_code == 200
    assert {result["id"] for result in response.json()["results"]} == {project.pk}


@pytest.mark.django_db
def test_admin_project_list_includes_other_users_private_projects(
    f_admin, f_user2, project_factory
):
    client = APIClient()
    client.force_authenticate(user=f_admin)
    private_project = project_factory(user=f_user2, public=False)

    response = client.get(reverse("projects-list"), {"status": "active"})

    assert response.status_code == 200
    assert {project["id"] for project in response.json()["results"]} == {
        private_project.pk,
    }


@pytest.mark.django_db
def test_project_list_does_not_fetch_deadline_data(
    f_user, f_project, monkeypatch
):
    client = APIClient()
    client.force_authenticate(user=f_user)
    monkeypatch.setattr(
        "projects.serializers.project.ProjectDeadlineSerializer.data",
        property(lambda serializer: pytest.fail("deadline data was serialized")),
    )

    response = client.get(reverse("projects-list"), {"status": "active"})

    assert response.status_code == 200
    assert "deadlines" not in response.json()["results"][0]
    assert "phase_start_date" not in response.json()["results"][0]


@pytest.fixture
def f_project_with_deadline(f_project):
    deadline = Deadline.objects.create(
        abbreviation="T1",
        phase=f_project.phase,
        subtype=f_project.subtype,
        index=1,
    )
    project_deadline = ProjectDeadline.objects.create(
        deadline=deadline,
        project=f_project,
        date=date(2026, 1, 10),
    )
    f_project.deadlines.add(project_deadline)
    return f_project


@pytest.mark.django_db
def test_project_deadlines_returns_data_keyed_by_requested_visible_ids(
    f_user, f_user2, f_project_with_deadline, project_factory
):
    other_private = project_factory(user=f_user2, public=False)
    client = APIClient()
    client.force_authenticate(user=f_user)

    response = client.get(
        reverse("projects-deadlines"),
        {"ids": f"{f_project_with_deadline.pk},{other_private.pk},999999"},
    )

    assert response.status_code == 200
    data = response.json()
    assert list(data) == [str(f_project_with_deadline.pk)]
    project_data = data[str(f_project_with_deadline.pk)]
    assert project_data["phase_start_date"] == "2026-01-10"
    assert project_data["deadlines"][0]["abbreviation"] == "T1"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "ids",
    [None, "", "1,abc", ",".join(str(i) for i in range(1, 102))],
)
def test_project_deadlines_rejects_invalid_ids(f_user, ids):
    client = APIClient()
    client.force_authenticate(user=f_user)
    params = {} if ids is None else {"ids": ids}

    response = client.get(reverse("projects-deadlines"), params)

    assert response.status_code == 400


@pytest.mark.django_db
def test_get_query_ors_values_within_filter_and_ands_separate_filters(
    f_user, project_factory
):
    area_attribute = Attribute.objects.create(
        name="Area", identifier="area", value_type=Attribute.TYPE_SHORT_STRING
    )
    category_attribute = Attribute.objects.create(
        name="Category", identifier="category", value_type=Attribute.TYPE_SHORT_STRING
    )
    area_filter = OverviewFilter.objects.create(name="Area", identifier="area_filter")
    category_filter = OverviewFilter.objects.create(
        name="Category", identifier="category_filter"
    )
    OverviewFilterAttribute.objects.create(
        attribute=area_attribute, overview_filter=area_filter
    )
    OverviewFilterAttribute.objects.create(
        attribute=category_attribute, overview_filter=category_filter
    )
    matching_north = project_factory(
        user=f_user, attribute_data={"area": "north", "category": "housing"}
    )
    matching_south = project_factory(
        user=f_user, attribute_data={"area": "south", "category": "housing"}
    )
    project_factory(user=f_user, attribute_data={"area": "north", "category": "retail"})
    project_factory(user=f_user, attribute_data={"area": "east", "category": "housing"})

    view = ProjectViewSet()
    view.action_map = {"get": "list"}
    view.request = view.initialize_request(
        RequestFactory().get(
            "/",
            {"area_filter": "north,south", "category_filter": "housing"},
        )
    )
    query = view._get_query({
        area_filter: [area_filter.attributes.get()],
        category_filter: [category_filter.attributes.get()],
    })

    assert set(Project.objects.filter(query).values_list("pk", flat=True)) == {
        matching_north.pk,
        matching_south.pk,
    }