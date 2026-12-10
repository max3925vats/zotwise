"""`zotwise mcp [--control] [--print-config]`: run the ask tool server (or, with --control, the control server a
chat uses to see zotwise's state and dry-run its actions), or print its Claude desktop configuration."""

import json
import logging
import shutil
import sys
from typing import Any, Dict, List

from ..cli_args import Parser
from ..config import REPO_ROOT, ConfigError, load_config

logger = logging.getLogger(__name__)


def desktop_config(control: bool = False) -> Dict[str, Any]:
    """The block for the Claude desktop app's MCP configuration: `uv run` in this repo. The app starts
    servers with a short PATH, so uv is given by its full path when it can be found. No secrets: the
    server reads config.toml itself. The control server is a second entry of its own, so a chat can have the
    ask tools without it."""
    name, extra = ("zotwise-control", ["--control"]) if control else ("zotwise", [])
    return {"mcpServers": {name: {
        "command": shutil.which("uv") or "uv",
        "args": ["run", "--directory", str(REPO_ROOT), "zotwise", "mcp", *extra],
    }}}


def mcp_main(argv: List[str]) -> int:
    parser = Parser(prog="zotwise mcp",
                                     description="The ask tool server over stdio.")
    parser.add_argument("--print-config", action="store_true",
                        help="print the Claude desktop MCP configuration block for this server, and exit")
    parser.add_argument("--control", action="store_true",
                        help="the control server instead: status, actions, jobs and dry runs for a chat; never starts "
                             "a run")
    args = parser.parse_args(argv)
    if args.print_config:
        print(json.dumps(desktop_config(args.control), indent=2))
        return 0
    # stdout carries the protocol: diagnostics go to stderr, which the app keeps in its MCP log.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s", stream=sys.stderr)
    # pypdf warns about every font it cannot fully parse; the page text is still returned.
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    # Imported here: the SDK is needed by the servers only.
    if args.control:
        from ..control.server import build_control_server
        build_control_server(cfg).run("stdio")
        return 0
    from .server import build_server
    build_server(cfg).run("stdio")
    return 0
