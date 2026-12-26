"""How long events are kept, as an operator writes it (docs/adrs/001)."""

# A typo must not empty a database: "3" for "397" is refused.
MIN_RETENTION_DAYS = 30
# A hundred years: far past it the date arithmetic underflows.
MAX_RETENTION_DAYS = 36_500


def check_days(days: int) -> int:
    """A number of days events may be kept for. ValueError otherwise."""
    if not MIN_RETENTION_DAYS <= days <= MAX_RETENTION_DAYS:
        raise ValueError(
            f"must be between {MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS} days"
        )
    return days


def days_in_force(own: int | None, server: int | None) -> int | None:
    """The days an app's events are kept, None for ever: its own number, or the server's when it
    has none. An app's own 0 keeps everything, whatever the server's says."""
    if own is None:
        return server
    return own or None
