"""Single exception type for every hard render failure."""


class RenderError(Exception):
    """Raised when a note must not be written (fail loudly, write nothing)."""
