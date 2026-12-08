"""Manage advisors from the command line (deliberately not exposed over HTTP).

  python -m app.admin create-advisor --email jane@firm.com [--name "Jane Smith"]
  python -m app.admin rotate-key --email jane@firm.com
  python -m app.admin disable --email jane@firm.com
  python -m app.admin enable --email jane@firm.com

create-advisor and rotate-key print the new API key on stdout, once. Only its hash is
stored, so a lost key cannot be recovered, only replaced with rotate-key. A disabled advisor
must be enabled explicitly before getting a new key.
"""

import argparse
import sys

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth import generate_api_key, hash_api_key
from app.config import get_settings
from app.db import create_db_engine, create_session_factory
from app.models import Advisor


class AdminError(Exception):
    pass


def _normalise(email: str) -> str:
    try:
        return validate_email(email.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return email.strip().lower()


def _find(session: Session, email: str) -> Advisor | None:
    return session.scalar(select(Advisor).where(func.lower(Advisor.email) == _normalise(email)))


def _get(session: Session, email: str) -> Advisor:
    advisor = _find(session, email)
    if advisor is None:
        raise AdminError(f"No advisor with email {email}")
    return advisor


def create_advisor(session: Session, email: str, name: str | None = None) -> tuple[Advisor, str]:
    try:
        email = validate_email(email.strip(), check_deliverability=False).normalized
    except EmailNotValidError as error:
        raise AdminError(f"Invalid email: {error}") from None
    if _find(session, email):
        raise AdminError(f"Advisor {email} already exists (use rotate-key for a new key)")
    api_key = generate_api_key()
    advisor = Advisor(email=email, name=name, api_key_hash=hash_api_key(api_key))
    session.add(advisor)
    try:
        session.flush()
    except IntegrityError:  # created concurrently by someone else
        session.rollback()
        raise AdminError(f"Advisor {email} already exists") from None
    record_audit(session, "advisor.created", "advisor", advisor.id, advisor_id=advisor.id)
    session.commit()
    return advisor, api_key


def rotate_key(session: Session, email: str) -> str:
    advisor = _get(session, email)
    if advisor.disabled_at is not None:
        raise AdminError(f"Advisor {advisor.email} is disabled (run enable first)")
    api_key = generate_api_key()
    advisor.api_key_hash = hash_api_key(api_key)
    record_audit(session, "advisor.key_rotated", "advisor", advisor.id, advisor_id=advisor.id)
    session.commit()
    return api_key


def disable_advisor(session: Session, email: str) -> None:
    advisor = _get(session, email)
    advisor.disabled_at = func.now()
    record_audit(session, "advisor.disabled", "advisor", advisor.id, advisor_id=advisor.id)
    session.commit()


def enable_advisor(session: Session, email: str) -> None:
    advisor = _get(session, email)
    advisor.disabled_at = None
    record_audit(session, "advisor.enabled", "advisor", advisor.id, advisor_id=advisor.id)
    session.commit()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-advisor", help="create an advisor and print its API key")
    create.add_argument("--email", required=True)
    create.add_argument("--name")
    for command in ("rotate-key", "disable", "enable"):
        commands.add_parser(command).add_argument("--email", required=True)
    args = parser.parse_args()

    session_factory = create_session_factory(create_db_engine(get_settings()))
    with session_factory() as session:
        try:
            if args.command == "create-advisor":
                advisor, api_key = create_advisor(session, args.email, args.name)
                print(f"Created advisor {advisor.email}. API key (shown once):", file=sys.stderr)
                print(api_key)
            elif args.command == "rotate-key":
                print(rotate_key(session, args.email))
            elif args.command == "disable":
                disable_advisor(session, args.email)
                print(f"Disabled {args.email}", file=sys.stderr)
            else:
                enable_advisor(session, args.email)
                print(f"Enabled {args.email}", file=sys.stderr)
        except AdminError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
