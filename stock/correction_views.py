"""Correct orders (Settings): writing in, changing and deleting a recorded sale."""
import json
import logging
from collections import defaultdict
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date

from .forms import SaleOrderCorrectionForm
from .models import Product, SaleOrder, SaleOrderChangeLog
from .permissions import admin_required
from .services import order_charges
from .services.order_corrections import delete_sale_order_correction, save_sale_order_correction
from .services.product_display import build_product_label, get_product_image_url
from .stores import available_stores, resolve_active_store, scope_sales_by_store, store_for_new_sale
from .view_helpers import _back_to

logger = logging.getLogger(__name__)


def _correction_cart_item(product, *, qty, price, payment, is_split=False, payment_split=None, sample=False):
    return {
        'product_id': product.id,
        'barcode': product.barcode,
        'title': build_product_label(product),
        'image_url': get_product_image_url(product),
        'retail': float(product.default_price) if product.default_price is not None else None,
        'wholesale': float(product.wholesale_price) if product.wholesale_price is not None else None,
        'qty': qty,
        'price': price,
        'payment': payment,
        'isSplit': is_split,
        'paymentSplit': payment_split,
        'sample': bool(sample),
    }


def _build_correction_cart(order):
    """Rich cart payload (with product info) preloaded into the JS cart on edit.

    The authoritative payment split lives in the order-level ``SaleOrderPayment``
    rows (each ``Sale`` line only stores its *primary* method). Reconstruct a
    valid per-line split by greedily allocating the order-level payment pool
    across the lines, so a split order reloads — and re-saves — without
    collapsing back to a single method.
    """
    if not order:
        return []

    valid_methods = ('cash', 'card', 'mbway')
    lines = [
        item for item in order.items.select_related('product').order_by('id')
        if item.product
    ]

    pool = defaultdict(Decimal)
    for payment in order.payments.all():
        if payment.method in valid_methods and payment.amount:
            pool[payment.method] += payment.amount
    # Shipping and fees were paid from the same pool; take them out first so
    # the lines get back only what was paid for goods.
    for charge in order.charges.all():
        if charge.payment_method in pool:
            pool[charge.payment_method] = max(pool[charge.payment_method] - charge.amount, Decimal('0'))
    if not any(pool.values()):
        pool = defaultdict(Decimal)
    if not pool:
        # No order-level tender recorded: fall back to each line's own method.
        for item in lines:
            method = item.payment_method if item.payment_method in valid_methods else 'cash'
            pool[method] += (item.unit_price or Decimal('0')) * item.quantity

    cart = []
    for item in lines:
        remaining = (item.unit_price or Decimal('0')) * item.quantity
        line_map = {}
        for method in valid_methods:
            if remaining <= 0:
                break
            available = pool.get(method, Decimal('0'))
            if available <= 0:
                continue
            take = min(available, remaining)  # each method is visited once per line
            line_map[method] = take
            pool[method] = available - take
            remaining -= take
        if remaining > Decimal('0.01'):
            # Pool underflow (data drift): cover the rest with the line's method.
            fallback = item.payment_method if item.payment_method in valid_methods else 'cash'
            line_map[fallback] = line_map.get(fallback, Decimal('0')) + remaining

        methods_used = [m for m in valid_methods if line_map.get(m, Decimal('0')) > 0]
        is_split = len(methods_used) > 1
        payment_split = {m: float(round(line_map[m], 2)) for m in methods_used} if is_split else None
        if methods_used:
            primary = max(methods_used, key=lambda m: line_map[m])
        else:
            primary = item.payment_method if item.payment_method in valid_methods else 'cash'

        cart.append(_correction_cart_item(
            item.product, qty=item.quantity, price=float(item.unit_price),
            payment=primary, is_split=is_split, payment_split=payment_split, sample=item.is_sample,
        ))
    return cart


