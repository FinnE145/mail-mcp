"""Auth Layer A: who may use the connector.

The public endpoint is private only because of this check. Each provider
validates the upstream identity as usual, then rejects anyone not on the
allowlist from config. Empty allowlists refuse to start (see config.py).
"""

from __future__ import annotations

import logging

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.github import GitHubProvider
from fastmcp.server.auth.providers.google import GoogleProvider

from mail_mcp import config

logger = logging.getLogger(__name__)


class AllowlistGoogleProvider(GoogleProvider):
    """Google sign-in, restricted to ALLOWED_EMAILS (verified email claim)."""

    async def load_access_token(self, token: str) -> AccessToken | None:
        validated = await super().load_access_token(token)
        if validated is None:
            return None
        claims = validated.claims or {}
        email = (claims.get("email") or "").lower()
        if not email:
            logger.warning("Auth rejected: token has no email claim")
            return None
        if claims.get("email_verified") is False:
            logger.warning("Auth rejected: email %s not verified", email)
            return None
        if email not in config.ALLOWED_EMAILS:
            logger.warning("Auth rejected: email %s not in allowlist", email)
            return None
        return validated


class AllowlistGitHubProvider(GitHubProvider):
    """GitHub sign-in, restricted to ALLOWED_GITHUB_LOGINS."""

    async def load_access_token(self, token: str) -> AccessToken | None:
        validated = await super().load_access_token(token)
        if validated is None:
            return None
        login = ((validated.claims or {}).get("login") or "").lower()
        if login not in config.ALLOWED_GITHUB_LOGINS:
            logger.warning("Auth rejected: GitHub login %r not in allowlist", login)
            return None
        return validated


def build_auth():
    """Return the configured auth provider, or None for local testing."""
    common = dict(
        client_id=config.OAUTH_CLIENT_ID,
        client_secret=config.OAUTH_CLIENT_SECRET,
        base_url=config.BASE_URL,
        jwt_signing_key=config.JWT_SIGNING_KEY,
    )
    if config.AUTH_PROVIDER == "google":
        return AllowlistGoogleProvider(required_scopes=["openid", "email"], **common)
    if config.AUTH_PROVIDER == "github":
        return AllowlistGitHubProvider(**common)
    logger.warning("AUTH_PROVIDER=none: running WITHOUT auth (localhost only)")
    return None
