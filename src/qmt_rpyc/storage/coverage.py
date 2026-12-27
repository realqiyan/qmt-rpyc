"""Coverage interval algebra: absence is never inferred from min/max."""
from datetime import date, timedelta

DAY = timedelta(days=1)


def _validated(intervals):
    items = tuple(intervals)
    for lo, hi in items:
        if lo > hi:
            raise ValueError('invalid coverage interval: start after end')
    return items


def gaps(start, end, intervals):
    cursor = start
    missing = []
    for lo, hi in sorted(_validated(intervals)):
        if hi < cursor or lo > end:
            continue
        if lo > cursor:
            missing.append((cursor, lo - DAY))
        if hi >= end:
            return tuple(missing)
        cursor = max(cursor, hi + DAY)
    if cursor <= end:
        missing.append((cursor, end))
    return tuple(missing)


def covered(day, intervals):
    """Whether a continuously covered interval contains day."""
    return any(lo <= day <= hi for lo, hi in _validated(intervals))


def covered_rows(rows, intervals, row_date):
    """Filter date-ordered rows with one forward pass over sorted coverage."""
    remaining = iter(sorted(_validated(intervals)))
    current = next(remaining, None)
    for row in rows:
        day = row_date(row)
        while current is not None and current[1] < day:
            current = next(remaining, None)
        if current is None:
            return
        if current[0] <= day:
            yield row


def covered_suffix(end, intervals):
    """Earliest bound continuously covered through end, or None."""
    cursor = end
    found = False
    for lo,hi in sorted(_validated(intervals), reverse=True):
        if lo > cursor or hi < cursor:
            continue
        found = True
        if lo == date.min:
            return lo
        cursor = lo - DAY
    return cursor + DAY if found else None
