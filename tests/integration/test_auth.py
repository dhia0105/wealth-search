"""API keys and advisor isolation: an advisor only ever sees and changes their own data."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.admin import AdminError, create_advisor, disable_advisor, enable_advisor, rotate_key
from app.ratelimit import RateLimiter
from tests.integration.helpers import create_client, create_document

NEW_CLIENT = {"first_name": "Ann", "last_name": "Lee", "email": "ann@example.com"}


@pytest.mark.parametrize("headers", [{"X-API-Key": ""}, {"X-API-Key": "ws_not-a-real-key"}])
def test_requests_without_a_valid_key_are_401(api, headers):
    for response in (
        api.post("/clients", json=NEW_CLIENT, headers=headers),
        api.get("/search", params={"q": "Ann"}, headers=headers),
    ):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "ApiKey"


def test_health_needs_no_key(api):
    assert api.get("/health/live", headers={"X-API-Key": ""}).status_code == 200


def test_search_only_returns_the_callers_data(api, make_advisor):
    john = create_client(api, first_name="John", last_name="Doe", email="john@example.com")
    create_document(api, john["id"], "Utility bill - March 2026", "Electricity bill for John Doe.")
    other = make_advisor()

    assert api.get("/search", params={"q": "John Doe"}).json()  # the owner finds both
    for query in ("John Doe", "electricity", "address proof"):
        response = api.get("/search", params={"q": query}, headers=other["headers"])
        assert response.status_code == 200
        assert response.json() == [], query


def test_cannot_read_another_advisors_client(api, make_advisor):
    client = create_client(api)
    other = make_advisor()
    response = api.get(f"/clients/{client['id']}", headers=other["headers"])
    assert response.status_code == 404  # same as a client that does not exist


def test_cannot_read_another_advisors_document(api, make_advisor):
    client = create_client(api)
    document = create_document(api, client["id"], "Passport", "Passport scan.")
    other = make_advisor()
    response = api.get(f"/documents/{document['id']}", headers=other["headers"])
    assert response.status_code == 404  # same as a document that does not exist


def test_cannot_add_documents_to_another_advisors_client(api, make_advisor):
    john = create_client(api)
    other = make_advisor()
    response = api.post(
        f"/clients/{john['id']}/documents",
        json={"title": "t", "content": "c"},
        headers=other["headers"],
    )
    assert response.status_code == 404  # not 403: does not reveal that the client exists


def test_client_email_is_unique_per_advisor(api, make_advisor):
    assert api.post("/clients", json=NEW_CLIENT).status_code == 201
    assert api.post("/clients", json=NEW_CLIENT).status_code == 409
    other = make_advisor()
    assert api.post("/clients", json=NEW_CLIENT, headers=other["headers"]).status_code == 201


def test_clients_and_documents_are_stored_with_their_advisor(api, advisor, db_engine):
    client = create_client(api)
    document = create_document(api, client["id"], "Passport", "Passport scan.")
    with db_engine.connect() as conn:
        client_owner = conn.scalar(
            text("SELECT advisor_id FROM clients WHERE id = :id"), {"id": client["id"]}
        )
        document_owner = conn.scalar(
            text("SELECT advisor_id FROM documents WHERE id = :id"), {"id": document["id"]}
        )
        audit_owners = set(
            conn.scalars(
                text("SELECT advisor_id FROM audit_events WHERE resource_id IN (:c, :d)"),
                {"c": client["id"], "d": document["id"]},
            )
        )
    assert str(client_owner) == str(document_owner) == advisor["id"]
    assert {str(owner) for owner in audit_owners} == {advisor["id"]}


def test_database_rejects_document_owned_by_another_advisor(api, make_advisor, db_engine):
    client = create_client(api)
    other = make_advisor()
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO documents (id, client_id, advisor_id, title, content) "
                "VALUES (gen_random_uuid(), :client, :advisor, 't', 'c')"
            ),
            {"client": client["id"], "advisor": other["id"]},
        )


def test_api_key_is_stored_hashed(advisor, db_engine):
    with db_engine.connect() as conn:
        stored = conn.scalar(
            text("SELECT api_key_hash FROM advisors WHERE id = :id"), {"id": advisor["id"]}
        )
    assert stored != advisor["api_key"]
    assert len(stored) == 64


def test_rotating_a_key_revokes_the_old_one(api, session_factory):
    with session_factory() as session:
        created, old_key = create_advisor(session, "rotate@example.com")
        new_key = rotate_key(session, "rotate@example.com")
    assert api.post("/clients", json=NEW_CLIENT, headers={"X-API-Key": old_key}).status_code == 401
    assert api.post("/clients", json=NEW_CLIENT, headers={"X-API-Key": new_key}).status_code == 201


def test_disabled_advisor_is_rejected_until_enabled(api, session_factory):
    headers = {}
    with session_factory() as session:
        _, headers["X-API-Key"] = create_advisor(session, "leaver@example.com")
        disable_advisor(session, "Leaver@Example.com")  # email lookup ignores case
    assert api.get("/search", params={"q": "x"}, headers=headers).status_code == 401

    with session_factory() as session, pytest.raises(AdminError, match="disabled"):
        rotate_key(session, "leaver@example.com")  # must not silently re-enable

    with session_factory() as session:
        enable_advisor(session, "leaver@example.com")
    assert api.get("/search", params={"q": "x"}, headers=headers).status_code == 200


def test_rate_limit_applies_before_authentication(api):
    api.app.state.rate_limiter = RateLimiter("2/minute", "memory://")
    try:
        codes = [
            api.get("/search", params={"q": "x"}, headers={"X-API-Key": "wrong"}).status_code
            for _ in range(3)
        ]
    finally:
        api.app.state.rate_limiter = None
    assert codes == [401, 401, 429]  # guessing keys is throttled too


def test_moving_a_client_to_another_advisor_moves_its_documents(api, make_advisor, db_engine):
    client = create_client(api)
    document = create_document(api, client["id"], "Passport", "Passport scan.")
    other = make_advisor()
    with db_engine.begin() as conn:
        conn.execute(
            text("UPDATE clients SET advisor_id = :advisor WHERE id = :client"),
            {"advisor": other["id"], "client": client["id"]},
        )
        owner = conn.scalar(
            text("SELECT advisor_id FROM documents WHERE id = :id"), {"id": document["id"]}
        )
    assert str(owner) == other["id"]
    assert api.get("/search", params={"q": "passport"}).json() == []
    assert api.get("/search", params={"q": "passport"}, headers=other["headers"]).json()


@pytest.mark.parametrize("email", ["not-an-email", "advisor@example.com"])
def test_create_advisor_rejects_invalid_or_duplicate_email(session_factory, advisor, email):
    with session_factory() as session, pytest.raises(AdminError):
        create_advisor(session, email)


def test_advisors_sharing_an_ip_have_their_own_rate_limit(api, make_advisor):
    """An office behind one IP must not share a single quota between its advisors."""
    other = make_advisor()["headers"]
    api.app.state.advisor_rate_limiter = RateLimiter("2/minute", "memory://", scope="advisor")
    try:
        first = [api.get("/search", params={"q": "x"}).status_code for _ in range(3)]
        second = api.get("/search", params={"q": "x"}, headers=other).status_code
    finally:
        api.app.state.advisor_rate_limiter = None
    assert first == [200, 200, 429]
    assert second == 200
