"""The PaperQA2 runner's standard-library parts, imported from the bench folder: the job file and the network
guard. The parts that import PaperQA2 or LiteLLM need the bench environment and are not run here."""

import json
import socket
import sys

import pytest

from zotwise.ask.bench import common

sys.path.insert(0, str(common.BENCH_DIR))
from pqa_bench import guard  # noqa: E402
from pqa_bench.job import JobError, load_job  # noqa: E402


@pytest.fixture
def lookups(monkeypatch):
    """socket.getaddrinfo as the guard finds it: a fake that records the names it was asked for."""
    asked = []
    monkeypatch.setattr(guard, "_original", lambda host, *a, **k: asked.append(host) or [("ok",)])
    monkeypatch.setattr(socket, "getaddrinfo", socket.getaddrinfo)   # restored after the test
    return asked


def test_index_guard_lets_no_host_through(lookups):
    guard.install([])
    for host in ("api.crossref.org", "api.semanticscholar.org", "api.openai.com", "huggingface.co",
                 "raw.githubusercontent.com"):
        with pytest.raises(guard.BlockedHost):
            socket.getaddrinfo(host, 443)
    assert lookups == []


def test_question_guard_lets_only_the_anthropic_api_through(lookups):
    guard.install([guard.ANTHROPIC_HOST])
    assert socket.getaddrinfo("api.anthropic.com", 443) == [("ok",)]
    with pytest.raises(guard.BlockedHost):
        socket.getaddrinfo("api.openalex.org", 443)
    assert lookups == ["api.anthropic.com"]


def _job(tmp_path, **over):
    body = {"action": "ask", "out": "o.json", "paper_dir": "p", "index_dir": "i", "index_name": "n",
            "manifest": "m.csv", "embedding_path": "e", "settings": {}, "question": "q",
            "models": {r: "claude-opus-5-5" for r in ("agent", "answer", "summary")},
            "effort": {r: "high" for r in ("agent", "answer", "summary")},
            "max_tokens": {r: 100 for r in ("agent", "answer", "summary")},
            "rates": {"claude-opus-5-5": common.rates("claude-opus-5-5")}, **over}
    path = tmp_path / "job.json"
    path.write_text(json.dumps(body))
    return path


def test_job_file_is_checked_before_anything_runs(tmp_path):
    assert load_job(_job(tmp_path)).usd_limit == 0.0
    with pytest.raises(JobError, match="no prices for claude-opus-5"):
        load_job(_job(tmp_path, models={"agent": "claude-opus-5", "answer": "claude-opus-5-5",
                                        "summary": "claude-opus-5-5"}))
    with pytest.raises(JobError, match="no question"):
        load_job(_job(tmp_path, question=None))
    with pytest.raises(JobError, match="unknown action"):
        load_job(_job(tmp_path, action="download"))
