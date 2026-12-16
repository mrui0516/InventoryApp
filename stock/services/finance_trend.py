"""What the Finance overview draws: the last months side by side, the money
in stock, and the supplier bills to pay next. Figures only; the rules they
follow are in services/finance."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Min, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from ..models import (ARInvoice, BusinessSettings, Expense, Purchase, Sale, SaleOrderCharge)
from . import finance
from .profit import sale_profit_map_for_sale_ids
from .store_stock import active_stores, transfer_margins

ZERO = finance.ZERO
MONTHS = 6
IDLE_DAYS = 90          # in the shop this long with nothing sold: idle money
SOON_DAYS = 30
COST = ExpressionWrapper(F('remaining') * F('cost_price'), output_field=DecimalField(max_digits=14, decimal_places=2))


def _first(day):
    return day.replace(day=1)


def month_trend(until, store=None, months=MONTHS):
    """One row a month, oldest first, ending in the month of ``until``.

    ``sales`` (and ``fees``, ``goods``) and ``received`` exist for every month.
    ``tracked`` is False before Finance started: expenses and payments were not
    recorded then, so those months have no ``net`` and no cash. The months that
    are tracked agree with ``month_profit`` and ``month_cash``."""
    last = _first(until)
    starts = [finance._months_after(last, n) for n in range(1 - months, 1)]
    cut_off = BusinessSettings.get().payables_from
    rows = {start: {'month': start, 'label': start.strftime('%b'), 'sales': ZERO, 'goods': ZERO, 'fees': ZERO,
                    'gross': ZERO, 'charges': ZERO, 'expenses': ZERO, 'received': ZERO, 'net': None,
                    'cash_in': None, 'cash_out': None, 'cash_net': None,
                    'tracked': cut_off is not None and start >= _first(cut_off)} for start in starts}
    begin = starts[0]

    sales = dict(finance._in_shop(Sale.objects, store)
                 .annotate(at=Coalesce('order__created_at', 'date'))
                 .filter(at__date__gte=begin, at__date__lte=until).values_list('id', 'at'))
    for sale_id, row in sale_profit_map_for_sale_ids(list(sales)).items():
        month = rows[_first(timezone.localtime(sales[sale_id]).date())]
        month['sales'] += row['revenue']
        month['goods'] += row['cost']
        month['fees'] += row.get('card_fee') or ZERO
        month['gross'] += row['profit']
    if store is not None:
        for shop_id, day, amount in transfer_margins(begin, until):
            if shop_id == store.pk:
                rows[_first(day)]['gross'] += amount

    charges = finance._in_shop(SaleOrderCharge.objects.filter(
        order__created_at__date__gte=begin, order__created_at__date__lte=until), store, 'order__store')
    for at, amount in charges.values_list('order__created_at', 'amount'):
        rows[_first(timezone.localtime(at).date())]['charges'] += amount
    expenses = finance._in_shop(Expense.objects.filter(period__gte=begin, period__lte=until), store)
    for period, total in expenses.order_by().values_list('period').annotate(total=Sum('amount')):
        rows[_first(period)]['expenses'] += total
    batches = finance._in_shop(Purchase.objects.filter(date__date__gte=begin, date__date__lte=until),
                               store, 'received_store')
    for at, quantity, cost in batches.values_list('date', 'quantity', 'cost_price'):
        rows[_first(timezone.localtime(at).date())]['received'] += (cost or ZERO) * quantity

    for start, row in rows.items():
        if not row['tracked']:
            continue
        row['net'] = row['gross'] + row['charges'] - row['expenses']
        end = min(finance._months_after(start, 1) - timedelta(days=1), until)
        cash = finance.month_cash(start, end, store)
        row['cash_in'] = cash['cash']['in'] + cash['bank']['in']
        row['cash_out'] = cash['cash']['out'] + cash['bank']['out']
        row['cash_net'] = cash['net']
    return [rows[start] for start in starts]


def _top(value):
    """A round number at or above ``value`` for the top of the axis."""
    if value <= 0:
        return Decimal(1)
    step = Decimal(10) ** (len(str(int(value))) - 1)
    for factor in (1, 2, 4, 5, 10):
        if step * factor >= value:
            return step * factor
    return step * 10


def columns(trend, first, second, net=None):
    """Two bars a month, scaled to one axis: ``{top, half, rows, empty}``.
    ``first`` and ``second`` are ``(key, name)``; a month with no figure
    (None) draws nothing."""
    values = [row[key] for row in trend for key in (first[0], second[0]) if row[key] is not None]
    top = _top(max(values, default=ZERO))

    def bar(row, key):
        value = row[key]
        return {'value': value, 'pct': None if value is None else f'{max(value, ZERO) / top * 100:.1f}'}

    return {'top': top, 'half': top / 2, 'names': (first[1], second[1]), 'empty': not any(values),
            'rows': [{'label': row['label'], 'month': row['month'], 'a': bar(row, first[0]),
                      'b': bar(row, second[0]), 'net': row[net] if net else None} for row in trend]}


def sales_split(row):
    """Where a month's money from customers went: ``{total, parts, short}``.
    ``parts`` are the goods (with the card fees), the expenses and what is left;
    in a loss there is nothing left and ``short`` is what was missing."""
    total = row['sales'] + row['charges']
    goods = total - row['gross'] - row['charges']      # cost, card fees and the shops' markup
    left = total - goods - row['expenses']
    whole = max(total, goods + row['expenses'])
    parts = [{'key': 'goods', 'label': 'Goods sold and card fees', 'amount': goods},
             {'key': 'spent', 'label': 'Expenses', 'amount': row['expenses']},
             {'key': 'left', 'label': 'Net profit', 'amount': left}]
    for part in parts:
        share = max(part['amount'], ZERO) / whole * 100 if whole > 0 else ZERO
        part['pct'], part['share'] = f'{share:.1f}', int(share.to_integral_value())
    return {'total': total, 'parts': parts, 'short': -left if left < 0 else ZERO}


def stock_money(trend, store=None, today=None):
    """``{cost, shops: [{label, cost, pct}], months, idle, idle_products, idle_pct}``.

    ``months``: how long the stock lasts at the cost of goods sold in the last
    three full months; None with no sales. ``idle``: stock in for IDLE_DAYS or
    more, of products that sold nothing in that time."""
    today = today or timezone.localdate()
    held = finance._in_shop(Purchase.objects.filter(remaining__gt=0, product__archived_at__isnull=True), store)
    by_shop = dict(held.order_by().values_list('store').annotate(total=Sum(COST)))
    cost = sum((value or ZERO for value in by_shop.values()), ZERO)
    shops = [{'label': s.name.split()[0], 'cost': by_shop.get(s.id) or ZERO} for s in active_stores()
             if store is None or s.id == store.id]
    for shop in shops:
        shop['pct'] = f"{shop['cost'] / cost * 100:.1f}" if cost > 0 else '0'

    full = [row['goods'] for row in trend if finance._months_after(row['month'], 1) <= today][-3:]
    pace = sum(full, ZERO) / len(full) if full else ZERO

    since = today - timedelta(days=IDLE_DAYS)
    old = dict(held.order_by().values_list('product').annotate(first=Min('date')).filter(first__date__lt=since)
               .values_list('product', 'first'))
    sold = set(finance._in_shop(Sale.objects, store).annotate(at=Coalesce('order__created_at', 'date'))
               .filter(at__date__gte=since, quantity__gt=0).values_list('product_id', flat=True))
    idle_ids = set(old) - sold
    idle = sum((value or ZERO for product_id, value in
                held.order_by().values_list('product').annotate(total=Sum(COST)) if product_id in idle_ids), ZERO)
    return {'cost': cost, 'shops': shops, 'months': (cost / pace) if pace > 0 else None, 'idle': idle,
            'idle_products': len(idle_ids), 'idle_pct': f'{idle / cost * 100:.1f}' if cost > 0 else '0',
            'idle_days': IDLE_DAYS}


def _open(row, limit):
    return [part for part in row['schedule'] if part['left'] > 0 and part['on'] <= limit]


def next_bills(groups, today=None):
    """Supplier orders to pay, the soonest first: overdue, or due in SOON_DAYS.
    ``[{order, supplier, on, amount, owed, overdue, days, shops}]``; ``amount`` is
    every instalment due by then, ``shops`` each shop's part of it
    (``[{label, amount}]``)."""
    today = today or timezone.localdate()
    limit, bills = today + timedelta(days=SOON_DAYS), []
    for group in groups:
        for row in group['orders']:
            open_parts = _open(row, limit)
            if open_parts:
                on = open_parts[0]['on']
                bills.append({'order': row['order'], 'supplier': group['supplier'], 'on': on,
                              'amount': sum((part['left'] for part in open_parts), ZERO), 'owed': row['owed'],
                              'overdue': on < today, 'days': abs((on - today).days),
                              'shops': [{'label': shop['label'], 'amount': amount} for shop in row['shops']
                                        if (amount := sum((p['left'] for p in _open(shop, limit)), ZERO))]})
    return sorted(bills, key=lambda bill: (bill['on'], bill['order'].id))


def forecast_bars(forecast):
    """The forecast rows with a bar length each."""
    most = max((row['amount'] for row in forecast), default=ZERO)
    return [{**row, 'pct': f"{row['amount'] / most * 100:.1f}" if most > 0 else '0'} for row in forecast]


def receivable(store=None):
    totals = finance._in_shop(ARInvoice.objects.exclude(status='paid'), store).aggregate(
        total=Sum('total_amount'), paid=Sum('amount_paid'))
    return (totals['total'] or ZERO) - (totals['paid'] or ZERO)
