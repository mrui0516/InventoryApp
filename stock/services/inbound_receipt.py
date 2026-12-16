"""Receiving an inbound order, whole or part by part (2026-12-15).

One supplier order, one invoice, one bill, however many boxes it comes in. What
has arrived is a ``Purchase`` batch carrying the number of its ``delivery``;
what has not is an ``InboundPendingItem`` whose ``quantity`` is always the units
still to come, so everything that reads pending lines (on the way, low stock,
the shop window) needs no knowledge of part deliveries.

A line's shipping is spread over the units it was ordered with
(``shipping_units``), so every delivery of it costs the same per unit and the
order's total does not move as it arrives. For the same reason IVA and shipping
are fixed once the first units are in.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from ..models import InboundOrder, InboundPendingItem
from .inbound_costs import CENT, check_shipping

ZERO = Decimal('0.00')


def refresh_total(order):
    """The order's total: what came in plus what is still to come."""
    from .finance import order_due
    total = order_due(InboundOrder.objects.prefetch_related('items', 'pending_items').get(pk=order.pk))
    order.total_amount = total
    InboundOrder.objects.filter(pk=order.pk).update(total_amount=total)
    return total


def progress(order):
    """``{arrived, coming, ordered, percent, partial}`` in units."""
    arrived = sum(b.quantity for b in order.items.all())
    coming = sum(i.quantity for i in order.pending_items.all())
    ordered = arrived + coming
    return {'arrived': arrived, 'coming': coming, 'ordered': ordered,
            'percent': arrived * 100 // ordered if ordered else 0, 'partial': bool(arrived and coming)}


def arrived_by_line(order):
    """``{pending item id: units of it already in}``. Lines are matched by
    product and quoted price; a product on two lines counts on the first."""
    left = {}
    for batch in order.items.all():
        left[batch.product_id] = left.get(batch.product_id, 0) + batch.quantity
    return {item.pk: left.pop(item.product_id, 0) for item in order.pending_items.all()}


@transaction.atomic
def receive(order, counts, label=str):
    """Put what arrived into stock. ``counts``: ``{pending item id: {store id:
    units}}``, the units already checked as whole numbers. Returns
    ``{units, products, left, delivery}``; raises ``ValueError`` and changes
    nothing when a count cannot be right."""
    from .store_stock import receive_batches
    from .low_stock import _bought_again

    counts = {pk: {s: n for s, n in split.items() if n > 0} for pk, split in counts.items()}
    counts = {pk: split for pk, split in counts.items() if split}
    if not counts:
        raise ValueError('Nothing counted yet.')
    lines = {i.pk: i for i in InboundPendingItem.objects.filter(inbound_order=order).select_related('product')}
    if set(counts) - set(lines):
        raise ValueError('The order changed since this page was opened. Reload and count again.')
    for pk, split in counts.items():
        if sum(split.values()) > lines[pk].quantity:
            raise ValueError(f'{label(lines[pk].product)}: {sum(split.values())} counted, '
                             f'{lines[pk].quantity} to come. If more arrived, change the quantity on Edit order first.')
    last = order.items.aggregate(n=Max('delivery'))['n']
    if last is None:            # fixed from here on, so it must be right
        check_shipping(order.shipping, [line.shipping_share for line in lines.values()])
    delivery, units, products = (last or 0) + 1, 0, []
    for pk, split in counts.items():
        line, arrived = lines[pk], sum(split.values())
        line.inbound_order = order
        receive_batches(product=line.product, quantity=arrived, cost_price=line.unit_cost, net_cost=line.cost_price,
                        iva_rate=order.iva_rate, allocation=split, supplier=order.supplier, inbound_order=order,
                        delivery=delivery)
        _bought_again(line.product)
        units += arrived
        products.append(line.product_id)
        if arrived == line.quantity:
            line.delete()
            continue
        line.shipping_units = line.shipping_units or line.quantity
        line.quantity -= arrived
        rest = {key: max(int(n) - split.get(int(key), 0), 0) for key, n in (line.allocation or {}).items()}
        line.allocation = {key: n for key, n in rest.items() if n} if sum(rest.values()) == line.quantity else {}
        line.save(update_fields=['shipping_units', 'quantity', 'allocation'])
    left = sum(i.quantity for i in order.pending_items.all().select_related(None))
    if not left:
        order.mark_received(timezone.now())
    refresh_total(order)
    return {'units': units, 'products': products, 'left': left, 'delivery': delivery}


def shipping_carried(line):
    """The part of the order's shipping carried by the units still to come."""
    share = (line.shipping_share or ZERO) * line.quantity / (line.shipping_units or line.quantity)
    return share.quantize(CENT)


@transaction.atomic
def close_rest(order):
    """The rest is not coming: drop the lines still to come and finish the order.
    Returns ``{units, amount}`` - what came off the bill, its shipping included."""
    lines = list(InboundPendingItem.objects.filter(inbound_order=order))
    batches = list(order.items.all())
    if not batches:
        raise ValueError('Nothing has arrived yet: cancel the order instead.')
    if not lines:
        raise ValueError('Everything on this order has arrived already.')
    for line in lines:
        line.inbound_order = order
    units = sum(line.quantity for line in lines)
    amount = sum((line.unit_cost * line.quantity for line in lines), ZERO)
    order.shipping = max(order.shipping - sum((shipping_carried(line) for line in lines), ZERO), ZERO)
    order.save(update_fields=['shipping'])
    for line in lines:
        line.delete()
    finish(order, batches)
    refresh_total(order)
    return {'units': units, 'amount': amount}


def finish(order, batches=None):
    """Nothing more is coming: received on the day of its last delivery."""
    batches = list(order.items.all()) if batches is None else batches
    order.mark_received(max(b.date for b in batches))
