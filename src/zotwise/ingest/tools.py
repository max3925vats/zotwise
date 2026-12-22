"""The tools a session may use, and the transcript check.

A permission mode alone left Claude Code's full tool set available (shell, subagents,
web, scheduling); every transcript's init event listed it. Each session now gets an explicit list:

- `--tools` names the built-in tools the session has at all. Anything not named (Agent, WebFetch, Cron...,
  Edit for consolidate) is absent, not merely refused.
- For consolidate, Bash is present but `--allowedTools` pre-approves only grep, head, tail, wc and cut, by
  Claude Code's own `Bash(cmd:*)` rules. Claude Code still applies its own static check on top (it refused
  awk pipes, variables and IFS changes in `cons1`), and anything not pre-approved needs approval, which a
  non-interactive session never gets.

Only these five, not a longer list: awk (`print > file`), sed (`w`), sort
(`-o`) and uniq (an output file argument) can write a file; none of the five can. A shell redirection is
still possible, so the runner's check that `data/` is unchanged stays the backstop, and `bash_problems`
flags it in the transcript.

The tool check reads the transcript afterwards and warns; it never changes an outcome. The write check
(`wrote_outside`) does: a Write or Edit outside the session's folder fails the item.
"""
import shlex
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

from .transcript import Transcript, read_transcript

EXTRACT_TOOLS = ("Read", "Write", "Edit")
CONSOLIDATE_TOOLS = ("Read", "Write", "Bash")
# Consolidate's read-only search over the input folder, only commands that cannot write a file.
SEARCH_COMMANDS = ("grep", "head", "tail", "wc", "cut")
# `cd` neither writes nor reaches the network; the cons1 sessions opened most commands with it.
HARMLESS = ("cd",)
# Shell structure, not commands: a loop of grep calls is still grep. `for x in ...` lists words only.
KEYWORDS = ("do", "then", "else", "elif", "{", "!", "while", "until", "if")    # a command follows
NO_COMMAND = ("for", "done", "fi", "}")
# The init event and a tool_use name the subagent tool differently.
ALIASES = {"Task": "Agent"}
_PUNCTUATION = ";&|<>()\n"


def tool_args(tools: Sequence[str]) -> List[str]:
    """`--tools` for any session; for one with Bash, the search commands pre-approved by name, and `cd`: newer
    Claude Code asks for a rule for every part of a command with shell syntax in it (`$`, brackets), and sessions
    open their searches with `cd inputs && ...`."""
    args = ["--tools", ",".join(tools)]
    if "Bash" in tools:
        args += ["--allowedTools", *(f"Bash({c}:*)" for c in SEARCH_COMMANDS + HARMLESS)]
    return args


def _canon(name: str) -> str:
    return ALIASES.get(name, name)


def _tokens(command: str) -> List[str]:
    lex = shlex.shlex(command, posix=True, punctuation_chars=_PUNCTUATION)
    lex.whitespace = " \t\r"       # a newline separates commands, so it is punctuation, not space
    lex.commenters = ""
    return list(lex)


def bash_problems(command: str) -> List[str]:
    """What in one Bash command falls outside the read-only search list, as short labels; empty when none."""
    if "$(" in command or "`" in command:
        return ["command substitution"]
    try:
        tokens = _tokens(command.replace("\\\n", " "))     # a backslash-newline continues the line
    except ValueError:
        return ["unparsed command"]
    problems: List[str] = []
    segment: List[str] = []
    tokens.append(";")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if set(tok) <= set(_PUNCTUATION) and ">" in tok:
            if segment and segment[-1].isdigit():
                segment.pop()      # the 2 of 2>, a file descriptor, not an argument
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            # 2>/dev/null and 2>&1 write nothing; any other target is a file written.
            if not (target == "/dev/null" or (tok.endswith("&") and target.isdigit())):
                problems.append("output redirection")
            i += 2
            continue
        if set(tok) <= set(_PUNCTUATION) and "<" not in tok:
            problems += _segment_problems(segment)
            segment = []
        elif "<" not in tok:
            segment.append(tok)
        i += 1
    return sorted(set(problems))


def _segment_problems(words: List[str]) -> List[str]:
    """One simple command: its name must be listed."""
    # Leading assignments (F=path) are words of their own before the command name.
    while words and "=" in words[0] and not words[0].startswith("-"):
        words = words[1:]
    while words and words[0] in KEYWORDS:
        words = words[1:]
    if not words or words[0] in NO_COMMAND:
        return []
    name = words[0].rsplit("/", 1)[-1]
    if name in HARMLESS:
        return []
    return [] if name in SEARCH_COMMANDS else [name]


def tool_warning(init_tools: Optional[List[str]], used: Iterable[str], bash_commands: Iterable[str],
                 allowed: Sequence[str]) -> Optional[str]:
    """The run report's warning for one session, or None: tools offered or used outside `allowed`, and
    Bash commands outside the search list when Bash is allowed."""
    ok = {_canon(t) for t in allowed}
    parts = []
    offered = sorted({_canon(t) for t in init_tools or []} - ok)
    if offered:
        parts.append(f"offered tools outside the list ({', '.join(offered)})")
    counts: dict = {}
    for name in used:
        if _canon(name) not in ok:
            counts[_canon(name)] = counts.get(_canon(name), 0) + 1
    if counts:
        parts.append("used tools outside the list (" + ", ".join(f"{k} {v}x" for k, v in sorted(counts.items())) + ")")
    if "Bash" in ok:
        bad = sorted({p for c in bash_commands for p in bash_problems(c)})
        if bad:
            parts.append(f"shell commands outside the read-only search list ({', '.join(bad)})")
    return "; ".join(parts) or None


def transcript_warning(t: Transcript, allowed: Sequence[str]) -> Optional[str]:
    """`tool_warning` for a parsed transcript."""
    return tool_warning(t.init_tools, t.tools_used, t.bash_commands, allowed)


# The start of the failure reason for a session whose transcript shows a write outside its folder.
WROTE_OUTSIDE = "wrote outside its folder"


def writes_outside(t: Transcript, folder: Path) -> List[str]:
    """Every Write, Edit, MultiEdit or NotebookEdit target that, resolved, is outside `folder` (the session's temp
    folder and working directory: a relative target is taken from there). A target the call did not name counts."""
    root = folder.resolve()
    outside: List[str] = []
    for given in t.writes:
        path = Path(given).expanduser() if given else None
        if path is not None and not path.is_absolute():
            path = folder / path
        if path is None or not path.resolve().is_relative_to(root):
            label = given or "(no path)"
            if label not in outside:
                outside.append(label)
    return outside


def wrote_outside(log: Path, folder: Path) -> Optional[str]:
    """`wrote outside its folder: <paths>` when the session's transcript shows such a write, else None. This is the
    primary check that a session wrote nothing it should not: the tool list is the only way a session writes, and it
    does not depend on when anything happened. The protected-path comparison stays the backstop."""
    t = read_transcript(log.read_text(encoding="utf-8", errors="replace") if log.exists() else "")
    outside = writes_outside(t, folder)
    if not outside:
        return None
    return f"{WROTE_OUTSIDE}: " + ", ".join(outside[:3]) + (" ..." if len(outside) > 3 else "")
