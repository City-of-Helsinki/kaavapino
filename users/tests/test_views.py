import pytest
from rest_framework.test import APIClient

from users.tests.factories import UserFactory


@pytest.mark.django_db
def test_user_me_returns_authenticated_user():
    user = UserFactory(hide_from_ui=True, username="hidden-user")
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get("/v1/users/me/")

    assert response.status_code == 200
    assert response.json() == {
        "id": str(user.uuid),
        "department_name": user.department_name,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "is_active": user.is_active,
        "is_staff": user.is_staff,
        "email": user.email,
        "privilege": None,
        "privilege_name": "Ei roolia",
        "role_name": None,
        "ad_id": user.ad_id,
    }


@pytest.mark.django_db
def test_user_me_requires_authentication():
    response = APIClient().get("/v1/users/me/")

    assert response.status_code == 401
