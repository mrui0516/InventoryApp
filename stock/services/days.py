"""Date filters that can use the datetime indexes.

``created_at__date=day`` reads the same rows as the range below, but SQLite
turns ``__date`` into a Python call on every row of the table and cannot use
the index: a day's sales took 22 ms instead of 0.7 ms locally, several times
that on PythonAnywhere's disk (2026-12-22).
"""
from datetime import datetime, time, timedelta

from django.utils import timezone


def day_start(day):
    """Midnight at the start of ``day`` in the shop's time zone (aware)."""
    return timezone.make_aware(datetime.combine(day, time.min))


def on_days(field, first=None, last=None):
    """Filter kwargs: ``field`` falls on a local day from ``first`` to ``last``,
    both included; either may be left open. ``on_days('date', day, day)`` is
    one day."""
    bounds = {}
    if first is not None:
        bounds[f'{field}__gte'] = day_start(first)
    if last is not None:
        bounds[f'{field}__lt'] = day_start(last + timedelta(days=1))
    return bounds
