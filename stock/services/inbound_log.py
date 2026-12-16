"""Who placed, received, edited, closed, rolled back or cancelled an inbound order."""


def record(user, action, order=None, summary='', ref=None):
    """``order`` may be gone right after (cancelled, deleted): ``ref`` keeps its number."""
    from ..models import InboundLog
    InboundLog.objects.create(
        user=user if getattr(user, 'is_authenticated', False) else None, action=action,
        order=order if order is not None and order.pk else None,
        order_ref=ref or (order.pk if order is not None else None), summary=summary[:255])


def goods(order):
    """What an order holds, in a line: ``Naypes, 12 units, EUR 340.00``."""
    units = (sum(i.quantity for i in order.items.all()) + sum(i.quantity for i in order.pending_items.all()))
    supplier = order.supplier.name if order.supplier_id else 'No supplier'
    return f"{supplier}, {units} unit{'' if units == 1 else 's'}, €{order.total_amount or 0:,.2f}"
