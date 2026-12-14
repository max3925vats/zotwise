"""The argument parser every zotwise command uses: one short letter per option used by several commands, with
the same meaning everywhere, so a letter learnt for one command means the same in all the others.

Commands keep adding their options by the long name only; the parser gives each listed long option its letter
before it parses or prints help. Every other option stays long-only.
"""

import argparse
import difflib
import re
import sys
from typing import Any, Dict, List, NoReturn, Optional, Sequence, Tuple

# The one table of short letters. -h (help), -v (verbose) and -q (quiet) are taken before any command's parser.
SHORT: Dict[str, str] = {
    "--dry-run": "-n", "--name": "-N", "--model": "-m", "--effort": "-e", "--route": "-r", "--workers": "-w",
    "--limit": "-l", "--items": "-k", "--keys": "-k", "--collection": "-c", "--skill-dir": "-s", "--input": "-i",
    "--five-hour-max": "-H", "--weekly-max": "-W", "--usd-total": "-U",
}
# The letters that exist outside the table: help, and the two console flags.
RESERVED = {"-h": "--help", "-v": "--verbose", "-q": "--quiet"}

__all__ = ["Parser", "RESERVED", "SHORT", "closest", "command_parser", "examples_epilog", "known_models", "letters",
           "no_options", "subcommand", "suspicious"]

# argparse's own messages, read to say them more helpfully.
_UNKNOWN = re.compile(r"unrecognized arguments: (.+)$")
_CHOICE = re.compile(r"argument (\S+): invalid choice: '([^']*)' \(choose from (.+)\)$")


def _give_letters(parser: argparse.ArgumentParser) -> None:
    """Add each listed long option's letter to its action, once; a letter already taken in this parser is left
    alone (the letter test fails on such a clash before it can ship)."""
    for action in list(parser._actions):
        for long in [s for s in action.option_strings if s in SHORT]:
            letter = SHORT[long]
            owner = parser._option_string_actions.get(letter)
            if owner is not None and owner is not action:
                continue
            # An option shared by several parsers (discovery's subcommands) gets its letter once and is known
            # by it in each.
            if letter not in action.option_strings:
                action.option_strings = [letter, *action.option_strings]
            parser._option_string_actions[letter] = action


def closest(word: str, names: Sequence[str]) -> List[str]:
    """Up to two names closest to `word`, for "did you mean"."""
    return difflib.get_close_matches(word, list(names), n=2, cutoff=0.6)


def _mean(word: str, names: Sequence[str]) -> str:
    near = closest(word, names)
    return f"; did you mean {' or '.join(near)}?" if near else ""


def known_models() -> List[str]:
    """The model names the code knows, for the -m hint: the triage price table, the built-in defaults and every
    model config.toml names (a missing or unreadable config adds none)."""
    from .config import DEFAULT_CONSOLIDATE_MODEL, DEFAULT_TRIAGE_MODEL, ConfigError, load_config
    from .discovery.triage.prices import PRICES
    names = {*PRICES, DEFAULT_CONSOLIDATE_MODEL, DEFAULT_TRIAGE_MODEL}
    try:
        cfg = load_config()
    except (ConfigError, OSError):
        return sorted(names)
    for key in ("model", "consolidate_model", "summary_model", "equations_model", "triage_model", "map_model",
                "ask_model"):
        value = getattr(cfg, key, None)
        if isinstance(value, str) and value:
            names.add(value)
    for key in ("extract_refusal_models", "summary_refusal_models", "equations_refusal_models",
                "consolidate_refusal_models", "triage_refusal_models", "map_refusal_models"):
        for m in getattr(cfg, key, None) or ():
            name = m[0] if isinstance(m, tuple) else str(m).split(":")[0]
            names.add(name)
    return sorted(names)


def _family(value: str, names: Sequence[str]) -> bool:
    """`value` and a known name differ only by a version step (claude-sonnet-5 beside claude-sonnet-5-5): a
    real model, not a typo."""
    return any(n.startswith(value + "-") or value.startswith(n + "-") for n in names)


