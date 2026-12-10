"""Deterministic renderer: extraction JSON -> Obsidian note.

No network, no model calls. Every function here is a pure transform of its
inputs, so a note-format change is a re-render, never a re-extraction.
"""

from .errors import RenderError

__all__ = ["RenderError"]
