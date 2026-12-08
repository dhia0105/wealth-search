import pytest

from tests.integration.helpers import create_client, create_document


@pytest.fixture
def seeded(api):
    john = create_client(
        api,
        first_name="John",
        last_name="Doe",
        email="john.doe@WealthManagement.com",
        description="Retired surgeon focused on estate planning.",
    )
    zoe = create_client(
        api,
        first_name="Zoë",
        last_name="Müller",
        email="zoe@alpine-office.ch",
        description="Heir managing a family office.",
    )
    bill = create_document(
        api,
        john["id"],
        "Utility bill - March 2026",
        "City Power & Light electricity bill for March 2026. Account holder: John Doe, "
        "42 Elm Street, Springfield. Amount due: $128.40.",
    )
    passport = create_document(
        api,
        zoe["id"],
        "Passport copy",
        "Scanned passport of Zoë Müller. Nationality: Swiss. Expires 2031.",
    )
    policy = create_document(
        api,
        john["id"],
        "Investment Policy Statement",
        "Target allocation is 60% bonds and 40% equities, rebalanced annually.",
    )
    return {"john": john, "zoe": zoe, "bill": bill, "passport": passport, "policy": policy}


def _ids(hits, kind):
    return [h[kind]["id"] for h in hits if h["type"] == kind]


def test_email_domain_finds_client(api, seeded):
    hits = api.get("/search", params={"q": "WealthManagement"}).json()
    assert hits[0]["type"] == "client"
    assert hits[0]["client"]["id"] == seeded["john"]["id"]
    assert "email" in hits[0]["matched_fields"]


@pytest.mark.parametrize("query", ["john doe", "MÜLLER", "estate planning", "Jhon Doe"])
def test_client_name_description_and_typos(api, seeded, query):
    hits = api.get("/search", params={"q": query, "type": "client"}).json()
    assert hits, f"no client found for {query!r}"
    expected = seeded["zoe"] if "ller" in query.lower() else seeded["john"]
    assert hits[0]["client"]["id"] == expected["id"]


def test_address_proof_finds_utility_bill_through_concept(api, seeded):
    hits = api.get("/search", params={"q": "address proof", "type": "document"}).json()
    document_ids = _ids(hits, "document")
    assert seeded["bill"]["id"] in document_ids
    assert seeded["policy"]["id"] not in document_ids
    bill_hit = next(h for h in hits if h["document"]["id"] == seeded["bill"]["id"])
    assert "concept" in bill_hit["matched_by"]
    assert bill_hit["concepts"] == ["Proof of address"]


def test_document_that_only_mentions_a_type_is_not_a_concept_match(api, seeded):
    notes = create_document(
        api,
        seeded["john"]["id"],
        "Meeting notes - onboarding call",
        "The client will send his latest bank statement and a utility bill next week.",
    )
    hits = api.get("/search", params={"q": "address proof", "type": "document"}).json()
    notes_hit = next((h for h in hits if h["document"]["id"] == notes["id"]), None)
    if notes_hit is not None:  # may still match by meaning, but never as a concept
        assert "concept" not in notes_hit["matched_by"]
        assert notes_hit["concepts"] == []
    bill_hit = next(h for h in hits if h["document"]["id"] == seeded["bill"]["id"])
    assert "concept" in bill_hit["matched_by"]


def test_client_ranks_above_documents_that_mention_them(api, seeded):
    hits = api.get("/search", params={"q": "John Doe"}).json()
    assert hits[0]["type"] == "client"
    assert hits[0]["client"]["id"] == seeded["john"]["id"]
    assert seeded["bill"]["id"] in _ids(hits, "document")  # still found, just ranked lower


def test_scores_are_between_zero_and_one(api, seeded):
    hits = api.get("/search", params={"q": "John Doe"}).json()
    assert all(0 < h["score"] <= 1 for h in hits)


def test_pagination_returns_disjoint_pages_with_next_link(api, seeded):
    first = api.get("/search", params={"q": "John Doe", "limit": 1})
    second = api.get("/search", params={"q": "John Doe", "limit": 1, "offset": 1})
    assert first.status_code == second.status_code == 200
    assert len(first.json()) == len(second.json()) == 1
    assert first.json()[0] != second.json()[0]
    assert 'rel="next"' in first.headers["link"]
    assert "offset=1" in first.headers["link"]


