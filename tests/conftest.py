"""Test bootstrap. The top of this file is load-bearing and order-dependent.

config.py reads the environment at import time, so dummy credentials and the
test mail server are set *before* any project import. The real iCloud host is
then refused outright, so no test can ever touch a real mailbox.
"""

import os
import socket

os.environ.update({
    "ICLOUD_USERNAME": "owner@example.com",
    "ICLOUD_APP_PASSWORD": "not-a-real-password",
    "IMAP_HOST": os.environ.get("MAIL_MCP_TEST_IMAP_HOST", "127.0.0.1"),
    "IMAP_PORT": os.environ.get("MAIL_MCP_TEST_IMAP_PORT", "3143"),
    "IMAP_SSL": "false",
    "MY_ADDRESSES": "owner.forwarded@mail.example.net",
    "MY_DOMAINS": "example.com,example.org",
    "AUTH_PROVIDER": "none",
    "BASE_URL": "http://localhost:45620",
    "READ_ONLY": "false",
})

import pytest  # noqa: E402

from mail_mcp import config  # noqa: E402

if "mail.me.com" in config.IMAP_HOST or config.IMAP_SSL:
    raise RuntimeError(f"Refusing to run tests against {config.IMAP_HOST}: tests use a local test server only.")


def _test_server_up() -> bool:
    try:
        with socket.create_connection((config.IMAP_HOST, config.IMAP_PORT), timeout=1):
            return True
    except OSError:
        return False


IMAP_UP = _test_server_up()

requires_imap = pytest.mark.skipif(
    not IMAP_UP,
    reason="No test IMAP server. Start one with: docker run -d --rm -p 3143:3143 "
           "-e GREENMAIL_OPTS='-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 "
           "-Dgreenmail.auth.disabled' greenmail/standalone:2.1.2",
)
