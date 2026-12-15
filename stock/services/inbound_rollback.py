"""Undo a receipt that should not have happened: the order's last delivery.

Confirming a receipt is one tap, and a mistaken tap puts stock into the shop
that never arrived. Undoing it by hand means finding the purchase batches,
deleting them, remembering to put the pending lines back and resetting the
order - easy to get half right, and half right is worse than not doing it.

**The one rule that matters: nothing may have been sold from the batches.**
Once a unit has left a batch, its cost is written into the sale that took it
(``Sale.cost_basis``), and deleting the batch would leave that sale describing
stock the app no longer believes existed. So a rollback is refused outright
when any batch has been touched, rather than half-applied.

What it reverses, in the order the receipt created it:

* the purchase batches go, taking their stock with them
* the units go back to the pending lines, as they were before confirmation
* the order returns to awaiting receipt, with its receipt time cleared

Deleting the batches fires the usual signals, so Shopify is told the stock is
gone and perfume prices are recomputed from what is left. Clearing
``received_at`` also takes the order back out of the supplier's lead time,
which is right: it never actually arrived.

An order that came in parts is undone one delivery at a time, the last first;
what was sold from an earlier one does not stand in the way.
"""
from decimal import Decimal

from django.db import transaction

from ..models import InboundPendingItem, Purchase
from .inbound_costs import CENT


def last_delivery(batches):
    """The batches of the order's latest delivery."""
    number = max((b.delivery for b in batches), default=None)
    return [b for b in batches if b.delivery == number]


def can_roll_back(order, batches=None):
    """``(allowed, reason)`` - reason is shown to whoever pressed the button.
    ``batches``: the order's, with their products, when already fetched."""
    if order is None:
        return False, 'Order not found.'
    if batches is None:
        batches = list(order.items.select_related('product').all())
    if not batches:
        return False, ('This order has no stock batches to remove.' if order.status == 'received'
                       else 'This order has not been received yet.')

    return _untouched(last_delivery(batches))


def _untouched(batches):
    """``(allowed, reason)``: nothing sold from the batches, nothing moved to
    the other shop (that transfer would still say what it owes)."""
    sold = [b for b in batches if b.remaining != b.quantity]
    if sold:
        names = ', '.join(sorted({b.product.display_name for b in sold})[:3])
        return False, (
            f'Some of this stock has already been sold ({names}). '
            'Rolling back would leave those sales describing stock that no '
            'longer exists - correct the sales first.')
    moved = [b for b in batches if b.transfer_line_id]
    if moved:
        names = ', '.join(sorted({b.product.display_name for b in moved})[:3])
        return False, (f'Some of it was moved to the other shop ({names}). '
                       'Undo that transfer on Transfers first.')
    return True, ''


def _shipping_open_again(order):
    """Nothing of the order is in any more: each line carries its own shipping
    for its whole quantity, and together they carry the order's bill again. It
    came back through rounded unit costs, so the last line takes the cents."""
    lines = list(InboundPendingItem.objects.filter(inbound_order=order))
    left = order.shipping
    for n, line in enumerate(lines):
        share = line.shipping_share
        if line.shipping_units:
            share = (share * line.quantity / line.shipping_units).quantize(CENT)
        line.shipping_share = left if n == len(lines) - 1 else min(share, left)
        left -= line.shipping_share
        line.shipping_units = None
        line.save(update_fields=['shipping_share', 'shipping_units'])


def roll_back_receipt(order, user=None):
    """Undo the receipt. Returns ``(ok, message)``; changes nothing on refusal."""
    allowed, reason = can_roll_back(order)
    if not allowed:
        return False, reason

    with transaction.atomic():
        # Re-read inside the transaction: between the page rendering and the
        # button being pressed, someone at the till may have sold one.
        everything = list(Purchase.objects.select_related('product')
                          .filter(inbound_order=order))
        batches = last_delivery(everything)
        whole = len(batches) == len(everything)
        allowed, reason = _untouched(batches)
        if not allowed:
            return False, reason

        # One pending line per product and price, with the split between the
        # shops it was received with, so receiving it again needs no retyping.
        lines = {}
        rate = order.iva_rate or Decimal('0')
        for batch in batches:
            net = batch.net_cost
            if net is None:         # changed by hand since: back out of the IVA
                net = (batch.cost_price / (1 + rate / 100)).quantize(Decimal('0.01'))
            with_iva = net * (1 + rate / 100)
            line = lines.setdefault((batch.product_id, net),
                                    {'product': batch.product, 'quantity': 0, 'allocation': {}, 'shipping': Decimal('0')})
            line['quantity'] += batch.quantity
            line['shipping'] += max(batch.cost_price - with_iva, Decimal('0')) * batch.quantity
            shop = batch.received_store_id or batch.store_id
            if shop:
                line['allocation'][str(shop)] = line['allocation'].get(str(shop), 0) + batch.quantity
        # A line of which some is still to come takes its units back.
        waiting = {}
        for item in InboundPendingItem.objects.filter(inbound_order=order):
            waiting.setdefault((item.product_id, item.cost_price), item)
        restored, rows = len(lines), []
        for key, line in lines.items():
            item = waiting.get(key)
            if item is None:
                rows.append((key, line))
                continue
            item.quantity += line['quantity']
            saved = dict(item.allocation or {})
            for shop, units in line['allocation'].items():
                saved[shop] = saved.get(shop, 0) + units
            item.allocation = saved if sum(saved.values()) == item.quantity else {}
            item.save(update_fields=['quantity', 'allocation'])
        # What is put back carries its shipping per unit; with something still in,
        # that stays fixed (shipping_units).
        for (_product_id, net), line in rows:
            InboundPendingItem.objects.create(
                inbound_order=order,
                product=line['product'],
                quantity=line['quantity'],
                cost_price=net,
                shipping_share=line['shipping'].quantize(CENT),
                shipping_units=line['quantity'],
                allocation=line['allocation'],
            )
        if whole:
            _shipping_open_again(order)

        # Deleted one at a time rather than in bulk: a queryset delete fires no
        # per-row signal, and those signals are what tell Shopify the stock is
        # gone and recompute the perfume prices.
        for batch in batches:
            batch.delete()

        order.status = 'pending_receipt'
        order.received_at = None
        order.save(update_fields=['status', 'received_at'])
        from .inbound_receipt import refresh_total
        refresh_total(order)

    return True, (f'Order #{order.id} rolled back. {restored} line(s) are '
                  'awaiting receipt again and the stock has been removed.')


# ------------------------------------------------- a stock-in with no supplier
def can_roll_back_direct(batches):
    """A stock-in made without a supplier (before 2026-11-02 that was allowed):
    the same untouched rule as a receipt."""
    if not batches:
        return False, 'That stock-in is gone already.'
    if any(b.inbound_order_id for b in batches):
        return False, 'Those batches belong to an inbound order: roll back the order instead.'
    return _untouched(batches)


def roll_back_direct(batch_ids):
    """Remove a stock-in made without a supplier. Returns ``(ok, message)``;
    changes nothing on refusal."""
    with transaction.atomic():
        batches = list(Purchase.objects.select_related('product').filter(pk__in=list(batch_ids)))
        if len(batches) != len(set(batch_ids)):
            return False, 'Part of that stock-in is gone already. Reload the page.'
        allowed, reason = can_roll_back_direct(batches)
        if not allowed:
            return False, reason
        units = sum(b.quantity for b in batches)
        products = len({b.product_id for b in batches})
        for batch in batches:       # one at a time: the signals tell Shopify and reprice
            batch.delete()
    return True, f'Stock-in rolled back: {units} unit(s) of {products} product(s) removed.'
