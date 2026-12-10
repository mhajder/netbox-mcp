#!/usr/bin/env python3
"""
NetBox MCP Server

Provides a Model Context Protocol (MCP) server exposing tools that interact with the NetBox API.
"""

import logging
import os
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp import settings
from fastmcp.server.middleware.rate_limiting import SlidingWindowRateLimitingMiddleware
from fastmcp.server.middleware.response_limiting import ResponseLimitingMiddleware
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.server.transforms.search import RegexSearchTransform
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from netbox_mcp.auth import build_auth_provider
from netbox_mcp.auth import rate_limit_client_id
from netbox_mcp.netbox_client import get_netbox_config_from_env
from netbox_mcp.netbox_client import get_transport_config_from_env
from netbox_mcp.sentry_init import init_sentry
from netbox_mcp.tools import register_tools
from netbox_mcp.tools.common import READ_ONLY_TAG
from netbox_mcp.utils import HEALTH_PATH
from netbox_mcp.utils import HTTP_TRANSPORTS
from netbox_mcp.utils import TRANSPORT_ALIASES
from netbox_mcp.utils import VALID_TRANSPORTS

# Load environment variables
load_dotenv()

# Configure FastMCP defaults
settings.show_server_banner = False
settings.check_for_updates = "off"

# Configure logging. An unknown or lowercase LOG_LEVEL must not take the server
# down, so resolve it leniently and fall back to INFO.
_requested_log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
_resolved_log_level = logging.getLevelNamesMapping().get(_requested_log_level)
logging.basicConfig(
    level=_resolved_log_level if _resolved_log_level is not None else logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize optional Sentry monitoring. This runs after logging is configured
# so that its "enabled" message is not dropped.
init_sentry()

if _resolved_log_level is None:
    logger.warning(
        "Unknown LOG_LEVEL %r - falling back to INFO. Valid values: %s",
        _requested_log_level,
        ", ".join(logging.getLevelNamesMapping()),
    )

# Get package version
try:
    __version__ = version("netbox-mcp")
except PackageNotFoundError:
    __version__ = "0.0.1"

try:
    NETBOX_CONFIG = get_netbox_config_from_env()
    TRANSPORT_CONFIG = get_transport_config_from_env()
    auth_provider = build_auth_provider(NETBOX_CONFIG, TRANSPORT_CONFIG)
except Exception as e:
    logger.error(f"Invalid configuration: {e}")
    raise


# The instructions deliberately name no tool that READ_ONLY_MODE or
# DISABLED_TAGS can withhold. The client already sends the model the tools it
# can call; a second, static list here contradicts that one whenever tools are
# hidden, and a model trusts a list of tool names over a caveat in front of it:
# it ends up offering a change the server never registered a tool for.

_READ_ONLY_NOTICE = """\
## This server is running in READ-ONLY mode
It cannot change anything in NetBox, whatever the user confirms: no write tool
is registered. Changes must be made by an operator outside this server."""

_DRY_RUN_NOTICE = """\
## The server is running in DRY-RUN mode
Write tools only return the request they would send and never change NetBox.
Tell the user that changes were simulated."""


def _tool_visible(*tags: str) -> bool:
    """Whether a tool with these tags survives READ_ONLY_MODE and DISABLED_TAGS."""
    if NETBOX_CONFIG.read_only_mode and READ_ONLY_TAG not in tags:
        return False
    return not NETBOX_CONFIG.disabled_tags & set(tags)


def build_instructions() -> str:
    """Describe the server to the model, including the active safety modes."""
    sections = []
    if NETBOX_CONFIG.read_only_mode:
        sections.append(_READ_ONLY_NOTICE)
    elif NETBOX_CONFIG.dry_run_mode:
        sections.append(_DRY_RUN_NOTICE)
    if NETBOX_CONFIG.default_branch:
        sections.append(
            f"Calls default to the netbox-branching branch "
            f"{NETBOX_CONFIG.default_branch!r} instead of main."
        )

    sections.append(
        "This MCP server connects to the NetBox DCIM/IPAM API. Its tools cover\n"
        "every object type, named 'app.model' (e.g. 'dcim.device',\n"
        "'ipam.prefix'), plus global search, change logs, IP and rack capacity,\n"
        "cable traces, config rendering, custom scripts, GraphQL queries and\n"
        "netbox-branching branches. The server configuration decides which of\n"
        "them you can call: your tool list is the authority, not this description."
    )

    objects_readable = _tool_visible("netbox", "objects", READ_ONLY_TAG)
    reading = []
    if objects_readable:
        reading.append(
            "Generic tools (netbox_get_objects, netbox_get_object) read every\n"
            "object type."
        )
    reading.append(
        "Always pass 'fields' when listing objects to keep responses small, and\n"
        "resolve related objects to numeric IDs before filtering."
    )
    sections.append("\n".join(reading))

    can_write = _tool_visible("netbox", "write")
    if can_write or _tool_visible("netbox", "delete"):
        writing = [
            "## Writes",
            "Resolve related objects to numeric IDs before writing.",
        ]
        if can_write:
            writing.append(
                "Generic tools such as netbox_create_object write every object type."
            )
            if objects_readable:
                writing.append(
                    "Use netbox_describe_object_type before a write to learn the\n"
                    "required fields."
                )
        sections.append("\n".join(writing))

    return "\n\n".join(sections)


# Initialize FastMCP server
mcp = FastMCP(
    name="NetBox MCP Server",
    version=__version__,
    instructions=build_instructions(),
    auth=auth_provider,
)


@mcp.custom_route(HEALTH_PATH, methods=["GET"], include_in_schema=False)
async def health(_request: Request) -> PlainTextResponse:
    """Liveness probe for the HTTP transports.

    Answering proves the server handles requests, which a TCP connect does not:
    the kernel completes the handshake even while the event loop is stuck. It
    deliberately does not call NetBox, so an outage there does not get a
    healthy MCP server restarted. FastMCP serves custom routes outside the
    bearer-token auth, so the container healthcheck needs no token.
    """
    return PlainTextResponse("ok")


# Register all tools
register_tools(mcp, NETBOX_CONFIG)


def configure_component_visibility() -> None:
    """Apply server-level visibility transforms for read-only and disabled tags."""

    if NETBOX_CONFIG.read_only_mode:
        logger.info("Read-only mode is enabled - restricting to read-only components")
        mcp.enable(tags={"read-only"}, only=True)

    if NETBOX_CONFIG.disabled_tags:
        logger.info(
            "Disabled tags configured: %s - disabling matching components",
            NETBOX_CONFIG.disabled_tags,
        )
        mcp.disable(tags=NETBOX_CONFIG.disabled_tags)


def configure_tool_search() -> None:
    """Apply the optional FastMCP tool-search transform."""

    if not NETBOX_CONFIG.tool_search_enabled:
        return

    strategy = NETBOX_CONFIG.tool_search_strategy
    max_results = NETBOX_CONFIG.tool_search_max_results

    if strategy == "regex":
        mcp.add_transform(RegexSearchTransform(max_results=max_results))
    else:
        mcp.add_transform(BM25SearchTransform(max_results=max_results))

    logger.info(
        "Tool search is enabled - strategy=%s, max_results=%s",
        strategy,
        max_results,
    )


configure_component_visibility()
configure_tool_search()

# Optional response size limit
if NETBOX_CONFIG.response_max_size:
    logger.info(
        "Response size limit is enabled - max %d bytes", NETBOX_CONFIG.response_max_size
    )
    mcp.add_middleware(
        ResponseLimitingMiddleware(max_size=NETBOX_CONFIG.response_max_size)
    )

# Optional rate limiting
if NETBOX_CONFIG.rate_limit_enabled:
    logger.info("Rate limiting is enabled - applying middleware")
    mcp.add_middleware(
        SlidingWindowRateLimitingMiddleware(
            max_requests=NETBOX_CONFIG.rate_limit_max_requests,
            window_minutes=NETBOX_CONFIG.rate_limit_window_minutes,
            get_client_id=rate_limit_client_id,
        )
    )


def main():
    # A typo must not fall back to stdio: the HTTP port would never open while
    # the container healthcheck, which skips non-HTTP transports, kept reporting
    # healthy. Checked here rather than at import, because `fastmcp run` imports
    # this module but picks the transport itself.
    if TRANSPORT_CONFIG.transport_type not in VALID_TRANSPORTS:
        logger.error(
            "Unknown MCP_TRANSPORT %r. Valid values: %s",
            TRANSPORT_CONFIG.transport_type,
            ", ".join([*sorted(VALID_TRANSPORTS), *TRANSPORT_ALIASES]),
        )
        raise SystemExit(1)

    if not NETBOX_CONFIG.netbox_url:
        logger.error("Missing required NetBox URL (NETBOX_URL). Check your .env file.")
        raise SystemExit(1)

    # Without a scheme the request URL is ambiguous, and a silent fallback to
    # http:// would put the API token on the wire in cleartext.
    scheme = urlparse(NETBOX_CONFIG.netbox_url).scheme.lower()
    if scheme not in {"http", "https"}:
        logger.error(
            "NETBOX_URL must start with https:// or http:// (got %r).",
            NETBOX_CONFIG.netbox_url,
        )
        raise SystemExit(1)
    if scheme == "http":
        logger.warning(
            "NETBOX_URL uses plaintext http://. The API token is sent in the "
            "Authorization header on every request - use https:// outside a trusted network."
        )

    if NETBOX_CONFIG.token_passthrough:
        # Each client authenticates with its own NetBox token instead.
        if NETBOX_CONFIG.token:
            logger.warning(
                "NETBOX_TOKEN is ignored: NETBOX_TOKEN_PASSTHROUGH calls NetBox "
                "with each client's own token."
            )
    elif not NETBOX_CONFIG.token:
        logger.error("Missing NetBox API token (NETBOX_TOKEN). Check your .env file.")
        raise SystemExit(1)
    elif not NETBOX_CONFIG.token.startswith("nbt_"):
        logger.info(
            "NETBOX_TOKEN is a legacy v1 token. v1 tokens are deprecated since "
            "NetBox 4.6 - consider a v2 token (nbt_...)."
        )

    if (
        TRANSPORT_CONFIG.transport_type in HTTP_TRANSPORTS
        and not TRANSPORT_CONFIG.http_bearer_token
        and not NETBOX_CONFIG.token_passthrough
    ):
        logger.warning(
            "WARNING: MCP_HTTP_BEARER_TOKEN is not set. The MCP server will run WITHOUT authentication. "
            "Ensure the server is not exposed to untrusted networks (e.g. bind to 127.0.0.1 instead of 0.0.0.0)."
        )

    modes = [
        name
        for name, enabled in (
            ("read-only", NETBOX_CONFIG.read_only_mode),
            ("dry-run", NETBOX_CONFIG.dry_run_mode),
        )
        if enabled
    ]
    logger.info(
        "Starting NetBox MCP Server connecting to %s (modes: %s)...",
        NETBOX_CONFIG.netbox_url,
        ", ".join(modes) or "read-write",
    )

    # Choose transport based on configuration
    if TRANSPORT_CONFIG.transport_type in HTTP_TRANSPORTS:
        # Spelled out as literals: mcp.run() takes a Literal transport name.
        transport = "sse" if TRANSPORT_CONFIG.transport_type == "sse" else "http"
        label = "SSE" if transport == "sse" else "Streamable"
        logger.info(
            f"Using HTTP {label} transport on {TRANSPORT_CONFIG.http_host}:{TRANSPORT_CONFIG.http_port}"
        )
        if NETBOX_CONFIG.token_passthrough:
            logger.info(
                f"Per-user NetBox token authentication enabled for {label} transport"
            )
        elif TRANSPORT_CONFIG.http_bearer_token:
            logger.info(f"Bearer token authentication enabled for {label} transport")

        mcp.run(
            transport=transport,
            host=TRANSPORT_CONFIG.http_host,
            port=TRANSPORT_CONFIG.http_port,
        )
    else:
        # STDIO transport
        logger.info("Using STDIO transport")
        mcp.run()


if __name__ == "__main__":
    main()