def _enrich_correction_items(raw_items):
    """Rebuild the rich cart from submitted minimal items (used on validation error)."""
    ids = []
    for row in raw_items:
        try:
            ids.append(int(row.get('product_id')))
        except (TypeError, ValueError):
            continue
    products = {p.id: p for p in Product.all_objects.filter(id__in=ids)}
    cart = []
    for row in raw_items:
        try:
            product = products[int(row.get('product_id'))]
            qty = int(row.get('qty', 0))
            price = float(row.get('price', 0))
        except (TypeError, ValueError, KeyError):
            continue
        cart.append(_correction_cart_item(product, qty=qty, price=price, payment=str(row.get('payment', '')).strip(),
                                          sample=row.get('sample') in (True, 1, '1', 'true')))
    return cart


def _parse_correction_cart(request):
    """Parse + validate items_json/payments_json from the correction POST.

    Returns ``(line_items, payment_totals, order_revenue, charges)`` mirroring
    the POS outbound contract; payments cover goods plus charges. Raises
    ``ValueError`` with a user-facing message.
    """
    valid_methods = {'cash', 'card', 'mbway'}
    method_priority = {'cash': 0, 'card': 1, 'mbway': 2}

    try:
        items = json.loads(request.POST.get('items_json') or '[]')
    except (ValueError, TypeError):
        raise ValueError('Could not read the order lines.')
    if not isinstance(items, list) or not items:
        raise ValueError('Add at least one product line before saving.')

    parsed = []
    order_revenue = Decimal('0.00')
    line_payment_totals = defaultdict(Decimal)
    for row in items:
        try:
            product_id = int(row.get('product_id'))
            qty = int(row.get('qty', 0))
            price = Decimal(str(row.get('price', 0)))
        except (TypeError, ValueError, ArithmeticError):
            raise ValueError('Quantity and price must be numbers.')
        if qty < 1 or price <= 0:
            raise ValueError('Each line needs a product, quantity of at least 1, and a price above 0.')
        try:
            product = Product.objects.get(id=product_id)
        except Product.DoesNotExist:
            raise ValueError('A selected product no longer exists.')
        line_payment = str(row.get('payment', '')).strip()
        line_total = price * qty
        order_revenue += line_total
        if line_payment in valid_methods:
            line_payment_totals[line_payment] += line_total
        parsed.append({'product': product, 'quantity': qty, 'unit_price': price, 'payment': line_payment,
                       'sample': row.get('sample') in (True, 1, '1', 'true')})

    try:
        raw_payments = json.loads(request.POST.get('payments_json') or '[]')
    except (ValueError, TypeError):
        raw_payments = []

    payment_totals = defaultdict(Decimal)
    if isinstance(raw_payments, list) and raw_payments:
        for entry in raw_payments:
            method = str(entry.get('method', '')).strip()
            try:
                amount = Decimal(str(entry.get('amount', 0)))
            except (TypeError, ValueError, ArithmeticError):
                raise ValueError('Payment amount must be a number.')
            if method in valid_methods and amount > 0:
                payment_totals[method] += amount
    elif line_payment_totals:
        payment_totals = line_payment_totals

    if not payment_totals:
        raise ValueError('Choose a payment method for the order.')

    charges = order_charges.parse_charges(request.POST.get('charges_json'))
    due = order_revenue + order_charges.charges_total(charges)
    paid_total = sum(payment_totals.values(), Decimal('0.00'))
    if abs(paid_total - due) > Decimal('0.01'):
        raise ValueError(f'Payments (EUR {paid_total:.2f}) must add up to the order total (EUR {due:.2f}).')

    primary_method = min(payment_totals.items(), key=lambda kv: (-kv[1], method_priority.get(kv[0], 9)))[0]
    line_items = [
        {
            'product': row['product'],
            'quantity': row['quantity'],
            'unit_price': row['unit_price'],
            'payment_method': row['payment'] if row['payment'] in valid_methods else primary_method,
            'sample': row['sample'],
        }
        for row in parsed
    ]
    return line_items, dict(payment_totals), order_revenue, charges


