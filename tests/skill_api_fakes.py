"""A fake Batch API client for the skill routes: each request's attached files are written back to
a folder, as the session would have had them, and `make(folder)` gives the output file's text. No network."""

import base64
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

HEAD = re.compile(r"^File inputs/(\S+?)( \(the (?:image|document) below\))?:(?:\n\n)?", re.S)


def unpack(params: Dict[str, Any], folder: Path) -> str:
    """Writes the request's files into `folder`; returns the invocation line."""
    blocks = params["messages"][0]["content"]
    i = 0
    while i < len(blocks) - 1:
        m = HEAD.match(blocks[i]["text"])
        assert m, blocks[i]["text"][:80]
        path = folder / m.group(1)
        path.parent.mkdir(parents=True, exist_ok=True)
        if m.group(2):
            path.write_bytes(base64.standard_b64decode(blocks[i + 1]["source"]["data"]))
            i += 2
        else:
            path.write_text(blocks[i]["text"][m.end():], encoding="utf-8")
            i += 1
    return blocks[-1]["text"]


class FakeSkillBatches:
    def __init__(self, make: Callable[[Path], str], model: str, behaviour: Callable[[Path], str],
                 status: List[str]):
        self.make, self.model, self.behaviour, self.status = make, model, behaviour, status
        self.created: List[List[Dict[str, Any]]] = []
        self.by_id: Dict[str, List[Dict[str, Any]]] = {}

    def create(self, requests):
        self.created.append(requests)
        bid = f"msgbatch_{len(self.created)}"
        self.by_id[bid] = requests
        return {"id": bid}

    def retrieve(self, batch_id):
        return {"processing_status": self.status.pop(0) if len(self.status) > 1 else self.status[0]}

    def results(self, batch_id):
        for r in self.by_id[batch_id]:
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                unpack(r["params"], folder)
                how = self.behaviour(folder)
                text = "" if how in ("refusal", "errored") else self.make(folder)
            if how == "errored":
                yield {"custom_id": r["custom_id"], "result": {"type": "errored", "error": {"error": {"type": "x"}}}}
                continue
            body = {"refusal": "", "malformed": "Here is the file, but no fence: " + text,
                    "failed": "FAILED: an input file is missing"}.get(how, f"```yaml\n{text}```\n")
            yield {"custom_id": r["custom_id"], "result": {"type": "succeeded", "message": {
                "model": self.model, "stop_reason": "refusal" if how == "refusal" else "end_turn",
                "stop_details": {"type": "refusal", "category": "bio"} if how == "refusal" else None,
                "content": [{"type": "text", "text": body}],
                "usage": {"input_tokens": 2000, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 0,
                          "output_tokens": 1500}}}}


class FakeSkillClient:
    def __init__(self, make: Callable[[Path], str], model: str, behaviour: Optional[Callable[[Path], str]] = None,
                 status: Optional[List[str]] = None):
        self.messages = type("M", (), {})()
        self.messages.batches = FakeSkillBatches(make, model, behaviour or (lambda f: "ok"), status or ["ended"])

    def sent(self) -> List[Dict[str, Any]]:
        return [r for batch in self.messages.batches.created for r in batch]
