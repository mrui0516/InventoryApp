"""A stocktake (2026-12-16): count one shop, look at the differences, apply them.

Counting never touches stock and never shows what the system expects, so the
number typed is the number on the shelf. Each line keeps what the system held
at that moment; applying moves today's stock by the difference, so goods sold
or received after a product was counted are not counted twice."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum
from django.utils import timezone

from ..models import Product, Purchase, StockAdjustmentLog, StockCount, StockCountLine
from .stock_ops import consume_stock_fifo, last_cost, restore_stock_fifo
from .store_stock import stock_by_store, store_units

ZERO = Decimal('0.00')
MAX_UNITS = 100000
COST = ExpressionWrapper(F('cost_price') * F('remaining'), output_field=DecimalField(max_digits=14, decimal_places=2))


def in_scope(count):
    """The products this stocktake is about."""
    products = Product.objects.all()
    if count.category_id:
        products = products.filter(category=count.category_id)
    if count.brand:
        products = products.filter(brand__iexact=count.brand)
    return products


def rows(count):
    """What to count: the products of the scope that a shop holds, and any
    already counted. ``counted`` is None until someone counts it."""
    lines = {line.product_id: line for line in count.lines.select_related('counted_by')}
    held = Purchase.objects.filter(remaining__gt=0, store=count.store).values('product_id')
    products = (in_scope(count).filter(Q(pk__in=held) | Q(pk__in=list(lines)))
                .select_related('category').prefetch_related('images').order_by('brand', 'name', 'pk'))
    return [{'product': product, 'line': lines.get(product.pk),
             'counted': lines[product.pk].counted if product.pk in lines else None} for product in products]


@transaction.atomic
def save_line(count, product, user, *, add=None, units=None):
    """Count ``product``: ``units`` on the shelf, or ``add`` to what is counted
    (a scan, so two people can count the same product). ``units=None`` without
    ``add`` takes the product back to not counted. Returns the new number."""
    if count.status != StockCount.OPEN:
        raise ValidationError('This stocktake is closed.')
    line = StockCountLine.objects.filter(count=count, product=product).first()
    if add is None and units is None:
        if line is not None:
            line.delete()
        return None
    total = (line.counted if line else 0) + add if add is not None else units
    total = min(max(total, 0), MAX_UNITS)
    StockCountLine.objects.update_or_create(count=count, product=product, defaults={
        'counted': total, 'expected': store_units(product, count.store), 'counted_by': user})
    return total


def review(count):
    """``{'diffs', 'same', 'uncounted', 'missing', 'extra', ...}`` at cost."""
    lines = list(count.lines.select_related('product', 'counted_by').prefetch_related('product__images'))
    diffs = [line for line in lines if line.diff]
    for line in diffs:
        line.cost = last_cost(line.product) * line.diff
    diffs.sort(key=lambda line: (line.cost, line.diff))
    done = {line.product_id for line in lines}
    uncounted = [row['product'] for row in rows(count) if row['product'].pk not in done]
    held = stock_by_store([p.pk for p in uncounted])
    for product in uncounted:
        product.held = held.get(product.pk, {}).get(count.store_id, 0)
    return {
        'diffs': diffs, 'same': len(lines) - len(diffs), 'counted': len(lines), 'uncounted': uncounted,
        'uncounted_units': sum(p.held for p in uncounted),
        'missing_units': -sum(line.diff for line in diffs if line.diff < 0),
        'missing_cost': -sum((line.cost for line in diffs if line.diff < 0), ZERO),
        'extra_units': sum(line.diff for line in diffs if line.diff > 0),
        'extra_cost': sum((line.cost for line in diffs if line.diff > 0), ZERO),
    }


def _value(product):
    return Purchase.objects.filter(product=product).aggregate(s=Sum(COST))['s'] or ZERO


def _room(product):
    """Units bought that the system believes gone: found ones go back there."""
    both = Purchase.objects.filter(product=product).aggregate(q=Sum('quantity'), r=Sum('remaining'))
    return (both['q'] or 0) - (both['r'] or 0)


def _move(product, diff, store):
    """Change the shop's stock by ``diff``: ``[(units, cost, log type)]``, the
    cost positive. The stock ledger reads a new batch as stock already added,
    so its log carries the type that says so."""
    if diff < 0:
        units = min(-diff, store_units(product, store))
        cost = consume_stock_fifo(product, units, store, own_only=True)
        return [(-units, cost, 'purchase_remaining')] if units else []
    moves, before = [], _value(product)
    back = min(diff, _room(product))
    if back:
        restore_stock_fifo(product, back, store)
        moves.append((back, _value(product) - before, 'purchase_remaining'))
    if diff > back:                       # more than was ever bought: a batch of its own
        cost = last_cost(product)
        Purchase.objects.create(product=product, quantity=diff - back, remaining=diff - back, store=store,
                                cost_price=cost)
        moves.append((diff - back, cost * (diff - back), 'total_stock'))
    return moves


@transaction.atomic
def apply(count, user, *, zero_uncounted=False):
    """Bring the shop's stock to what was counted, and close the stocktake."""
    closed = StockCount.objects.filter(pk=count.pk, status=StockCount.OPEN).update(
        status=StockCount.APPLIED, closed_by=user, closed_at=timezone.now())
    if not closed:
        raise ValidationError('This stocktake is closed already.')
    if zero_uncounted:
        for row in rows(count):
            if row['line'] is None:
                held = store_units(row['product'], count.store)
                StockCountLine.objects.create(count=count, product=row['product'], counted=0, expected=held,
                                              counted_by=user)
    totals = {-1: [0, ZERO], 1: [0, ZERO]}
    for line in count.lines.select_related('product'):
        if not line.diff:
            continue
        held = store_units(line.product, count.store)
        for moved, cost, kind in _move(line.product, line.diff, count.store):
            total = totals[1 if moved > 0 else -1]
            total[0] += abs(moved)
            total[1] += cost
            StockAdjustmentLog.objects.create(
                user=user, product=line.product, adjustment_type=kind, old_value=held, new_value=held + moved,
                reason='count', note=f'Stocktake #{count.pk}', store=count.store, cost=cost)
            held += moved
    StockCount.objects.filter(pk=count.pk).update(
        missing_units=totals[-1][0], missing_cost=totals[-1][1], extra_units=totals[1][0], extra_cost=totals[1][1])
    count.refresh_from_db()
    return count