def _correction_charges(order, request=None):
    """Charges the form starts with: the submitted ones after a refused save,
    otherwise the order's own."""
    if request is not None and request.method == 'POST':
        try:
            rows = json.loads(request.POST.get('charges_json') or '[]')
            if isinstance(rows, list):
                return [{'label': str(r.get('label') or ''), 'amount': str(r.get('amount') or ''),
                         'payment': str(r.get('payment') or '')}
                        for r in rows if isinstance(r, dict)]
        except (TypeError, ValueError):
            pass
    if not order:
        return []
    return [{'label': c.label, 'amount': f'{c.amount:.2f}', 'payment': c.payment_method}
            for c in order.charges.all()]


@login_required
@admin_required
def sale_order_correction_center_view(request):
    query = request.GET.get('q', '').strip()
    start_date = parse_date((request.GET.get('start_date') or '').strip())
    end_date = parse_date((request.GET.get('end_date') or '').strip())

    active_store, store_is_all = resolve_active_store(request)
    orders_qs = scope_sales_by_store(
        SaleOrder.objects
        .select_related('customer', 'store')
        .prefetch_related('items')
        .order_by('-created_at', '-id'),
        active_store, store_is_all,
    )

    if query:
        filters = (
            Q(customer__name__icontains=query) |
            Q(customer__nif__icontains=query) |
            Q(note__icontains=query)
        )
        if query.isdigit():
            filters |= Q(id=int(query))
        orders_qs = orders_qs.filter(filters)

    if start_date:
        orders_qs = orders_qs.filter(created_at__date__gte=start_date)
    if end_date:
        orders_qs = orders_qs.filter(created_at__date__lte=end_date)

    paginator = Paginator(orders_qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    # Group the current page's orders by day (newest first) so the list reads as
    # dated sections rather than one flat run; each day carries a small subtotal.
    order_date_groups = []
    current_group = None
    for order in page_obj.object_list:
        items = list(order.items.all())
        order.view_total_qty = sum(item.quantity for item in items)
        order.view_total_amount = sum((item.quantity * item.unit_price for item in items), Decimal('0.00'))
        order.view_store = order.store.name if order.store_id else '—'

        order_day = timezone.localtime(order.created_at).date()
        if current_group is None or current_group['date'] != order_day:
            current_group = {'date': order_day, 'orders': [], 'count': 0, 'amount': Decimal('0.00')}
            order_date_groups.append(current_group)
        current_group['orders'].append(order)
        current_group['count'] += 1
        current_group['amount'] += order.view_total_amount

    # A day heading carries the whole day, not just the part on this page: a
    # day split across two pages used to show two different partial totals.
    page_days = [group['date'] for group in order_date_groups]
    if page_days:
        day_totals = {}
        day_orders = (orders_qs.filter(created_at__date__in=page_days)
                      .prefetch_related('items'))
        for order in day_orders:
            day = timezone.localtime(order.created_at).date()
            bucket = day_totals.setdefault(day, {'count': 0, 'amount': Decimal('0.00')})
            bucket['count'] += 1
            bucket['amount'] += sum((item.quantity * item.unit_price
                                     for item in order.items.all()), Decimal('0.00'))
        for group in order_date_groups:
            whole = day_totals.get(group['date'])
            if whole:
                group['count'], group['amount'] = whole['count'], whole['amount']

    recent_logs = (
        SaleOrderChangeLog.objects
        .select_related('changed_by', 'order')
        .order_by('-created_at', '-id')[:12]
    )

    return render(request, 'stock/sale_order_correction_center.html', {
        'page_obj': page_obj,
        'order_date_groups': order_date_groups,
        'store_is_all': store_is_all,
        'recent_logs': recent_logs,
        'query': query,
        'start_date': request.GET.get('start_date', ''),
        'end_date': request.GET.get('end_date', ''),
    })


def _sale_order_correction_view(request, order=None):
    order = order or None
    initial_cart = _build_correction_cart(order)

    if request.method == 'POST':
        form = SaleOrderCorrectionForm(request.POST, instance=order)

        if order and 'delete_order' in request.POST:
            order_pk = order.pk
            reason = (request.POST.get('reason') or '').strip()
            if not reason:
                form.add_error('reason', 'Reason is required before deleting an order.')
            if not form.errors:
                try:
                    delete_sale_order_correction(
                        order=order,
                        changed_by=request.user,
                        reason=reason,
                    )
                except ValidationError as exc:
                    form.add_error(None, '; '.join(exc.messages))
                except OperationalError as exc:
                    logger.warning('Order delete hit %s', exc, exc_info=exc)
                    form.add_error(None, 'The database was busy, so the order was NOT deleted. Please try again.')
                else:
                    messages.success(request, f'Order #{order.id} deleted and stock restored.')
                    return _back_to(request, 'sale_order_correction_center',
                                    avoid=(reverse('sale_order_detail', args=[order_pk]),
                                           reverse('sale_order_correction_edit', args=[order_pk])))
        else:
            # Preserve the submitted cart so a validation error does not wipe the work.
            try:
                submitted_raw = json.loads(request.POST.get('items_json') or '[]')
                if isinstance(submitted_raw, list) and submitted_raw:
                    initial_cart = _enrich_correction_items(submitted_raw)
            except (ValueError, TypeError):
                pass

            if form.is_valid():
                try:
                    line_items, payment_totals, _, charges = _parse_correction_cart(request)
                    _active_stores = available_stores()
                    _raw_store = request.POST.get('store')
                    selected_store = next(
                        (s for s in _active_stores if str(s.id) == str(_raw_store)), None
                    )
                    if selected_store is None:
                        selected_store = (order.store if (order and order.store_id) else None) or store_for_new_sale(request)
                    affects_stock = ('affects_stock' in request.POST) if order is None else None
                    saved_order = save_sale_order_correction(
                        order=order,
                        customer=form.cleaned_data.get('customer'),
                        note=form.cleaned_data.get('note'),
                        order_datetime=form.cleaned_data['order_datetime'],
                        line_items=line_items,
                        payment_totals=payment_totals,
                        changed_by=request.user,
                        reason=form.cleaned_data['reason'],
                        store=selected_store,
                        affects_stock=affects_stock,
                        charges=charges,
                    )
                except ValueError as exc:
                    messages.error(request, str(exc))
                except ValidationError as exc:
                    form.add_error(None, '; '.join(exc.messages))
                except OperationalError as exc:
                    # After the commit nothing raises any more (the daily summary
                    # is recalculated quietly), so this one rolled back.
                    logger.warning('Order save hit %s', exc, exc_info=exc)
                    form.add_error(None, 'The database was busy, so the order was NOT saved. Please try again.')
                else:
                    action_label = 'created' if order is None else 'updated'
                    messages.success(request, f'Order #{saved_order.id} {action_label}.')
                    return redirect('sale_order_correction_edit', order_id=saved_order.id)
            else:
                messages.error(request, 'Please fix the highlighted fields.')
    else:
        form = SaleOrderCorrectionForm(instance=order)

    change_logs = []
    if order and order.pk:
        change_logs = order.change_logs.select_related('changed_by').order_by('-created_at', '-id')[:12]

    stores_for_template = available_stores()
    _raw_selected = request.POST.get('store') if request.method == 'POST' else None
    selected_store_id = None
    if _raw_selected:
        _match = next((s for s in stores_for_template if str(s.id) == str(_raw_selected)), None)
        selected_store_id = _match.id if _match else None
    if selected_store_id is None:
        _default_store = (order.store if (order and order.store_id) else None) or store_for_new_sale(request)
        selected_store_id = _default_store.id if _default_store else None

    affects_stock_checked = ('affects_stock' in request.POST) if request.method == 'POST' else True

    return render(request, 'stock/sale_order_correction_form.html', {
        'form': form,
        'order': order,
        'is_create': order is None,
        'change_logs': change_logs,
        'initial_cart': initial_cart,
        'initial_charges': _correction_charges(order, request),
        'store_options': stores_for_template,
        'selected_store_id': selected_store_id,
        'affects_stock_checked': affects_stock_checked,
    })


@login_required
@admin_required
def sale_order_correction_create_view(request):
    return _sale_order_correction_view(request, order=None)


@login_required
@admin_required
def sale_order_correction_edit_view(request, order_id):
    order = get_object_or_404(
        SaleOrder.objects.select_related('customer').prefetch_related('items__product'),
        id=order_id,
    )
    return _sale_order_correction_view(request, order=order)
