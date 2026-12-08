import uuid

import pytest

from tests.integration.helpers import create_client, create_document


def test_create_document_returns_201_with_summary(api):
    client = create_client(api)
    response = api.post(
        f"/clients/{client['id']}/documents",
        json={"title": "Utility bill", "content": "Electricity bill for March. Amount due $120."},
    )
    assert response.status_code == 201
    body = response.json()
    assert response.headers["location"] == f"/documents/{body['id']}"
    assert body["client_id"] == client["id"]
    # Inline ingestion mode (tests): processed before the response is returned.
    assert body["status"] == "ready"
    assert body["processed_at"]
    assert body["summary"]


def test_document_for_unknown_client_is_404(api):
    response = api.post(f"/clients/{uuid.uuid4()}/documents", json={"title": "t", "content": "c"})
    assert response.status_code == 404


def test_blank_document_is_422(api):
    client = create_client(api)
    response = api.post(f"/clients/{client['id']}/documents", json={"title": " ", "content": "c"})
    assert response.status_code == 422


def test_long_document_is_chunked_and_searchable_by_late_content(api):
    client = create_client(api)
    filler = "This paragraph discusses general market conditions and interest rates. " * 60
    create_document(
        api, client["id"], "Annual review", filler + "The client owns a vineyard in Bordeaux."
    )
    hits = api.get("/search", params={"q": "vineyard", "type": "document"}).json()
    assert len(hits) == 1
    assert "vineyard" in hits[0]["snippet"]


def test_get_document_shows_processing_status(api):
    client = create_client(api)
    uploaded = create_document(api, client["id"], "Payslip", "Monthly salary statement.")
    response = api.get(f"/documents/{uploaded['id']}")
    assert response.status_code == 200
    document = response.json()
    assert document["status"] == "ready"
    assert document["summary"]
    assert document["content"] == "Monthly salary statement."


@pytest.mark.parametrize("document_id", ["00000000-0000-0000-0000-000000000000", "not-a-uuid"])
def test_unknown_document_is_404(api, document_id):
    assert api.get(f"/documents/{document_id}").status_code == 404