def test_last_page_has_no_next_link(api, seeded):
    response = api.get("/search", params={"q": "xqzvkw", "limit": 5})
    assert response.json() == []
    assert "link" not in response.headers


def test_semantic_search_identity_document_finds_passport(api, seeded):
    hits = api.get("/search", params={"q": "identity document", "type": "document"}).json()
    assert hits, "no semantic match for 'identity document'"
    assert _ids(hits, "document")[0] == seeded["passport"]["id"]


def test_keyword_match_is_reported(api, seeded):
    hits = api.get("/search", params={"q": "rebalanced", "type": "document"}).json()
    policy_hit = next(h for h in hits if h["document"]["id"] == seeded["policy"]["id"])
    assert "keyword" in policy_hit["matched_by"]
    assert "content" not in policy_hit["document"]


def test_fuzzy_name_match_reports_name_field(api):
    client = create_client(api, first_name="Jonathan", last_name="Smith", email="js@example.com")
    hits = api.get("/search", params={"q": "Jonathon Smith", "type": "client"}).json()
    assert hits[0]["client"]["id"] == client["id"]
    assert "name" in hits[0]["matched_fields"]


def test_mixed_results_are_sorted_by_score(api, seeded):
    hits = api.get("/search", params={"q": "John Doe"}).json()
    scores = [h["score"] for h in hits]
    assert scores == sorted(scores, reverse=True)
    assert {h["type"] for h in hits} <= {"client", "document"}


def test_type_filter_and_limit(api, seeded):
    hits = api.get("/search", params={"q": "bill", "type": "document", "limit": 1}).json()
    assert len(hits) == 1
    assert hits[0]["type"] == "document"


def test_unrelated_query_returns_nothing(api, seeded):
    hits = api.get("/search", params={"q": "xqzvkw"}).json()
    assert hits == []


@pytest.mark.parametrize("query", ["%", "_", "\\", "' OR 1=1 --", '"; DROP TABLE clients; --'])
def test_special_characters_are_safe_and_literal(api, seeded, query):
    response = api.get("/search", params={"q": query, "type": "client"})
    assert response.status_code == 200
    assert response.json() == []
    # The tables are intact: a normal search still finds the client.
    assert api.get("/search", params={"q": "John Doe", "type": "client"}).json()


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"q": ""},
        {"q": "   "},
        {"q": "x" * 501},
        {"q": "a", "limit": 0},
        {"q": "a", "type": "x"},
        {"q": "nul\x00byte"},
        {"q": "a", "offset": 5000},
    ],
)
def test_invalid_search_params_are_422(api, params):
    assert api.get("/search", params=params).status_code == 422


def test_search_on_empty_database(api):
    assert api.get("/search", params={"q": "anything"}).json() == []


def test_exact_document_match_ranks_above_fuzzy_client_match(api):
    jonathan = create_client(
        api, first_name="Jonathan", last_name="Smith", email="jonathan.smith@example.com"
    )
    anna = create_client(api, first_name="Anna", last_name="Keller", email="anna@example.com")
    letter = create_document(
        api,
        anna["id"],
        "Share transfer letter",
        "Jonas confirms the transfer of 2,000 shares to the family trust.",
    )
    hits = api.get("/search", params={"q": "Jonas"}).json()
    assert hits[0]["type"] == "document"
    assert hits[0]["document"]["id"] == letter["id"]
    client_hit = next(h for h in hits if h["type"] == "client")
    assert client_hit["client"]["id"] == jonathan["id"]  # still found, ranked lower
    assert client_hit["score"] < hits[0]["score"]


def test_query_inside_a_longer_word_is_not_a_perfect_client_match(api, seeded):
    billy = create_client(
        api, first_name="Billy", last_name="Turner", email="billy.turner@example.com"
    )
    hits = api.get("/search", params={"q": "bill"}).json()
    assert hits[0]["type"] == "document"
    assert hits[0]["document"]["id"] == seeded["bill"]["id"]
    client_hit = next(h for h in hits if h["type"] == "client")
    assert client_hit["client"]["id"] == billy["id"]  # still found, ranked lower
    assert client_hit["score"] < hits[0]["score"]


@pytest.mark.parametrize("query", ["John Doe", "doe", "WealthManagement", "Müller", "zoe@alpine"])
def test_whole_word_client_match_keeps_full_score(api, seeded, query):
    hits = api.get("/search", params={"q": query, "type": "client"}).json()
    assert hits[0]["score"] == 1.0
