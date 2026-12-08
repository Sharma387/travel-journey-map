"""Auth primitives: password hashing (stdlib PBKDF2) + JWT (PyJWT)."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from db import get_db
from models import User

# JWT signing secret — local-first with no predictable fallback:
#   1. JWT_SECRET env var (explicit config always wins)
#   2. a random secret persisted in backend/.jwt_secret (gitignored, 0600)
#   3. freshly generated + persisted when the file doesn't exist yet
# Persisting the generated secret keeps tokens valid across restarts.
_SECRET_FILE = Path(__file__).resolve().parent / ".jwt_secret"


def _load_secret() -> str:
    """Return the signing secret (env var → persisted file → generate)."""
    explicit = os.environ.get("JWT_SECRET")
    if explicit:
        return explicit
    if _SECRET_FILE.is_file():
        stored = _SECRET_FILE.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    generated = secrets.token_urlsafe(48)
    # os.open with mode 0600 restricts permissions at creation time on
    # POSIX; on Windows the mode is mostly ignored, which is fine.
    fd = os.open(_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(generated)
    return generated


SECRET_KEY = _load_secret()
ALGORITHM = "HS256"
TOKEN_TTL = timedelta(days=7)
PBKDF2_ITERATIONS = 200_000


# ---------------------------------------------------------------------------
# Passwords — PBKDF2-HMAC-SHA256 with a random salt (stdlib, no extra deps)
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"pbkdf2${dk.hex()}${salt.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, dk_hex, salt_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), PBKDF2_ITERATIONS
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# JWT
# ---------------------------------------------------------------------------
def create_token(user: User) -> str:
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "role": user.role,
        "exp": datetime.now(timezone.utc) + TOKEN_TTL,
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


_bearer = HTTPBearer(auto_error=False)


def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    if creds is None:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    try:
        payload = jwt.decode(creds.credentials, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token.")
    user = db.get(User, int(payload["sub"]))
    if user is None:
        raise HTTPException(status_code=401, detail="User not found.")
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user
