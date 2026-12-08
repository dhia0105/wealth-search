from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import get_settings
from app.main import create_app
from app.maintenance import apply_retention
from app.observability import pseudonymise_ip
from tests.integration.helpers import create_client, create_document


def _audit(db_engine, resource_id: str) -> list[dict]:
    with db_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT action, request_id, details FROM audit_events "
                "WHERE resource_id = :id ORDER BY id"
            ),
            {"id": resource_id},
        ).mappings()
        return [dict(row) for row in rows]


def _document_exists(db_engine, document_id: str) -> bool:
    with db_engine.connect() as conn:
        return bool(
            conn.scalar(text("SELECT 1 FROM documents WHERE id = :id"), {"id": document_id})
        )


def test_audit_trail_records_writes_with_request_id(api, db_engine):
    response = api.post(
        "/clients",
        json={"first_name": "Ada", "last_name": "Audit", "email": "ada@example.com"},
        headers={"X-Request-ID": "audit-test-1"},
    )
    client_id = response.json()["id"]
    api.get(f"/clients/{client_id}", headers={"X-Request-ID": "audit-test-read"})
    document = api.post(
        f"/clients/{client_id}/documents",
        json={"title": "Passport", "content": "Passport of Ada Audit."},
        headers={"X-Request-ID": "audit-test-2"},
    ).json()

    client_events = _audit(db_engine, client_id)
    assert [(e["action"], e["request_id"]) for e in client_events] == [
        ("client.created", "audit-test-1"),
        ("client.read", "audit-test-read"),
    ]
    api.get(f"/documents/{document['id']}", headers={"X-Request-ID": "audit-test-3"})
    document_events = _audit(db_engine, document["id"])
    assert [(e["action"], e["request_id"]) for e in document_events] == [
        ("document.created", "audit-test-2"),
        ("document.ingested", "audit-test-2"),
        ("document.read", "audit-test-3"),
    ]


def test_audit_entries_contain_no_personal_data(api, db_engine):
    client = create_client(api, first_name="Secret", last_name="Person", email="secret@example.com")
    create_document(api, client["id"], "Bank statement", "Balance of Secret Person: 1,000.")
    with db_engine.connect() as conn:
        dump = " ".join(
            str(row) for row in conn.execute(text("SELECT details FROM audit_events"))
        ).lower()
    assert "secret" not in dump
    assert "person" not in dump


def test_retention_deletes_only_expired_documents(api, db_engine):
    client = create_client(api)
    old = create_document(api, client["id"], "Old statement", "Statement from long ago.")
    new = create_document(api, client["id"], "New statement", "Statement from this month.")
    with db_engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET created_at = now() - :age WHERE id = :id"),
            {"age": timedelta(days=40), "id": old["id"]},
        )

    assert apply_retention(api.app.state.session_factory, retention_days=30) == 1
    assert not _document_exists(db_engine, old["id"])
    assert _document_exists(db_engine, new["id"])
    assert [e["action"] for e in _audit(db_engine, old["id"])][-1] == "document.expired"


def test_search_is_audited_with_result_ids_but_never_the_query(api, advisor, db_engine):
    client = create_client(api, first_name="Quentin", last_name="Query", email="q@example.com")
    api.get("/search", params={"q": "Quentin Query", "type": "client"})
    with db_engine.connect() as conn:
        row = conn.execute(
            text("SELECT advisor_id, details FROM audit_events WHERE action = 'search.performed'")
        ).one()
    assert str(row.advisor_id) == advisor["id"]
    assert row.details["client_ids"] == [client["id"]]
    assert row.details["result_count"] == 1
    assert row.details["type"] == "client"
    assert "quentin" not in str(row.details).lower()


@pytest.mark.parametrize("key", [None, "test-audit-key"])
def test_client_ip_is_stored_only_as_a_keyed_hash(api, advisor, db_engine, monkeypatch, key):
    # The key comes from the app's own settings; the environment must not override it.
    monkeypatch.setenv("AUDIT_IP_KEY", "environment-key")
    get_settings.cache_clear()
    settings = api.app.state.settings.model_copy(update={"audit_ip_key": key})
    try:
        with TestClient(create_app(settings), headers={"X-API-Key": advisor["api_key"]}) as app:
            create_client(app)
    finally:
        get_settings.cache_clear()
    with db_engine.connect() as conn:
        stored = conn.scalar(
            text("SELECT client_ip FROM audit_events WHERE action = 'client.created'")
        )
    assert stored == pseudonymise_ip("testclient", key)  # TestClient's client address
    assert stored != "testclient"
