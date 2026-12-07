"""Two-frame take-group selection shared by the monitor and portable stations."""


class TakeGroupConflict(Exception):
    """A qualification or decision conflict for a take group (HTTP 409)."""
