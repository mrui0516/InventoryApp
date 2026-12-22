"""Small bar charts of sales, drawn as plain HTML by ``_bars.html``."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import F, Sum
from django.db.models.functions import Coalesce, TruncDate
from .days import on_days


def _bars(rows):
    """Adds ``h`` (0-100 of the tallest) to each row; ``avg`` is 0-1 of it, for the line."""
    values = [max(row['value'], 0) for row in rows]
    top = max(values, default=0)
    for row, value in zip(rows, values):
        row['h'] = round(float(value) / float(top) * 100, 1) if top else 0
    return rows, (float(sum(values)) / len(values) / float(top) if top else 0)


def by_day(sales, day, *, money=True, days=14):
    """The ``days`` days up to ``day``, from a Sale queryset already limited to the
    shop: ``{'rows': [{day, value, h, on}], 'average', 'avg'}``. Euros of goods, or units."""
    first = day - timedelta(days=days - 1)
    what = Sum(F('unit_price') * F('quantity')) if money else Sum('quantity')
    found = dict(sales.filter(**on_days('order__created_at', first, day))
                 .annotate(on_day=TruncDate('order__created_at')).order_by()
                 .values_list('on_day').annotate(value=what))
    rows = [{'day': d, 'value': found.get(d) or 0, 'on': d == day}
            for d in (first + timedelta(days=n) for n in range(days))]
    total = sum(row['value'] for row in rows)
    rows, avg = _bars(rows)
    return {'rows': rows, 'avg': avg, 'any': any(row['value'] for row in rows),
            'average': Decimal(total) / days if money else round(total / days, 1)}


def by_week(sales, today, *, weeks=12):
    """Units sold in each of the last ``weeks`` runs of 7 days, the last one ending
    today, returns taken off."""
    first = today - timedelta(days=7 * weeks - 1)
    units = [0] * weeks
    for day, quantity in (sales.annotate(on_day=TruncDate(Coalesce('order__created_at', 'date')))
                          .filter(on_day__range=(first, today)).order_by()
                          .values_list('on_day').annotate(q=Sum('quantity'))):
        units[(day - first).days // 7] += quantity
    rows = [{'day': first + timedelta(days=7 * n), 'until': first + timedelta(days=7 * n + 6),
             'value': value, 'on': n == weeks - 1} for n, value in enumerate(units)]
    rows, avg = _bars(rows)
    return {'rows': rows, 'avg': avg, 'average': round(sum(units) / weeks, 1), 'any': any(units)}
