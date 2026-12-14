"""FastMCP server: HTTP transport, auth, tool registration and /health.

Run with `python -m mail_mcp.server`.
"""

from __future__ import annotations

import logging

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from mail_mcp import config
from mail_mcp.auth import build_auth
from mail_mcp.mail.tools import register_tools as register_mail_tools

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)
# At INFO httpx logs every request URL, and some upstream token checks carry the
# access token in the URL. imapclient logs protocol lines only at DEBUG.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("imapclient").setLevel(logging.INFO)

INSTRUCTIONS = """\
Access to the owner's mailbox. Many of the owner's addresses and domains
deliver into one mailbox, so every message reports received_by: which of the
owner's addresses it was sent to. Keep it in mind when summarising or replying.

Mail may be filtered into other folders (newsletters, for example), so for
triage start with list_folders, which shows unread counts per folder, then
unread_overview and list_messages (compact, paged) on each folder that has
unread mail, and read_messages for the ones worth reading. Reading never marks mail read.
Before marking many messages read with mark_read_matching, run it as a dry
run and show the owner what would change. Drafts are saved, never sent.
"""


PRIVACY = """\
Privacy

This is a personal server that gives its owner's own Claude connector access to
the owner's own mailbox. Signing in only checks that you are the owner; anyone
else is refused. Mail is read from the mail server when a tool asks for it and
is not stored, except for message headers and short previews held in memory
to make listings faster, lost on restart. Nothing is shared with anyone.
"""


def build_app(with_auth: bool = True) -> FastMCP:
    auth = build_auth() if with_auth else None
    # mask_error_details: unexpected exceptions reach the client as a generic
    # error rather than a traceback that could carry mailbox details.
    mcp = FastMCP("Mail", instructions=INSTRUCTIONS, auth=auth, mask_error_details=True)
    register_mail_tools(mcp)
    # Calendar (CalDAV) tools will register here, reusing the same account config.
    return mcp


def build_starlette_app(with_auth: bool = True):
    mcp = build_app(with_auth=with_auth)

    async def health(_request: Request) -> JSONResponse:
        # Does no work and makes no outbound connection, so deploy checks and
        # monitors can hit it freely.
        return JSONResponse({"status": "ok"})

    async def privacy(_request: Request) -> PlainTextResponse:
        # OAuth consent screens ask for a privacy policy URL.
        return PlainTextResponse(PRIVACY)

    app = mcp.http_app(transport="streamable-http")
    app.router.routes.insert(0, Route("/health", health, methods=["GET"]))
    app.router.routes.insert(1, Route("/privacy", privacy, methods=["GET"]))
    return app


def main() -> None:
    import uvicorn

    logger.info("Starting mail MCP server on %s:%d", config.BIND_HOST, config.PORT)
    # No access log: OAuth callbacks carry one-time codes in the query string.
    # Forwarded headers are trusted only from the one proxy named in config.
    proxy = {"proxy_headers": True, "forwarded_allow_ips": config.FORWARDED_ALLOW_IPS} \
        if config.FORWARDED_ALLOW_IPS else {"proxy_headers": False}
    uvicorn.run(build_starlette_app(), host=config.BIND_HOST, port=config.PORT,
                log_level="info", access_log=False, **proxy)


if __name__ == "__main__":
    main()
