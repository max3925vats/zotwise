"""Who decided a concept merge, as written in concepts_merges.yaml and as readers use it."""

from typing import Any, Optional

# Who made a decision: a pass 2 run writes `pass2-<run id>`; a merge accepted by hand is the owner's. Files
# written by earlier versions name the owner by first name instead, so readers go through decider() and treat
# every value that is not a run's as the owner's: an old merges file keeps working unchanged.
OWNER = "owner"
RUN_PREFIX = "pass2-"


def decider(value: Any) -> Optional[str]:
    """A `decided_by` value as readers use it: a run's value as written, any other value the owner's."""
    if value is None or value == "":
        return None
    text = str(value)
    return text if text.startswith(RUN_PREFIX) else OWNER


__all__ = ["OWNER", "RUN_PREFIX", "decider"]
