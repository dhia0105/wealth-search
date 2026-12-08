from fastapi.testclient import TestClient


def create_client(api: TestClient, **overrides) -> dict:
    payload = {"first_name": "John", "last_name": "Doe", "email": "john.doe@example.com"}
    payload.update(overrides)
    response = api.post("/clients", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def create_document(api: TestClient, client_id: str, title: str, content: str) -> dict:
    payload = {"title": title, "content": content}
    response = api.post(f"/clients/{client_id}/documents", json=payload)
    assert response.status_code == 201, response.text
    return response.json()
