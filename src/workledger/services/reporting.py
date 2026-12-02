"""Calendar windows shared by reporting endpoints."""
from datetime import date, timedelta


def report_week(as_of: date | None = None, *, today: date | None = None) -> tuple[date, date]:
    anchor = as_of or today or date.today()
    if as_of is None and anchor.weekday() == 0:
        anchor -= timedelta(days=7)
    monday = anchor - timedelta(days=anchor.weekday())
    return monday, monday + timedelta(days=6)


def event_window(
    period: str | None, as_of: date | None, date_from: str | None, date_to: str | None,
) -> tuple[str | None, str | None]:
    if period is None and as_of is None:
        return date_from, date_to
    if date_from or date_to:
        raise ValueError("Choose a reporting week or an explicit date range.")
    start, end = report_week(as_of)
    return start.isoformat(), end.isoformat()
