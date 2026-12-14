"""Load and validate configuration from the environment / a .env file.

Fails loud at import time on anything that would leave the server open or
unable to reach iCloud.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

_project_root = Path(__file__).parent.parent
load_dotenv(_project_root / ".env")


def _require(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Required env var {name!r} is not set. See .env.example.")
    return val


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool(name: str, default: bool = False) -> bool:
    raw = _get(name, "true" if default else "false").lower()
    return raw in {"1", "true", "yes", "on"}


def _csv(name: str) -> list[str]:
    return [p.strip() for p in _get(name).split(",") if p.strip()]


# ---------------------------------------------------------------------------
# iCloud account (shared by Mail now and CalDAV later)
# ---------------------------------------------------------------------------
ICLOUD_USERNAME: str = _require("ICLOUD_USERNAME")
ICLOUD_APP_PASSWORD: str = _require("ICLOUD_APP_PASSWORD")

IMAP_HOST: str = _get("IMAP_HOST", "imap.mail.me.com")
IMAP_PORT: int = int(_get("IMAP_PORT", "993"))
IMAP_SSL: bool = _bool("IMAP_SSL", True)

# ---------------------------------------------------------------------------
# Which addresses are "mine". Used to work out which of your addresses an
# email was received on. Explicit addresses (incl. forwarded Gmail accounts)
# plus whole domains (any address at the domain counts).
# ---------------------------------------------------------------------------
MY_ADDRESSES: frozenset[str] = frozenset(a.lower() for a in _csv("MY_ADDRESSES"))
MY_DOMAINS: frozenset[str] = frozenset(d.lower().lstrip("@") for d in _csv("MY_DOMAINS"))
if not MY_ADDRESSES and not MY_DOMAINS:
    raise RuntimeError(
        "Set MY_ADDRESSES and/or MY_DOMAINS so the server can tell which of your "
        "addresses each email was received on."
    )

# Write tools (mark read/unread, flag, move, drafts) are off when true.
READ_ONLY: bool = _bool("READ_ONLY", False)

# ---------------------------------------------------------------------------
# Connector auth (Layer A). AUTH_PROVIDER=google | github | none
# "none" is only for local testing and refuses to start on a public BASE_URL.
# ---------------------------------------------------------------------------
AUTH_PROVIDER: str = _get("AUTH_PROVIDER", "google").lower()
BASE_URL: str = _require("BASE_URL")
PORT: int = int(_get("PORT", "45620"))
BIND_HOST: str = _get("BIND_HOST", "127.0.0.1")
# The reverse proxy / tunnel's address, if any; X-Forwarded-* is trusted from it only.
FORWARDED_ALLOW_IPS: str = _get("FORWARDED_ALLOW_IPS")

OAUTH_CLIENT_ID: str = _get("OAUTH_CLIENT_ID")
OAUTH_CLIENT_SECRET: str = _get("OAUTH_CLIENT_SECRET")
# Stable key so connector sessions survive restarts. Generate with:
#   python -c "import secrets; print(secrets.token_urlsafe(48))"
JWT_SIGNING_KEY: str = _get("JWT_SIGNING_KEY")

ALLOWED_EMAILS: frozenset[str] = frozenset(e.lower() for e in _csv("ALLOWED_EMAILS"))
ALLOWED_GITHUB_LOGINS: frozenset[str] = frozenset(
    u.lower() for u in _csv("ALLOWED_GITHUB_LOGINS")
)

if AUTH_PROVIDER not in {"google", "github", "none"}:
    raise RuntimeError("AUTH_PROVIDER must be google, github or none.")
if AUTH_PROVIDER != "none":
    if not (OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET):
        raise RuntimeError("OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET are required.")
    if not JWT_SIGNING_KEY or len(JWT_SIGNING_KEY) < 32:
        raise RuntimeError("JWT_SIGNING_KEY must be set (32+ random characters).")
if AUTH_PROVIDER == "google" and not ALLOWED_EMAILS:
    raise RuntimeError("ALLOWED_EMAILS must list at least one Google account email.")
if AUTH_PROVIDER == "github" and not ALLOWED_GITHUB_LOGINS:
    raise RuntimeError("ALLOWED_GITHUB_LOGINS must list at least one GitHub login.")
if AUTH_PROVIDER == "none" and not BASE_URL.startswith(("http://localhost", "http://127.0.0.1")):
    raise RuntimeError("AUTH_PROVIDER=none is only allowed with a localhost BASE_URL.")
