"""What to move between the shops and what to buy (2026-12-16).

Each product's pace is what it sold in the last ``WINDOW`` days, returns taken
off, over the days it was there to sell: from its first delivery, and up to its
last sale when nothing is left - an empty shelf sells nothing, and counting
those days would make the best sellers look slow.

A product is short when what can be sold plus what is on the way lasts no
longer than the supplier takes to deliver and ``SAFETY`` days more. Then it is
topped up to the delivery time plus Settings -> Rules "Reorder enough for".
A shop that is short takes first what another shop has beyond its own need;
only what the whole business lacks is bought.

Opened samples are not stock to sell. The supplier is the last one the product
was bought from. Products with the restock bell off are left out.
"""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from math import ceil

from django.db.models import Max, Min, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .lead_time import lead_stats_by_supplier
from .rules import rules
from .store_stock import active_stores, full_price_units, stock_by_store

WINDOW = 60
SAFETY = 7
LONGEST = 45        # days from order to delivery still believed
MIN_DAYS = 14       # two sales on the first day are not a pace of two a day


def _units(sold, days, span):
    """Units for ``days`` at ``sold`` per ``span`` days, rounded up."""
    return -(-(sold * days) // span) if sold > 0 else 0


def _lead_days(stats, default):
    """``(days, measured)``. A median under a day is an order written down when
    the goods were already here, and one over ``LONGEST`` is an order confirmed
    long after it came: neither says anything about the wait."""
    if stats and 1 <= stats['median_days'] <= LONGEST:
        return ceil(round(stats['median_days'], 1)), True
    return default, False


def _span(first_in, end, since):
    """Days the product was there to sell."""
    return max(round((end - max(since, first_in or since)).total_seconds() / 86400), MIN_DAYS)


def days_left(product_id, now=None):
    """Days what can be sold still lasts at the pace ``suggestions`` uses; None when
    there is nothing on the shelf or it has not sold in ``WINDOW`` days."""
    from ..models import Purchase, Sale
    now = now or timezone.now()
    since = now - timedelta(days=WINDOW)
    units = stock_by_store([product_id]).get(product_id, {})
    available = sum(full_price_units(s, units.get(s.id, 0)) for s in active_stores()) + units.get(None, 0)
    sold = (Sale.objects.filter(is_sample=False, product_id=product_id)
            .annotate(at=Coalesce('order__created_at', 'date')).filter(at__gte=since, at__lte=now)
            .aggregate(q=Sum('quantity'))['q'] or 0)
    if available <= 0 or sold <= 0:
        return None
    first_in = Purchase.objects.filter(product_id=product_id).aggregate(d=Min('date'))['d']
    return available * _span(first_in, now, since) // sold


def _coming(product_ids):
    """Units on orders not received yet: ``({product: units}, {(product, store): units})``."""
    from ..models import InboundPendingItem
    total, by_shop = defaultdict(int), defaultdict(int)
    for product_id, quantity, allocation in InboundPendingItem.objects.filter(
            inbound_order__status='pending_receipt', product_id__in=product_ids,
            ).values_list('product_id', 'quantity', 'allocation'):
        total[product_id] += quantity
        left = quantity
        for store_id, units in (allocation or {}).items():
            units = min(int(units or 0), left)
            by_shop[product_id, int(store_id)] += units
            left -= units
    return total, by_shop


def suggestions(now=None):
    """``{'moves': [{from, to, lines, units}], 'buys': [{supplier, lead, lines, ...}]}``."""
    from ..models import Product, Purchase, Sale
    now = now or timezone.now()
    since = now - timedelta(days=WINDOW)
    rule = rules()

    sold, last_sale = defaultdict(lambda: defaultdict(int)), {}
    for product_id, store_id, quantity, last in (
            Sale.objects.filter(is_sample=False, product__restock=True, product__archived_at__isnull=True)
            .annotate(at=Coalesce('order__created_at', 'date')).filter(at__gte=since, at__lte=now)
            .values('product_id', 'store_id').annotate(q=Sum('quantity'), last=Max('at')).order_by()
            .values_list('product_id', 'store_id', 'q', 'last')):
        sold[product_id][store_id] += quantity
        last_sale[product_id] = max(last, last_sale.get(product_id, last))
    ids = [pid for pid, shops in sold.items() if sum(shops.values()) > 0]
    if not ids:
        return {'moves': [], 'buys': []}

    stores = active_stores()
    held = stock_by_store(ids)
    coming, coming_to = _coming(ids)
    first_in = dict(Purchase.objects.filter(product_id__in=ids).values('product_id')
                    .annotate(d=Min('date')).order_by().values_list('product_id', 'd'))
    last_buy = {}
    for row in (Purchase.objects.filter(product_id__in=ids, supplier__isnull=False).order_by('-date', '-id')
                .values('product_id', 'supplier_id', 'supplier__name', 'net_cost', 'cost_price')):
        last_buy.setdefault(row['product_id'], row)
    leads = lead_stats_by_supplier()
    products = Product.objects.filter(id__in=ids).prefetch_related('images').in_bulk()

    moves, buys = {}, {}
    for pid in ids:
        product, units, shops_sold = products[pid], held.get(pid, {}), sold[pid]
        free = {s.id: full_price_units(s, units.get(s.id, 0)) for s in stores}
        available = sum(free.values()) + units.get(None, 0)
        total = sum(shops_sold.values())
        end = now if available else last_sale[pid]
        span = _span(first_in.get(pid), end, since)
        buy = last_buy.get(pid)
        supplier_id = buy['supplier_id'] if buy else None
        lead, measured = _lead_days(leads.get(supplier_id), rule.reorder_lead_days)
        soon, full = lead + SAFETY, lead + rule.reorder_cover_days
        full = max(full, soon)
        line = {
            'product': product, 'sold': total, 'coming': coming[pid], 'available': available,
            'shops': [{'name': s.name.split()[0], 'units': free[s.id], 'sold': max(shops_sold.get(s.id, 0), 0),
                       'sample': units.get(s.id, 0) - free[s.id]} for s in stores],
            'samples': sum(units.get(s.id, 0) - free[s.id] for s in stores),
            'days_left': available * span // total,
        }

        spare = {s.id: free[s.id] - _units(shops_sold.get(s.id, 0), full, span) for s in stores}
        for shop in stores:
            here, pace = free[shop.id] + coming_to[pid, shop.id], shops_sold.get(shop.id, 0)
            if pace <= 0 or here * span > pace * soon:
                continue
            need = _units(pace, full, span) - here
            for other in sorted(stores, key=lambda s: -spare[s.id]):
                take = min(need, spare[other.id])
                if other.id == shop.id or take < 1:
                    continue
                move = moves.setdefault((other.id, shop.id), {
                    'from': other, 'to': shop, 'lines': [],
                    'from_short': other.name.split()[0], 'to_short': shop.name.split()[0]})
                move['lines'].append({**line, 'quantity': take, 'has': free[other.id], 'lacks': free[shop.id], 'pace': pace,
                                      'lasts_there': free[shop.id] * span // pace})
                spare[other.id] -= take
                need -= take

        if (available + coming[pid]) * span > total * soon:
            continue
        quantity = _units(total, full, span) - available - coming[pid]
        if quantity < 1:
            continue
        cost = None
        if buy:
            cost = buy['cost_price'] if buy['net_cost'] is None else buy['net_cost']
        group = buys.setdefault(supplier_id, {
            'supplier_id': supplier_id, 'name': buy['supplier__name'] if buy else '',
            'lead': lead, 'measured': measured, 'lines': []})
        group['lines'].append({**line, 'quantity': quantity, 'cost': cost,
                               'amount': (cost or Decimal('0')) * quantity})

    for group in [*moves.values(), *buys.values()]:
        group['lines'].sort(key=lambda l: (l.get('lasts_there', l['days_left']), -l['sold'], l['product'].display_name.lower()))
        group['units'] = sum(l['quantity'] for l in group['lines'])
    for group in buys.values():
        group['amount'] = sum(l['amount'] for l in group['lines'])
        group['out'] = sum(1 for l in group['lines'] if not l['available'])
    return {'moves': sorted(moves.values(), key=lambda m: -m['units']),
            'buys': sorted(buys.values(), key=lambda b: (b['supplier_id'] is None, -b['out'], -b['amount']))}
