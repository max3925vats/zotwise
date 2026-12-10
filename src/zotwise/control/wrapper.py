"""The wrapper a long control job runs under: `python -m zotwise.control.wrapper EXIT_FILE -- ARGV...`.

It leads the job's process group (control starts it in a new session), runs the command in that group, and when the
command ends writes its exit code to EXIT_FILE, so the job's end is known after the app or chat that started it is
gone. A stop sends SIGTERM to the whole group: the command gets it directly, and the wrapper ignores it so that it
lives to record the code (128 + the signal for a command a signal ended, as a shell reports it).
"""

import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import List


def main(argv: List[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        sys.stderr.write("usage: python -m zotwise.control.wrapper EXIT_FILE -- ARGV...\n")
        return 2
    exit_file, command = Path(argv[0]), argv[2:]
    # Control starts the wrapper with both already ignored; set again for a wrapper started by hand.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # A stop that came before the command started (the group signal then reached only the wrapper, which ignores
    # it) is known from the stop file the stop writes first: the command is then never started, or ended at once.
    stop_file = exit_file.with_suffix(".stop")
    try:
        if stop_file.exists():
            code = 128 + signal.SIGTERM
        else:
            # The command gets the default handlers back, so a stop ends it.
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, preexec_fn=_default_signals)
            if stop_file.exists():
                child.terminate()
            code = child.wait()
    except OSError as exc:
        sys.stderr.write(f"could not start {command[0]}: {exc}\n")
        code = 127
    if code < 0:
        code = 128 - code
    tmp = exit_file.with_name(f".{exit_file.name}.tmp")
    tmp.write_text(f"{code}\n", encoding="utf-8")
    os.replace(tmp, exit_file)
    return 0


def _default_signals() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_DFL)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
