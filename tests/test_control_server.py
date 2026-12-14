"""The chat's control server: its tools are all read-only, there is no way to start or stop a run from it, a
dry run of anything but a chat action is refused, and the ask server is left exactly as it was."""

import asyncio
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from zotwise.ask.command import desktop_config, mcp_main
from zotwise.ask.server import build_server
from zotwise.config import Config
from zotwise.control.actions import actions
from zotwise.control.server import INSTRUCTIONS, NAME, build_control_server

CONTROL_TOOLS = ["actions", "doctor", "dry_run", "holds", "job_log", "jobs", "report", "status"]
ASK_TOOLS = ["citing_lineage", "concept", "outside_citations", "paper", "pdf_pages", "related", "save_answer",
             "schema", "search", "sql", "unextracted"]


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


def _call(cfg: Config, tool: str, args: dict[str, Any]) -> Any:
    result = asyncio.run(build_control_server(cfg).call_tool(tool, args))
    # A tool returning a dict gives it back as the structured content, under "result".
    found = result.structured_content
    return found.get("result", found)


def test_the_tools_are_these_and_every_one_is_read_only(cfg: Config) -> None:
    tools = asyncio.run(build_control_server(cfg).list_tools())
    assert sorted(t.name for t in tools) == CONTROL_TOOLS
    assert all(t.annotations.read_only_hint and not t.annotations.destructive_hint for t in tools)
    assert not [t for t in tools if t.name.startswith(("start", "stop", "run", "cancel"))]


def test_the_ask_server_keeps_its_own_tools(cfg: Config) -> None:
    tools = asyncio.run(build_server(cfg).list_tools())
    assert sorted(t.name for t in tools) == ASK_TOOLS


def test_the_instructions_speak_of_the_user_and_say_runs_start_elsewhere() -> None:
    assert "the user" in INSTRUCTIONS
    assert "app or a terminal" in INSTRUCTIONS


def test_actions_lists_only_chat_actions(cfg: Config) -> None:
    found = _call(cfg, "actions", {})
    assert {a["name"] for a in found["actions"]} == {a.name for a in actions() if a.chat}


def test_dry_run_refuses_an_action_that_is_not_a_chat_action(cfg: Config) -> None:
    found = _call(cfg, "dry_run", {"action": "ingest", "params": {"limit": 1}})
    assert found["outcome"] == "refused"
    assert "zotwise app or the terminal" in found["message"]
    assert not (cfg.data_dir / "control" / "jobs").exists()


def test_dry_run_of_an_unknown_action_names_the_closest(cfg: Config) -> None:
    found = _call(cfg, "dry_run", {"action": "ingest.dryrun"})
    assert found["outcome"] == "refused" and "ingest.dry_run" in found["message"]


def test_dry_run_writes_nothing_so_its_read_only_annotation_holds(cfg: Config) -> None:
    found = _call(cfg, "dry_run", {"action": "merges.accept", "params": {"ids": "3"}})
    assert found["outcome"] == "refused"
    assert not (cfg.data_dir / "logs" / "control").exists() and not (cfg.data_dir / "control").exists()


def test_status_holds_jobs_and_report_on_an_empty_folder(cfg: Config) -> None:
    assert _call(cfg, "status", {})["schema"] == 1
    assert _call(cfg, "holds", {})["holds"] == []
    assert _call(cfg, "jobs", {})["jobs"] == []
    assert _call(cfg, "report", {"kind": "weekly"})["path"] is None


def test_job_log_of_an_unknown_job_is_a_tool_error(cfg: Config) -> None:
    with pytest.raises(ToolError, match="no control job"):
        asyncio.run(build_control_server(cfg).call_tool("job_log", {"job_id": "20261208T1502Z-ingest"}))


def test_print_config_control_gives_its_own_entry() -> None:
    sink = io.StringIO()
    with redirect_stdout(sink):
        assert mcp_main(["--print-config", "--control"]) == 0
    block = json.loads(sink.getvalue())
    assert block == desktop_config(control=True)
    entry = block["mcpServers"][NAME]
    assert entry["args"][-2:] == ["mcp", "--control"]
    assert list(desktop_config()["mcpServers"]) == ["zotwise"]
