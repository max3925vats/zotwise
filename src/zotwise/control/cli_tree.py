"""Every runnable command path of the zotwise CLI, read from its own argument parsers.

The catalogue of control actions must cover every command, and a new command must not land without a decision
about it. Each command module builds its parser inside its main function, so the parsers are recorded rather than
imported: `parse_known_args` is patched to note each parser it runs on, and the command is called with `--help`;
the last parser noted is the one that printed the help. Sub-parsers and positional choices are then read from the parser itself, never from help text.

A few subcommands are dispatched on the first word before any parser sees it (ingest's own subcommands,
`ask eval report`, `ask bench paperqa`, `check calibrate`, `summaries status`); `HIDDEN` names them, and the walk parses those too.
"""

import argparse
import contextlib
import io
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

__all__ = ["Path_", "HIDDEN", "RUNS_BARE", "cli_paths", "help_text", "parser_for", "parses"]

Path_ = Tuple[str, ...]


def _hidden() -> Dict[Path_, Tuple[str, ...]]:
    from ..ingest.command import SUBCOMMANDS
    return {("ingest",): SUBCOMMANDS, ("ask", "eval"): ("report",), ("ask",): ("bench",),
            ("ask", "bench"): ("paperqa",), ("check",): ("calibrate",), ("summaries",): ("status",)}


HIDDEN = _hidden
# Commands that also run with none of their choice words: `discovery explore --collection X` starts a run, while
# `discovery explore list` and the others are its subcommands. (Most commands with choice words need one.)
RUNS_BARE: Tuple[Path_, ...] = (("discovery", "explore"),)


@contextlib.contextmanager
def _recording(seen: List[argparse.ArgumentParser]) -> Iterator[None]:
    """While active, every parser that parses is appended to `seen`, and then parses as usual."""
    real = argparse.ArgumentParser.parse_known_args

    def recorded(self: argparse.ArgumentParser, *a: Any, **k: Any) -> Any:
        seen.append(self)
        return real(self, *a, **k)

    argparse.ArgumentParser.parse_known_args = recorded  # type: ignore[method-assign,assignment]
    try:
        yield
    finally:
        argparse.ArgumentParser.parse_known_args = real  # type: ignore[method-assign]


def parser_for(path: Path_) -> argparse.ArgumentParser:
    """The deepest parser `zotwise <path> --help` reaches: the one that printed the help. Output is swallowed."""
    from ..cli import _dispatch
    seen: List[argparse.ArgumentParser] = []
    sink = io.StringIO()
    with _recording(seen), contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            _dispatch([*path, "--help"])
        except SystemExit:
            pass
    if not seen:
        raise LookupError(f"zotwise {' '.join(path)}: no parser reached")
    return seen[-1]


def parses(path: Path_, words: Sequence[str]) -> Optional[str]:
    """None when `zotwise <words>` parses with the CLI's own parser for the command `path`, else argparse's
    message. Nothing runs: the parser is found through --help, then given the words its prog does not name."""
    parser = parser_for(path)
    taken = len(parser.prog.split()) - 1
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            parser.parse_args(list(words[taken:]))
        except SystemExit as exc:
            return sink.getvalue().strip() or f"exit {exc.code}"
    return None


def _children(parser: argparse.ArgumentParser) -> Tuple[List[Tuple[str, argparse.ArgumentParser]], List[str]]:
    """(sub-parsers by name, positional choices) of one parser."""
    subs: List[Tuple[str, argparse.ArgumentParser]] = []
    choices: List[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subs.extend((name, p) for name, p in action.choices.items())
        elif not action.option_strings and action.choices is not None:
            choices.extend(str(c) for c in action.choices)
    return subs, choices


def _walk(path: Path_, parser: argparse.ArgumentParser, out: List[Path_]) -> None:
    subs, choices = _children(parser)
    hidden = HIDDEN().get(path, ())
    if (not subs and not choices) or path in RUNS_BARE:
        out.append(path)
    for name, sub in subs:
        _walk((*path, name), sub, out)
    for choice in choices:
        out.append((*path, choice))
    for word in hidden:
        _walk_hidden((*path, word), out)


def _walk_hidden(path: Path_, out: List[Path_]) -> None:
    """A word dispatched before any parser: walked through its parser, or, for a pure dispatcher with none of its
    own (`ask bench`, which only takes `paperqa`), through its own hidden words."""
    try:
        parser = parser_for(path)
    except LookupError:
        for word in HIDDEN().get(path, ()):
            _walk_hidden((*path, word), out)
        return
    _walk(path, parser, out)


# The commands that run with no first word of their own and are reached through the top-level parser.
_TOP_PARSED = ("index", "render", "hubs", "all", "zotero", "migrate-keys")


def cli_paths() -> List[Path_]:
    """Every runnable path, such as ("ingest",), ("ingest", "clear-hold"), ("discovery", "alerts", "fetch")."""
    from ..cli import COMMANDS
    out: List[Path_] = []
    for command in COMMANDS:
        if command in _TOP_PARSED:
            # One shared parser whose first positional is the command; the command itself is the leaf.
            if command == "zotero":
                out.append(("zotero", "inventory"))
            else:
                out.append((command,))
            continue
        _walk((command,), parser_for((command,)), out)
    return sorted(set(out))


def help_text(words: Sequence[str]) -> str:
    """What `zotwise <words> --help` prints, captured in this process (no subprocess, no config needed beyond
    what the command's help already reads)."""
    from ..cli import _dispatch
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            _dispatch([*words, "--help"])
        except SystemExit:
            pass
    return sink.getvalue().strip()
