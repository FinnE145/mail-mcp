"""The MCP surface and the auth gate."""

import asyncio

import pytest
from conftest import requires_imap
from fastmcp import Client
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.google import GoogleProvider
from starlette.testclient import TestClient

from mail_mcp import auth, config
from mail_mcp.server import build_app

READ_TOOLS = {"list_folders", "list_my_addresses", "unread_overview", "list_messages", "read_messages", "get_thread"}
WRITE_TOOLS = {"mark_read", "mark_unread", "mark_read_matching", "set_flagged", "move_messages", "create_draft"}


def _run(coro):
    return asyncio.run(coro)


def test_tools_registered_with_read_only_hints():
    # source: design -- reads are marked read-only so clients can skip confirmation; writes are not
    async def go():
        async with Client(build_app(with_auth=False)) as c:
            return {t.name: t for t in await c.list_tools()}
    tools = _run(go())
    assert set(tools) == READ_TOOLS | WRITE_TOOLS
    assert all(tools[n].annotations.read_only_hint for n in READ_TOOLS)
    assert not any(tools[n].annotations.read_only_hint for n in WRITE_TOOLS)
    assert not any(tools[n].annotations.destructive_hint for n in WRITE_TOOLS)


@requires_imap
def test_tool_errors_reach_the_model_as_messages():
    # source: design -- a MailError becomes a readable tool error, not a masked internal error
    async def go():
        async with Client(build_app(with_auth=False)) as c:
            return await c.call_tool("list_messages", {"folder": "No Such Folder"}, raise_on_error=False)
    res = _run(go())
    assert res.is_error
    assert "No folder named 'No Such Folder'" in res.content[0].text


def test_health_and_privacy_are_open_and_mcp_needs_a_login(monkeypatch):
    # source: design -- /health and /privacy are public; /mcp without a token is refused
    from mail_mcp import server as srv
    monkeypatch.setattr(srv, "build_auth", lambda: auth.AllowlistGoogleProvider(
        client_id="dummy-id", client_secret="dummy-secret", base_url="https://mail.example.com",
        jwt_signing_key="x" * 48, required_scopes=["openid", "email"]))
    with TestClient(srv.build_starlette_app()) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert "Privacy" in client.get("/privacy").text
        r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"Accept": "application/json, text/event-stream"})
        assert r.status_code == 401


def _token(claims):
    return AccessToken(token="t", client_id="c", scopes=["openid", "email"], claims=claims)


@pytest.mark.parametrize("claims,allowed", [
    ({"email": "owner@example.com"}, True),
    ({"email": "OWNER@example.com"}, True),
    ({"email": "someone@example.com"}, False),
    ({"email": "owner@example.com", "email_verified": False}, False),
    ({}, False),
])
def test_google_allowlist(monkeypatch, claims, allowed):
    # source: design -- the allowlist is the only gate on a public endpoint
    async def upstream(self, token):
        return _token(claims)
    monkeypatch.setattr(GoogleProvider, "load_access_token", upstream)
    monkeypatch.setattr(config, "ALLOWED_EMAILS", frozenset({"owner@example.com"}))
    provider = auth.AllowlistGoogleProvider(
        client_id="dummy-id", client_secret="dummy-secret", base_url="https://mail.example.com",
        jwt_signing_key="x" * 48)
    assert (_run(provider.load_access_token("t")) is not None) is allowed


def test_github_allowlist(monkeypatch):
    # source: design -- GitHub sign-in is gated on the login, case-insensitively
    from fastmcp.server.auth.providers.github import GitHubProvider

    async def upstream(self, token):
        return _token({"login": token})
    monkeypatch.setattr(GitHubProvider, "load_access_token", upstream)
    monkeypatch.setattr(config, "ALLOWED_GITHUB_LOGINS", frozenset({"owner-login"}))
    provider = auth.AllowlistGitHubProvider(
        client_id="dummy-id", client_secret="dummy-secret", base_url="https://mail.example.com",
        jwt_signing_key="x" * 48)
    assert _run(provider.load_access_token("Owner-Login")) is not None
    assert _run(provider.load_access_token("someone-else")) is None
