import pytest
from pydantic import ValidationError

from app.schemas import ClientCreate, DocumentCreate

VALID_CLIENT = {"first_name": "John", "last_name": "Doe", "email": "john@example.com"}


def test_valid_client_strips_whitespace():
    client = ClientCreate(**{**VALID_CLIENT, "first_name": "  John  "})
    assert client.first_name == "John"
    assert client.social_links == []


@pytest.mark.parametrize(
    "override",
    [
        {"email": "not-an-email"},
        {"first_name": "   "},
        {"last_name": "x" * 101},
        {"social_links": ["javascript:alert(1)"]},
        {"social_links": ["not a url"]},
        {"first_name": "Jo\x00hn"},
        {"description": "nul\x00byte"},
        {"unexpected": "field"},
    ],
)
def test_invalid_client(override):
    with pytest.raises(ValidationError):
        ClientCreate(**{**VALID_CLIENT, **override})


@pytest.mark.parametrize(
    "override",
    [{"title": " "}, {"content": ""}, {"title": "x" * 301}, {"content": "a\x00b"}],
)
def test_invalid_document(override):
    with pytest.raises(ValidationError):
        DocumentCreate(**{"title": "t", "content": "c", **override})
