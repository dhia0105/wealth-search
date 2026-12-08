"""Load sample clients and documents through the public API.

Usage (inside the api container):  python -m scripts.seed [--no-wait]
The data belongs to the demo advisor demo@example.com: the script creates it (or gives it a
new API key) and prints the key. Set API_KEY to load the data as another advisor instead.
By default it waits until the worker has processed every document; the API has no endpoint
for document status, so the wait reads it from the database (DATABASE_URL).
Set API_URL to target another instance (default http://localhost:8000).
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

API_URL = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")
DEMO_ADVISOR_EMAIL = "demo@example.com"

SAMPLE_DATA: list[dict[str, Any]] = [
    {
        "client": {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john.doe@WealthManagement.com",
            "description": "Retired surgeon focused on capital preservation and estate planning.",
            "social_links": ["https://www.linkedin.com/in/johndoe"],
        },
        "documents": [
            {
                "title": "Utility bill - March 2026",
                "content": (
                    "City Power & Light electricity bill for the billing period 1-31 March 2026. "
                    "Account holder: John Doe, 42 Elm Street, Springfield, IL 62704. "
                    "Electricity usage: 412 kWh. Amount due: $128.40, payable by 15 April 2026. "
                    "Thank you for being a valued customer."
                ),
            },
            {
                "title": "Investment Policy Statement",
                "content": (
                    "This Investment Policy Statement sets out the objectives for John Doe's "
                    "portfolio. The client has a moderately conservative risk tolerance and a "
                    "10-year horizon. Target allocation is 60% fixed income and 40% global "
                    "equities, rebalanced annually or when an asset class drifts more than 5%. "
                    "Liquidity needs are low. Leveraged products and cryptocurrencies are excluded."
                ),
            },
        ],
    },
    {
        "client": {
            "first_name": "Maria",
            "last_name": "Garcia",
            "email": "maria.garcia@globalinvest.io",
            "description": (
                "Tech founder with a concentrated stock position, interested in "
                "diversification and philanthropy."
            ),
            "social_links": ["https://twitter.com/mariagarcia"],
        },
        "documents": [
            {
                "title": "Passport copy",
                "content": (
                    "Scanned copy of the passport of Maria Garcia. Nationality: Spanish. "
                    "Passport number X1234567, issued 2021-06-10, expires 2031-06-09. "
                    "Place of birth: Valencia."
                ),
            },
            {
                "title": "Brokerage statement Q3 2026",
                "content": (
                    "Quarterly brokerage statement for July to September 2026. Total portfolio "
                    "value: $4.2M. 71% of holdings are in a single technology stock. Realised "
                    "gains this quarter: $310,000. Dividends received: $12,450."
                ),
            },
        ],
    },
    {
        "client": {
            "first_name": "Zoë",
            "last_name": "Müller",
            "email": "zoe.mueller@alpine-family-office.ch",
            "description": "Second-generation heir managing a single-family office in Zurich.",
        },
        "documents": [
            {
                "title": "Bank statement - September 2026",
                "content": (
                    "UBS current account statement for September 2026, account holder Zoë "
                    "Müller, Bahnhofstrasse 10, 8001 Zürich. Opening balance CHF 85,200. "
                    "Closing balance CHF 91,730. Incoming transfer from family trust CHF 20,000."
                ),
            },
        ],
    },
    {
        "client": {
            "first_name": "Ahmed",
            "last_name": "Khan",
            "email": "a.khan@khanholdings.co.uk",
            "description": "Real estate investor seeking tax-efficient retirement income.",
        },
        "documents": [
            {
                "title": "Residential lease agreement",
                "content": (
                    "Tenancy agreement between Ahmed Khan (landlord) and Sarah Lee (tenant) for "
                    "the flat at 7 Baker Street, London NW1. Monthly rent GBP 2,400, term of 12 "
                    "months starting 1 October 2026, deposit GBP 2,770."
                ),
            },
            {
                "title": "2025 tax return summary",
                "content": (
                    "Self assessment tax return for the 2025 tax year. Rental income GBP "
                    "86,000, allowable expenses GBP 21,500, pension contributions GBP 40,000. "
                    "Total tax due GBP 14,320, to be paid by 31 January 2027."
                ),
            },
            {
                "title": "Meeting notes - retirement planning",
                "content": (
                    "Discussed plans to stop working at 60. Ahmed wants a predictable monthly "
                    "income of around GBP 8,000 after tax. Options reviewed: annuity purchase, "
                    "drawdown from the SIPP, and keeping two rental properties. Follow-up: "
                    "model cash flows under three scenarios."
                ),
            },
        ],
    },
]


def _demo_api_key() -> str:
    from app.admin import AdminError, create_advisor, rotate_key
    from app.config import get_settings
    from app.db import create_db_engine, create_session_factory

    engine = create_db_engine(get_settings())
    with create_session_factory(engine)() as session:
        try:
            _, api_key = create_advisor(session, DEMO_ADVISOR_EMAIL, "Demo Advisor")
        except AdminError:  # already exists: issue a new key
            api_key = rotate_key(session, DEMO_ADVISOR_EMAIL)
    engine.dispose()
    return api_key


def _post(path: str, payload: dict, api_key: str) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{API_URL}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def _wait_until_processed(document_ids: list[str], timeout_seconds: int) -> bool:
    """Poll the database until no document is pending/processing. False on failure/timeout."""
    from sqlalchemy import select

    from app.config import get_settings
    from app.db import create_db_engine
    from app.models import Document

    engine = create_db_engine(get_settings())
    query = select(Document.title, Document.status).where(Document.id.in_(document_ids))
    deadline = time.monotonic() + timeout_seconds
    try:
        while time.monotonic() < deadline:
            with engine.connect() as conn:
                documents = conn.execute(query).all()
            statuses = [status for _, status in documents]
            if not any(s in ("pending", "processing") for s in statuses):
                failed = [title for title, status in documents if status == "failed"]
                if failed:
                    print(f"error  processing failed for: {', '.join(failed)}", file=sys.stderr)
                    return False
                print(f"ready  all {len(documents)} documents processed")
                return True
            print(f"wait   {statuses.count('ready')}/{len(statuses)} documents processed")
            time.sleep(2)
    finally:
        engine.dispose()
    print("error  timed out waiting for documents to be processed", file=sys.stderr)
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-wait", action="store_true", help="don't wait for processing")
    parser.add_argument("--timeout", type=int, default=300, help="seconds to wait")
    args = parser.parse_args()

    api_key = os.environ.get("API_KEY")
    if not api_key:
        from app.admin import AdminError

        try:
            api_key = _demo_api_key()
        except AdminError as error:  # e.g. the demo advisor was disabled on purpose
            print(f"error  {error}", file=sys.stderr)
            return 1
        print(f"key    API key for {DEMO_ADVISOR_EMAIL} (keep it, shown once): {api_key}")

    document_ids = []
    for entry in SAMPLE_DATA:
        status, client = _post("/clients", entry["client"], api_key)
        if status == 409:
            print(f"skip   {entry['client']['email']} (already exists)")
            continue
        if status != 201:
            print(f"error  creating client: {status} {client}", file=sys.stderr)
            return 1
        print(f"client {client['first_name']} {client['last_name']} -> {client['id']}")
        for document in entry["documents"]:
            status, created = _post(f"/clients/{client['id']}/documents", document, api_key)
            if status != 201:
                print(f"error  creating document: {status} {created}", file=sys.stderr)
                return 1
            document_ids.append(created["id"])
            print(f"  doc  {created['title']} ({created['status']})")

    if args.no_wait or not document_ids:
        return 0
    return 0 if _wait_until_processed(document_ids, args.timeout) else 1


if __name__ == "__main__":
    sys.exit(main())
