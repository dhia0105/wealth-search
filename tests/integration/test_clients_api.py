import uuid

import pytest

from tests.integration.helpers import create_client


def test_create_client_returns_201(api):
    response = api.post(
        "/clients",
        json={
            "first_name": "John",
            "last_name": "Doe",
            "email": "john.doe@example.com",
            "description": "Retired surgeon",
            "social_links": ["https://linkedin.com/in/jd"],
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert uuid.UUID(body["id"])
    assert body["first_name"] == "John"
    assert body["social_links"] == ["https://linkedin.com/in/jd"]
    assert "created_at" in body
    assert response.headers["location"] == f"/clients/{body['id']}"


def test_duplicate_email_is_conflict_case_insensitive(api):
    create_client(api, email="dup@example.com")
    response = api.post(
        "/clients", json={"first_name": "A", "last_name": "B", "email": "DUP@example.com"}
    )
    assert response.status_code == 409
    assert "already have a client with this email" in response.json()["detail"]


def test_invalid_payload_is_422(api):
    assert api.post("/clients", json={"first_name": "A", "last_name": "B"}).status_code == 422
    assert (
        api.post(
            "/clients", json={"first_name": "A", "last_name": "B", "email": "nope"}
        ).status_code
        == 422
    )


def test_get_client(api):
    created = create_client(api)
    response = api.get(f"/clients/{created['id']}")
    assert response.status_code == 200
    assert response.json() == created


@pytest.mark.parametrize("client_id", [str(uuid.uuid4()), "not-a-uuid"])
def test_unknown_client_is_404(api, client_id):
    assert api.get(f"/clients/{client_id}").status_code == 404


def test_no_list_or_delete_endpoints(api):
    client = create_client(api)
    assert api.get("/clients").status_code == 405
    assert api.delete(f"/clients/{client['id']}").status_code == 405
    assert api.get(f"/clients/{client['id']}/documents").status_code == 405
    assert api.delete(f"/documents/{uuid.uuid4()}").status_code == 405
