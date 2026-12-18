"""Turn an account's second login step off from the server, for someone who lost their phone and recovery codes.

    cd ~/freshjobs/backend && PYTHONPATH=. .venv/bin/python scripts/disable_2fa.py someone@example.com
"""
import sys

from sqlalchemy import select

from app.activity import record
from app.db import SessionLocal
from app.models import User


def main(email: str) -> int:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email.strip().lower()))
        if user is None:
            print("no such account")
            return 1
        user.totp_enabled, user.totp_secret, user.totp_last_step, user.totp_recovery = False, None, None, ""
        db.commit()
        record("two_factor_off", user.id, "turned off from the server")
        print("second step turned off for", user.email)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