def _number(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:
        return None


def suspicious(letter: str, value: str) -> Optional[str]:
    """Why a value given with a short letter looks like the neighbouring letter was meant, or None.

    The typo risk is between short letters (-w and -W, -l and -1), so the long spelling of the same value runs
    (workers excepted: 1 to 8 in either spelling): the long name says what was meant. Each hint names the long
    form to use."""
    from .run_options import MAX_WORKERS
    n = _number(value)
    if letter == "-w" and n is not None and n > MAX_WORKERS:
        return (f"-w {value}: {value} workers? did you mean -W {value}, the weekly cap (--weekly-max {value})? "
                f"workers go from 1 to {MAX_WORKERS}")
    if letter in ("-W", "-H") and n is not None and n < 10:
        what = "weekly" if letter == "-W" else "5-hour"
        long = "--weekly-max" if letter == "-W" else "--five-hour-max"
        return (f"{letter} {value}: a {what} cap of {value}%? did you mean -w {value} workers? "
                f"Write {long} {value} if you meant the cap")
    if letter == "-l" and n == 0:
        return "-l 0: a limit must be at least 1; leave -l out for the default"
    if letter == "-U" and n == 0:
        return "-U 0: a USD total of 0 sends nothing; write --usd-total 0 if you meant it"
    models = known_models() if letter == "-m" else []
    if letter == "-m" and value not in models and not _family(value, models):
        near = closest(value, models)
        if near:
            return (f"-m {value}: unknown model; did you mean {' or '.join(near)}? "
                    f"Write --model {value} to use it anyway")
    return None


class Parser(argparse.ArgumentParser):
    """argparse with the table's letters, no prefix guessing (`--mod` is not `--model`), "did you mean" for an
    unknown option or choice, and a hint for a suspicious value typed with a short letter. Subcommand parsers
    are made by the same class."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        # The command's line and examples from the one table, when it has them (help_text.py).
        from .help_text import COMMANDS_HELP, SUBCOMMANDS_HELP, help_for
        prog = str(kwargs.get("prog") or "")
        line, examples = help_for(prog)
        if line:
            kwargs["description"] = line
            kwargs["formatter_class"] = argparse.RawDescriptionHelpFormatter
            epilog = examples_epilog(examples) if examples else ""
            listed = COMMANDS_HELP if prog == "zotwise" else SUBCOMMANDS_HELP.get(prog)
            if listed:
                epilog = "commands:\n" + "\n".join(f"  {c:<22}{w}" for c, w in listed) + "\n\n" + epilog
            kwargs["epilog"] = epilog or None
        super().__init__(*args, **kwargs)

    def parse_known_args(self, args: Optional[Sequence[str]] = None,          # type: ignore[override]
                         namespace: Optional[argparse.Namespace] = None) -> Tuple[argparse.Namespace, List[str]]:
        _give_letters(self)
        given = list(sys.argv[1:] if args is None else args)
        for i, arg in enumerate(given):
            letter, value = (arg, given[i + 1] if i + 1 < len(given) else None) if len(arg) == 2 else \
                (arg[:2], arg[2:])
            if arg.startswith("--") or not arg.startswith("-") or letter not in self._option_string_actions:
                continue
            why = suspicious(letter, value) if value is not None else None
            if why is not None:
                self._refuse(why)
        return super().parse_known_args(args, namespace)

    def parse_args(self, args: Optional[Sequence[str]] = None,                  # type: ignore[override]
                   namespace: Optional[argparse.Namespace] = None) -> argparse.Namespace:
        parsed, extras = self.parse_known_args(args, namespace)
        if extras:
            # argparse hands a subcommand's unknown arguments up to the top parser, which knows none of the
            # subcommand's options: the subcommand's own parser says it, with its own names to suggest.
            self._chosen(parsed).error(f"unrecognized arguments: {' '.join(extras)}")
        return parsed

    def _chosen(self, parsed: argparse.Namespace) -> argparse.ArgumentParser:
        """The deepest subcommand parser this parse went into, or this one."""
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                name = getattr(parsed, action.dest, None) if action.dest != argparse.SUPPRESS else None
                sub = action.choices.get(name) if isinstance(name, str) else None
                if isinstance(sub, Parser):
                    return sub._chosen(parsed)
                if sub is not None:
                    return sub
        return self

    def _refuse(self, message: str) -> NoReturn:
        # One line, the reason last: scripts/auto_run.sh shows a refusal's last line.
        sys.stderr.write(f"{self.prog}: {message}\n")
        sys.exit(2)

    def error(self, message: str) -> NoReturn:
        unknown = _UNKNOWN.search(message)
        if unknown:
            word = unknown.group(1).split()[0]
            if word.startswith("-"):
                names = [s for s in self._option_string_actions if s.startswith("--")]
                self._refuse(f"unknown option {word}{_mean(word, names)}")
            self._refuse(f"unexpected argument {word!r} (--help lists what this command takes)")
        choice = _CHOICE.search(message)
        if choice:
            dest, word = choice.group(1), choice.group(2)
            names = [x.strip().strip("'") for x in choice.group(3).split(",")]
            subcommands = ("command", "action", "what", "{" + ",".join(names) + "}", "|".join(names), "ACTION")
            what = "unknown command" if dest in subcommands else f"{dest}: unknown value"
            self._refuse(f"{what} {word!r}{_mean(word, names)}")
        self._refuse(f"{message} (--help lists the options)")

    def format_help(self) -> str:
        _give_letters(self)
        return super().format_help()

    def format_usage(self) -> str:
        _give_letters(self)
        return super().format_usage()


def letters(parser: argparse.ArgumentParser) -> Dict[str, str]:
    """Every single-letter option of `parser` and its subcommand parsers, with the long name it stands for:
    {letter: long name} per parser, as (prog, letter, long) triples flattened for the letter test."""
    _give_letters(parser)
    found: Dict[str, str] = {}
    for action in parser._actions:
        shorts = [s for s in action.option_strings if len(s) == 2 and s[1] != "-"]
        longs = [s for s in action.option_strings if s.startswith("--")]
        for s in shorts:
            found[s] = longs[0] if longs else s
    return found


def examples_epilog(examples: Sequence[str]) -> str:
    """At most two examples under a command's help."""
    return "examples:\n" + "\n".join(f"  {e}" for e in list(examples)[:2])


def command_parser(prog: str, line: str, examples: Sequence[str] = ()) -> Parser:
    """A command's parser with its one-line help and its examples."""
    return Parser(prog=prog, description=line, epilog=examples_epilog(examples) if examples else None,
                  formatter_class=argparse.RawDescriptionHelpFormatter)


def no_options(prog: str, line: str, argv: Sequence[str], examples: Sequence[str] = ()) -> None:
    """A command that takes no options: --help prints its line, anything else given is refused (exit 2)."""
    command_parser(prog, line, examples).parse_args(list(argv))


def subcommand(prog: str, line: str, names: Sequence[str], argv: Sequence[str], examples: Sequence[str] = ()) -> str:
    """The first word of a command made of subcommands: --help lists them, an unknown one gets the closest names
    (exit 2). Returns the subcommand; the rest of argv is the subcommand's own."""
    p = command_parser(prog, line, examples)
    p.add_argument("subcommand", choices=list(names), metavar="|".join(names))
    first = list(argv[:1]) if argv[:1] and not argv[0].startswith("-") else list(argv)
    return str(p.parse_args(first).subcommand)
