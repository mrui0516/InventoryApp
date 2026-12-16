from django.core.exceptions import ValidationError
from django.db import transaction

from ..models import Sale, SaleOrder, SaleOrderChangeLog, SaleOrderPayment
from .order_charges import save_charges
from .stock_ops import consume_for_sale, restore_stock_fifo


def snapshot_sale_order(order):
    if not order:
        return {}

    items = list(
        order.items
        .select_related('product')
        .order_by('id')
    )

    total_amount = sum((item.unit_price * item.quantity for item in items), 0)
    total_qty = sum((item.quantity for item in items), 0)

    return {
        'order_id': order.id,
        'affects_stock': order.affects_stock,
        'store_id': order.store_id,
        'store_name': order.store.name if order.store else '',
        'customer_id': order.customer_id,
        'customer_name': order.customer.name if order.customer else '',
        'note': order.note or '',
        'created_at': order.created_at.isoformat() if order.created_at else '',
        'total_qty': total_qty,
        'total_amount': str(total_amount),
        'items': [
            {
                'sale_id': item.id,
                'product_id': item.product_id,
                'product_name': item.product.display_name,
                'barcode': item.product.barcode,
                'quantity': item.quantity,
                'unit_price': str(item.unit_price),
                'payment_method': item.payment_method,
                'date': item.date.isoformat() if item.date else '',
            }
            for item in items
        ],
        'payments': [
            {'method': payment.method, 'amount': str(payment.amount)}
            for payment in order.payments.all()
        ],
        'charges': [
            {'label': charge.label, 'amount': str(charge.amount), 'method': charge.payment_method}
            for charge in order.charges.all()
        ],
    }


def _summarise_quantities(line_items):
    grouped = {}
    for item in line_items:
        product = item['product']
        if not product:
            continue
        if product.id not in grouped:
            grouped[product.id] = {'product': product, 'quantity': 0}
        grouped[product.id]['quantity'] += int(item['quantity'] or 0)
    return list(grouped.values())


def _restore_current_stock(line_items, store=None):
    # back into the shop the order was sold from
    for group in _summarise_quantities(line_items):
        product = group['product']
        quantity_to_restore = group['quantity']
        if quantity_to_restore <= 0:
            continue
        restore_stock_fifo(product, quantity_to_restore, store)


def _refuse_with_returns(order):
    back = order.returns.order_by('id').first() if order is not None else None
    if back is not None:
        raise ValidationError(f'Goods of this order were returned: delete return #{back.pk} first.')


def log_sale_order_change(*, order, order_id_snapshot, action, changed_by, reason, before_data, after_data):
    return SaleOrderChangeLog.objects.create(
        order=order,
        order_id_snapshot=order_id_snapshot,
        action=action,
        changed_by=changed_by,
        reason=reason or '',
        before_data=before_data or {},
        after_data=after_data or {},
    )


@transaction.atomic
def save_sale_order_correction(*, order, customer, note, order_datetime, line_items, payment_totals, changed_by, reason, store=None, affects_stock=None, charges=None):
    # ``charges``: the order's shipping and fees as parsed by
    # order_charges.parse_charges. None leaves the existing ones untouched.
    if not line_items:
        raise ValidationError("Add at least one product line before saving the order.")
    if order is not None and order.is_return:
        raise ValidationError('A return is not edited: delete it and record it again.')
    _refuse_with_returns(order)

    before_data = snapshot_sale_order(order)
    action = 'update' if order else 'create'
    previous_line_items = []

    if action == 'create':
        effective_affects_stock = True if affects_stock is None else bool(affects_stock)
    else:
        effective_affects_stock = order.affects_stock

    # An explicitly selected store wins (lets a correction move the order between
    # stores); otherwise keep the existing order's store.
    target_store = store if store is not None else (
        order.store if (order and order.store_id) else None
    )

    if action == 'update':
        previous_line_items = [
            {
                'product': item.product,
                'quantity': item.quantity,
            }
            for item in order.items.select_related('product').order_by('id')
        ]
        if effective_affects_stock:
            _restore_current_stock(previous_line_items, order.store)

    if order is None:
        order = SaleOrder.objects.create(customer=customer, note=note or '', store=target_store, affects_stock=effective_affects_stock,
                                         created_by=changed_by)

    SaleOrder.objects.filter(pk=order.pk).update(
        customer=customer,
        note=note or '',
        created_at=order_datetime,
        store=target_store,
        affects_stock=effective_affects_stock,
    )
    order.refresh_from_db()

    if action == 'update':
        # Rebuild lines and the order-level payment records from scratch so a
        # removed product is fully rolled back (stock restored above, sale gone).
        order.items.all().delete()
        order.payments.all().delete()

    # Line by line, as the till: units beyond full-price stock are the shops'
    # samples, sold and written as their own sample line (2026-11-26). Each
    # line carries its own Sample tick; without a stock effect only the tick counts.
    created_sales = []
    for item in line_items:
        sample = bool(item.get('sample'))
        if effective_affects_stock:
            parts = [(part.quantity, part.is_sample) for part in consume_for_sale(
                item['product'], item['quantity'], target_store, sample=sample, user=changed_by, sale_order=order)]
        else:
            parts = [(item['quantity'], sample)]
        for quantity, is_sample in parts:
            created_sale = Sale.objects.create(
                order=order,
                product=item['product'],
                customer=customer,
                store=target_store,
                quantity=quantity,
                unit_price=item['unit_price'],
                payment_method=item['payment_method'],
                is_sample=is_sample,
            )
            created_sale.date = order_datetime
            created_sales.append(created_sale)

    if created_sales:
        Sale.objects.bulk_update(created_sales, ['date'])

    # Order-level split tender (authoritative record), mirroring the POS outbound.
    for method, amount in (payment_totals or {}).items():
        if amount and amount > 0:
            SaleOrderPayment.objects.create(order=order, method=method, amount=amount)
    if charges is not None:
        save_charges(order, charges)
    from .card_fees import refresh_after_correction
    refresh_after_correction(order, payment_totals)

    after_data = snapshot_sale_order(order)

    log_sale_order_change(
        order=order,
        order_id_snapshot=order.id,
        action=action,
        changed_by=changed_by,
        reason=reason,
        before_data=before_data,
        after_data=after_data,
    )
    return order


@transaction.atomic
def delete_sale_order_correction(*, order, changed_by, reason):
    _refuse_with_returns(order)
    before_data = snapshot_sale_order(order)
    order_id_snapshot = order.id
    previous_line_items = [
        {
            'product': item.product,
            'quantity': item.quantity,
        }
        for item in order.items.select_related('product').order_by('id')
    ]

    if order.is_return:
        from .returns import undo_stock
        undo_stock(order, changed_by)
    elif order.affects_stock:
        _restore_current_stock(previous_line_items, order.store)
    order.delete()

    log_sale_order_change(
        order=None,
        order_id_snapshot=order_id_snapshot,
        action='delete',
        changed_by=changed_by,
        reason=reason,
        before_data=before_data,
        after_data={},
    )
