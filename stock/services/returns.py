"""Goods a customer brings back (2026-12-16).

A return is its own order, dated the day it happens and booked to the shop that
takes the goods: ``is_return``, ``return_of`` the sale, lines with a negative
quantity and negative payments. Sales, units, profit and the money collected
come down that day without any report knowing about returns; only a count of
orders and "what the customer last paid" have to leave them out.

Cost: a unit that goes back on the shelf takes its cost out of the sale again.
A damaged one does not (its line costs 0), so the loss stays in profit; the
stock log names it, at cost.

An exchange is a return followed by a new sale. The sale uses up the refund
(``settle_exchange``): the refund is moved to the methods the new sale is paid
with, so each method nets to what the customer really paid or got back.
"""
from collections import namedtuple
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

from ..models import Purchase, Sale, SaleOrder, SaleOrderPayment, StockAdjustmentLog
from .stock_ops import consume_stock_fifo, restore_stock_fifo

CENT = Decimal('0.01')
ZERO = Decimal('0.00')
REASONS = ('Changed their mind', 'Faulty', 'Wrong product', 'Other')

Pick = namedtuple('Pick', 'line quantity unit_price damaged')


def returned_units(lines):
    """``{sale id: units already brought back}`` for the given sale lines."""
    rows = (Sale.objects.filter(return_of_id__in=[line.pk for line in lines]).order_by()
            .values_list('return_of_id').annotate(units=Sum('quantity')))
    return {pk: -units for pk, units in rows}


def returnable(order):
    """The order's lines, each with ``back`` (returned before) and ``left``."""
    lines = list(order.items.select_related('product').prefetch_related('product__images').order_by('id'))
    back = returned_units(lines)
    for line in lines:
        line.back = back.get(line.pk, 0)
        line.left = line.quantity - line.back
    return lines


def _unit_cost(line):
    from .profit import _gross_profit_map
    cost = line.cost_basis
    if cost is None:
        cost = (_gross_profit_map([line.pk]).get(line.pk) or {}).get('cost') or ZERO
    return Decimal(cost) / line.quantity


def _on_hand(product):
    return Purchase.objects.filter(product=product).aggregate(s=Sum('remaining'))['s'] or 0


@transaction.atomic
def record(order, picks, *, method, store, user, note=''):
    """Write the return of ``picks`` and refund it by ``method``. Returns it."""
    if order.is_return:
        raise ValidationError('This is a return already.')
    if method not in dict(Sale.PAYMENT_METHOD_CHOICES):
        raise ValidationError('Choose how the money is given back.')
    picks = [pick for pick in picks if pick.quantity > 0]
    if not picks:
        raise ValidationError('Choose at least one product to return.')
    lines = {line.pk: line for line in returnable(order)}
    back = SaleOrder.objects.create(customer=order.customer, store=store, created_by=user, note=note[:200],
                                    is_return=True, return_of=order)
    refund = ZERO
    for pick in picks:
        line = lines.get(pick.line)
        if line is None:
            raise ValidationError('That product is not on this order.')
        name = line.product.display_name
        if pick.quantity > line.left:
            raise ValidationError(f'{name}: only {line.left} can still be returned.')
        if not ZERO <= pick.unit_price <= line.unit_price:
            raise ValidationError(f'{name}: give back between €0 and €{line.unit_price:.2f} per unit.')
        cost = (_unit_cost(line) * pick.quantity).quantize(CENT, rounding=ROUND_HALF_UP)
        Sale.objects.create(
            order=back, product=line.product, customer=order.customer, store=store, quantity=-pick.quantity,
            unit_price=pick.unit_price, cost_basis=ZERO if pick.damaged else -cost, payment_method=method,
            is_sample=line.is_sample, return_of=line, damaged=pick.damaged)
        line.left -= pick.quantity
        refund += pick.unit_price * pick.quantity
        if pick.damaged:
            held = _on_hand(line.product)
            StockAdjustmentLog.objects.create(
                user=user, product=line.product, adjustment_type='purchase_remaining', old_value=held + pick.quantity,
                new_value=held, reason='damaged', note=f'Return #{back.pk}', store=store, cost=cost)
        else:
            restore_stock_fifo(line.product, pick.quantity, store)
    if refund:
        SaleOrderPayment.objects.create(order=back, method=method, amount=-refund)
    _log(back, user, f'Return of order #{order.pk}')
    return back


def _log(back, user, reason):
    from .order_corrections import log_sale_order_change, snapshot_sale_order
    log_sale_order_change(order=back, order_id_snapshot=back.pk, action='create', changed_by=user, reason=reason,
                          before_data={}, after_data=snapshot_sale_order(back))


def undo_stock(back, user):
    """A return about to be deleted: its goods leave the shelf again."""
    for line in back.items.select_related('product'):
        if line.damaged:
            held = _on_hand(line.product)
            StockAdjustmentLog.objects.create(
                user=user, product=line.product, adjustment_type='purchase_remaining', old_value=held + line.quantity,
                new_value=held, reason='mistake', note=f'Return #{back.pk} deleted', store=back.store,
                cost=_unit_cost(line.return_of) * -line.quantity if line.return_of_id else None)
        else:
            consume_stock_fifo(line.product, -line.quantity, back.store, own_only=back.store_id is not None, user=user)


# ------------------------------------------------------------------ exchange
def open_exchange(raw_id, store):
    """The return a new sale is made against, if its refund is still unused."""
    raw_id = str(raw_id or '').strip()
    if not raw_id.isdigit():
        return None
    return (SaleOrder.objects.select_related('customer')
            .filter(pk=int(raw_id), is_return=True, store=store, exchange_sales__isnull=True).first())


def refund_of(back):
    return -(back.payments.aggregate(s=Sum('amount'))['s'] or ZERO)


def settle_exchange(back, order, payment_totals):
    """Use the refund towards ``order``. Returns what each method really took
    for the sale once the refund is off it."""
    if not SaleOrder.objects.filter(pk=back.pk, exchange_sales__isnull=True).exists():
        raise ValueError(f'Return #{back.pk} was already exchanged.')
    left = refund_of(back)
    was = back.payments.first()
    refund, net = {}, {}
    for method, amount in sorted(payment_totals.items(), key=lambda kv: -kv[1]):
        used = min(amount, left)
        left -= used
        net[method] = amount - used
        if used:
            refund[method] = used
    if left and was:                       # the new goods cost less: the rest goes back as chosen
        refund[was.method] = refund.get(was.method, ZERO) + left
    back.payments.all().delete()
    for method, amount in refund.items():
        SaleOrderPayment.objects.create(order=back, method=method, amount=-amount)
    if refund:
        back.items.update(payment_method=max(refund, key=refund.get))
    SaleOrder.objects.filter(pk=order.pk).update(exchange_return=back)
    return net
