"""`python -m pqa_bench <job.json>`: run one job and write its result file.

Exit 0 with a result file, 2 when the job file is bad. The network guard goes in before PaperQA2 or LiteLLM is
imported, so even their import-time fetches are covered.
"""

import logging
import os
import sys
from pathlib import Path

from .guard import ANTHROPIC_HOST, install
from .job import JobError, load_job, write_result


def main(argv: list) -> int:
    if len(argv) != 1:
        print("usage: python -m pqa_bench <job.json>", file=sys.stderr)
        return 2
    try:
        job = load_job(Path(argv[0]))
    except JobError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    # Building the index and showing a request reach no host; a question reaches the Anthropic API only.
    install([ANTHROPIC_HOST] if job.action == "ask" else [])
    # LiteLLM's price map from its own package, never fetched; the embedding model from the local cache only.
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s", stream=sys.stderr)
    import litellm
    litellm.suppress_debug_info = True    # its help banners would otherwise go to stdout
    from .actions import run   # after the guard and the environment, on purpose

    write_result(job.out, run(job))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
