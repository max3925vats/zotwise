"""The vault-relative folders and the guards that keep them apart.

"Hub" always means the layout's hub folder. The briefing folder belongs to the briefing skills: pass C
only ever reads its filename list, whatever it is set to. The constants below are the defaults;
config.toml may set other folders, which reach every pass as a VaultLayout.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Optional, Tuple

from .errors import RenderError

HUB_DIR = PurePosixPath("Literature/Connections/Concepts")
# Hubs of concepts below `summary_min_papers` papers.
HUB_SPARSE_DIR = HUB_DIR / "Sparse"
# The one folder orphans from both hub folders are parked in, inside HUB_DIR.
ORPHAN_DIR = "_orphaned"
PAPER_DIR = PurePosixPath("Literature/Extractions")
BRIEFING_CONCEPTS_DIR = PurePosixPath("Concepts")
# Where `save_answer` writes, and nowhere else.
ANSWERS_DIR = PurePosixPath("Literature/Answers")
# The weekly run notes.
RUNS_DIR = PurePosixPath("Literature/Runs")
# The discovery notes and the triage trial note.
DISCOVERY_DIR = PurePosixPath("Literature/Discovery")
# The concept map's index notes: beside the hub folder, never inside it, so the hub passes and their orphan
# sweep never see them.
MAP_DIR = PurePosixPath("Literature/Connections/Map")

# Read only the head of a note when looking for paper notes and hubs outside the configured folders.
_HEAD_BYTES = 4096
_PAPER_KEY = re.compile(r"^zotero_key:\s*\S", re.MULTILINE)
_HUB_TYPE = re.compile(r"^type:\s*['\"]?paper-concept['\"]?\s*$", re.MULTILINE)


class LayoutError(ValueError):
    """A folder setting is malformed, or two folders overlap."""


@dataclass(frozen=True)
class VaultLayout:
    paper_dir: PurePosixPath
    hub_dir: PurePosixPath
    briefing_dir: PurePosixPath
    # None is HUB_DIR/Sparse, so a layout built with only the first three folders stays consistent.
    hub_sparse_dir: Optional[PurePosixPath] = None
    # A concept with fewer papers than this has its hub in the sparse folder (summary_min_papers).
    sparse_below: int = 3

    @property
    def sparse_dir(self) -> PurePosixPath:
        return self.hub_sparse_dir if self.hub_sparse_dir is not None else self.hub_dir / "Sparse"

    @property
    def hub_folders(self) -> Tuple[PurePosixPath, PurePosixPath]:
        """The two folders that hold one hub set, main first."""
        return self.hub_dir, self.sparse_dir


DEFAULT_LAYOUT = VaultLayout(PAPER_DIR, HUB_DIR, BRIEFING_CONCEPTS_DIR, HUB_SPARSE_DIR)


def _folder(name: str, value: str) -> PurePosixPath:
    p = PurePosixPath(value.strip())
    if p.is_absolute() or value.strip().startswith("~") or re.match(r"^[A-Za-z]:", value.strip()):
        raise LayoutError(f"{name} {value!r} must be relative to vault_root, not absolute")
    if ".." in p.parts:
        raise LayoutError(f"{name} {value!r} must not contain '..'")
    if p in (PurePosixPath("."), PurePosixPath("")):
        raise LayoutError(f"{name} {value!r} must name a folder inside the vault, not the vault root")
    return p


def _within(a: PurePosixPath, b: PurePosixPath) -> bool:
    """a equals b or sits inside it, casefolded: macOS treats Concepts and concepts as one folder."""
    fa, fb = PurePosixPath(str(a).casefold()), PurePosixPath(str(b).casefold())
    return fa == fb or fa.is_relative_to(fb)


def _overlap(names: tuple, a: PurePosixPath, b: PurePosixPath) -> None:
    if _within(a, b) or _within(b, a):
        raise LayoutError(f"{names[0]} {a} and {names[1]} {b} overlap: one equals or contains the other")


def check_layout(paper_dir: str, hub_dir: str, briefing_dir: str, hub_sparse_dir: Optional[str] = None,
                 sparse_below: int = 3) -> VaultLayout:
    """The folder settings as a layout: relative, no `..`, and no folder equal to or inside another,
    except the sparse hub folder, which sits inside the hub folder or beside it.

    Raises:
        LayoutError: On the first rule that fails.
    """
    hub = _folder("hub_dir", hub_dir)
    sparse = _folder("hub_sparse_dir", hub_sparse_dir) if hub_sparse_dir is not None else hub / "Sparse"
    layout = VaultLayout(_folder("paper_dir", paper_dir), hub, _folder("briefing_concepts_dir", briefing_dir),
                         sparse, sparse_below)
    _overlap(("paper_dir", "hub_dir"), layout.paper_dir, layout.hub_dir)
    _overlap(("hub_dir", "briefing_concepts_dir"), layout.hub_dir, layout.briefing_dir)
    _overlap(("paper_dir", "briefing_concepts_dir"), layout.paper_dir, layout.briefing_dir)
    _check_sparse(layout)
    return layout


def _check_sparse(layout: VaultLayout) -> None:
    """Inside hub_dir or beside it, not hub_dir itself nor its
    _orphaned folder, and apart from the paper and briefing folders."""
    sparse, hub = layout.sparse_dir, layout.hub_dir
    beside = PurePosixPath(str(sparse.parent).casefold()) == PurePosixPath(str(hub.parent).casefold())
    if not (_within(sparse, hub) or beside):
        raise LayoutError(f"hub_sparse_dir {sparse} must sit inside hub_dir {hub} or beside it")
    if _within(sparse, hub / ORPHAN_DIR):
        raise LayoutError(f"hub_sparse_dir {sparse} must not be {hub / ORPHAN_DIR} or inside it")
    if _within(hub, sparse):
        raise LayoutError(f"hub_sparse_dir {sparse} must differ from hub_dir {hub} and not contain it")
    _overlap(("hub_sparse_dir", "paper_dir"), sparse, layout.paper_dir)
    _overlap(("hub_sparse_dir", "briefing_concepts_dir"), sparse, layout.briefing_dir)


def check_answers_dir(answers_dir: str, layout: VaultLayout) -> PurePosixPath:
    """The answers folder under the same rules: relative, no `..`, and apart from the
    paper, hub and briefing folders, so a saved answer can never land among notes a render writes.

    Raises:
        LayoutError: On the first rule that fails.
    """
    return _apart("answers_dir", answers_dir, layout)


def check_runs_dir(runs_dir: str, layout: VaultLayout, answers_dir: PurePosixPath) -> PurePosixPath:
    """The weekly run note folder under the same rules, and apart from the answers
    folder too: a run note never lands among notes a render or `save_answer` writes.

    Raises:
        LayoutError: On the first rule that fails.
    """
    folder = _apart("runs_dir", runs_dir, layout)
    _overlap(("runs_dir", "answers_dir"), folder, answers_dir)
    return folder


def check_discovery_dir(discovery_dir: str, layout: VaultLayout, answers_dir: PurePosixPath,
                        runs_dir: PurePosixPath) -> PurePosixPath:
    """The discovery note folder under the same rules, and apart from the answers
    and run note folders too.

    Raises:
        LayoutError: On the first rule that fails.
    """
    folder = _apart("discovery_dir", discovery_dir, layout)
    _overlap(("discovery_dir", "answers_dir"), folder, answers_dir)
    _overlap(("discovery_dir", "runs_dir"), folder, runs_dir)
    return folder


def check_map_dir(map_dir: str, layout: VaultLayout,
                  others: Tuple[Tuple[str, PurePosixPath], ...] = ()) -> PurePosixPath:
    """The concept map folder under the same rules, and apart from the other note folders (`others`, name and
    folder): the map's orphan handling deletes and moves files there, so no other notes may share it.

    Raises:
        LayoutError: On the first rule that fails.
    """
    folder = _apart("map_dir", map_dir, layout)
    for name, other in others:
        _overlap(("map_dir", name), folder, other)
    return folder


def _apart(key: str, value: str, layout: VaultLayout) -> PurePosixPath:
    """A folder setting that must be relative, without `..`, and apart from every folder a render writes."""
    folder = _folder(key, value)
    for name in ("paper_dir", "hub_dir", "briefing_dir"):
        other = getattr(layout, name)
        _overlap((key, "briefing_concepts_dir" if name == "briefing_dir" else name), folder, other)
    _overlap((key, "hub_sparse_dir"), folder, layout.sparse_dir)
    return folder


def _head(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            return fh.read(_HEAD_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _frontmatter(text: str) -> Optional[str]:
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    return text[3:end] if end > 0 else None


def _stray(vault: Path, layout: VaultLayout, pattern: "re.Pattern[str]") -> Optional[Path]:
    """The first note in the vault, outside the briefing folder, whose frontmatter matches `pattern`."""
    briefing = (vault / layout.briefing_dir).resolve()
    for root, dirs, files in os.walk(vault):
        here = Path(root)
        # Hidden folders (.obsidian, .trash) hold no notes; the briefing folder is never opened.
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and (here / d).resolve() != briefing)
        for name in sorted(files):
            if name.endswith(".md"):
                fm = _frontmatter(_head(here / name))
                if fm is not None and pattern.search(fm):
                    return here / name
    return None


def _stray_sparse(vault: Path, layout: VaultLayout) -> Optional[Path]:
    """A hub in a folder inside hub_dir or beside it, while the configured hub_sparse_dir does not exist:
    the sparse folder was renamed in config, not in Obsidian.

    Hubs in hub_dir itself and in `_orphaned/` are where they belong; the briefing folder is never opened.
    Beside hub_dir is covered too, since hub_sparse_dir may sit there.
    """
    hub = vault / layout.hub_dir
    if (vault / layout.sparse_dir).is_dir() or not hub.is_dir():
        return None
    skip = {(vault / layout.briefing_dir).resolve(), (hub / ORPHAN_DIR).resolve(), (vault / layout.paper_dir).resolve()}
    for root, dirs, files in os.walk(hub.parent):
        here = Path(root)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and (here / d).resolve() not in skip)
        if here.resolve() in (hub.resolve(), hub.parent.resolve()):
            continue
        for name in sorted(files):
            if name.endswith(".md"):
                fm = _frontmatter(_head(here / name))
                if fm is not None and _HUB_TYPE.search(fm):
                    return here / name
    return None


def check_paths(vault: Path, layout: VaultLayout = DEFAULT_LAYOUT) -> None:
    """Refuse to run when folders overlap once resolved, or a configured folder is missing while the
    vault holds paper notes or hubs elsewhere (a renamed setting).

    Pass C deletes and moves files in the hub folder, so an overlap would let it touch briefing notes.
    Compared after resolving, so `..` or a symlink cannot hide it.

    Raises:
        RenderError: Before anything is written.
    """
    resolved = {name: Path(str((vault / getattr(layout, name)).resolve()).casefold())
                for name in ("paper_dir", "hub_dir", "briefing_dir", "sparse_dir")}
    for a, b in (("hub_dir", "briefing_dir"), ("paper_dir", "hub_dir"), ("paper_dir", "briefing_dir"),
                 ("sparse_dir", "briefing_dir"), ("paper_dir", "sparse_dir")):
        pa, pb = resolved[a], resolved[b]
        if pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa):
            raise RenderError(f"path guard: {a} {pa} and {b} {pb} overlap")
    for name, pattern, what in (("paper_dir", _PAPER_KEY, "paper notes"), ("hub_dir", _HUB_TYPE, "hubs")):
        folder = vault / getattr(layout, name)
        if folder.is_dir() or not vault.is_dir():
            continue
        found = _stray(vault, layout, pattern)
        if found is not None:
            raise RenderError(
                f"path guard: {name} {folder} does not exist, but the vault holds {what} elsewhere "
                f"({found.relative_to(vault)}); move the folder first, in Obsidian, then set the new path. "
                "Nothing written.")
    found = _stray_sparse(vault, layout)
    if found is not None:
        raise RenderError(
            f"path guard: hub_sparse_dir {vault / layout.sparse_dir} does not exist, but hubs sit in another "
            f"folder by hub_dir ({found.relative_to(vault)}); move the folder first, in Obsidian, then set the "
            "new path. Nothing written.")
