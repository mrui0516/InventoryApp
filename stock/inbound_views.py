"""Inbound: ordering, receiving, undoing and correcting what comes in."""
import hashlib
import json
import os
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .forms import (
    DirectPurchaseEditForm, InboundOrderEditForm, InboundPendingFormSet, InboundPurchaseFormSet,
    InboundReceiveForm,
)
from .models import InboundOrder, InboundPendingItem, Product, Purchase, Supplier
from .models.expenses import PAID_METHODS
from .permissions import admin_required, has_admin_access, has_manager_access, manager_required
from .services import finance, inbound_log, rebuild_all_daily_summaries, submissions
from .services.inbound_costs import check_invoice, check_shipping, iva_rate as current_iva_rate
from .services.product_display import build_product_label, get_product_image_url
from .stores import resolve_active_store
from .view_helpers import _refreshes_low_stock, normalize_recorded_at


def annotate_inbound_formset_runtime(formset):
    for line_form in formset.forms:
        purchase = getattr(line_form, 'instance', None)
        if not purchase or not getattr(purchase, 'pk', None):
            continue
        purchase.sold_units = max((purchase.quantity or 0) - (purchase.remaining or 0), 0)
        purchase.line_total = (purchase.cost_price or Decimal('0.00')) * (purchase.quantity or 0)


def _pending_inbound_orders():
    return (
        InboundOrder.objects
        .filter(status='pending_receipt')
        .select_related('supplier')
        .prefetch_related('items', 'payments', 'pending_items__product__images')
        .order_by('-created_at')
    )


def _pending_context():
    reviews = _build_pending_reviews()
    return {'pending_reviews': reviews,
            'pending_total': sum((r['order'].total_amount or Decimal('0') for r in reviews), Decimal('0'))}


def _build_pending_reviews():
    """One card per pending order: how much of it is in and what it owes."""
    from .services.inbound_receipt import progress
    labels = finance.shop_labels()
    return [{'order': order, 'progress': progress(order),
             'bill': finance.bill(order, labels=labels) if finance.tracks_payment(order) else None}
            for order in _pending_inbound_orders()]


def _check_lines(order):
    """What staff need to check a delivery against: photo, name, EAN, quantity.
    No supplier, invoice or cost - the check list is open to every account."""
    lines = []
    for item in order.pending_items.all():
        lines.append({
            'image_url': get_product_image_url(item.product),
            'name': build_product_label(item.product),
            'ean': item.product.barcode or '',
            'quantity': item.quantity,
        })
    return lines


@login_required
def inbound_checklists_view(request):
    """Deliveries on the way, for staff to check off when the boxes arrive."""
    orders = []
    for order in _pending_inbound_orders():
        items = list(order.pending_items.all())
        orders.append({
            'id': order.id,
            'placed': order.placed_at or order.created_at,
            'products': len(items),
            'units': sum(i.quantity for i in items),
        })
    return render(request, 'stock/inbound_checklists.html', {'orders': orders})


@login_required
def inbound_checklist_view(request, order_id):
    order = get_object_or_404(
        InboundOrder.objects.prefetch_related('pending_items__product__images'),
        id=order_id, status='pending_receipt',
    )
    lines = _check_lines(order)
    return render(request, 'stock/inbound_checklist.html', {
        'order_id': order.id,
        'placed': order.placed_at or order.created_at,
        'lines': lines,
        'units': sum(l['quantity'] for l in lines),
        'back_url': reverse('inbound') if has_manager_access(request.user) else reverse('inbound_checklists'),
    })


@login_required
@manager_required
@_refreshes_low_stock
@never_cache        # a reopened phone browser loads it fresh, not an old copy
def inbound_view(request):

    from .reorder_views import SESSION_KEY as REORDER_LINES, inbound_prefill
    from .services.store_stock import active_stores
    today = timezone.localdate()
    shops = active_stores()
    context = {
        'today': today,
        'prefill': inbound_prefill(request),     # what Reorder sent here
        **_pending_context(),
        'alloc_stores': shops if len(shops) > 1 else [],
        'iva_rate': current_iva_rate(),
        # Paying is Finance's, so the dialog asks only an admin; a new order
        # must say how it is paid before it is made.
        'can_pay': has_admin_access(request.user),
        'new_pay': finance.new_order_terms(today) if has_admin_access(request.user) and finance.taking_payments() else None,
        'pay_term': finance.BusinessSettings.current().supplier_term_days,
        'pay_shops': shops,
        'pay_methods': PAID_METHODS,
        # the shop's own receipts (all shops: each shop's part), this month
        'records_url': f"{reverse('sales_records')}?"
                       + urlencode({'view': 'purchases', 'start_date': today.replace(day=1).isoformat(),
                                    'end_date': today.isoformat()}),
    }

    if request.method != 'POST':
        return render(request, 'stock/inbound.html', context)

    # 前端传过来的字段（多行明细 + 可选发票信息）
    items_json  = (request.POST.get('items_json') or '[]').strip()
    supplier_id = request.POST.get('supplier') or None
    invoice_no  = (request.POST.get('invoice_no') or '').strip()
    invoice_date = (request.POST.get('invoice_date') or '').strip()

    # 解析购物车
    try:
        items = json.loads(items_json)
        assert isinstance(items, list) and items, 'Cart is empty.'
    except Exception:
        context['error'] = 'Cart is empty or invalid.'
        return render(request, 'stock/inbound.html', context)

    supplier = Supplier.objects.filter(id=supplier_id).first() if supplier_id else None

    terms = None
    if context['new_pay'] is not None:
        try:
            terms = finance.read_terms(request.POST, {s.id: s for s in shops})
        except ValidationError as e:
            context['error'] = f"Payment: {'; '.join(e.messages)}"
            return render(request, 'stock/inbound.html', context)

    # The same form posted again (refresh, a reopened browser resending, a
    # double tap) is recognised by its one-time token and not recorded twice.
    if submissions.already_claimed(request):
        messages.info(request, 'That stock-in was already recorded - it was not added again.')
        return redirect('inbound')
    # A page cached before tokens existed: the old short guard still applies.
    if not submissions.token_of(request):
        idem_raw = '|'.join([request.path, items_json, str(supplier_id or ''), invoice_no, invoice_date])
        idem_key = 'idem:' + hashlib.sha256(idem_raw.encode('utf-8', 'ignore')).hexdigest()
        if not cache.add(idem_key, 1, timeout=8):
            messages.info(request, 'That stock-in was already recorded - it was not added again.')
            return redirect('inbound')

    try:
        with transaction.atomic():
            submissions.claim(request)      # rolls back with the stock-in if it fails
            order_total = Decimal('0.00')
            upload = request.FILES.get('invoice_file')
            check_invoice(upload)
            iva_rate_now = current_iva_rate()
            iva_rate = iva_rate_now if request.POST.get('add_iva') == '1' else Decimal('0.00')
            try:
                shipping = Decimal((request.POST.get('shipping') or '0').strip().replace(',', '.') or '0')
            except InvalidOperation:
                raise ValueError('Enter the shipping in euro.')
            if not shipping.is_finite() or shipping < 0:
                raise ValueError('Enter the shipping in euro.')
            shipping = shipping.quantize(Decimal('0.01'))
            shares = []

            if supplier:
                # 有供应商：创建“暂定（pending_receipt）”入库单，先不入库、不产生库存，
                # 行项目存为 InboundPendingItem，待确认收货后再转为 Purchase。
                order = InboundOrder.objects.create(
                    supplier=supplier,
                    invoice_no=invoice_no or None,
                    invoice_date=invoice_date or timezone.localdate(),
                    status='pending_receipt',
                    # The order is being placed with the supplier now; this is
                    # the clock the lead time is measured from.
                    placed_at=timezone.now(),
                    total_amount=Decimal('0.00'),
                    iva_rate=iva_rate,
                    shipping=shipping,
                    invoice_file=upload or '',
                )

                for row in items:
                    barcode = str(row.get('barcode', '')).strip()
                    try:
                        qty = int(row.get('qty', 0))
                        cost_price = Decimal(str(row.get('cost_price', 0)))
                    except Exception:
                        raise ValueError('Quantity/cost must be numbers.')

                    if not barcode or qty < 1 or cost_price <= 0:
                        raise ValueError('Invalid item line.')
                    try:
                        share = Decimal(str(row.get('shipping') or 0)).quantize(Decimal('0.01'))
                    except InvalidOperation:
                        raise ValueError('Quantity/cost must be numbers.')

                    product = Product.objects.get(barcode=barcode)

                    # The split between the shops comes on receipt.
                    item = InboundPendingItem.objects.create(
                        inbound_order=order,
                        product=product,
                        quantity=qty,
                        cost_price=cost_price,
                        shipping_share=share,
                    )
                    shares.append(share)
                    order_total += item.unit_cost * qty
                check_shipping(shipping, shares)

                # 回写整单总额
                order.total_amount = order_total
                order.save(update_fields=['total_amount'])
                if terms:
                    finance.apply_terms(order, terms, request.user)
                inbound_log.record(request.user, 'placed', order, inbound_log.goods(order))

                context['success'] = (
                    f'Pending order #{order.id} created for {supplier.name}, €{order_total:.2f}. '
                    f'Confirm receipt below when the goods arrive.'
                )
            else:
                # Since 2026-11-02 every stock-in names its supplier: one made
                # without could only be undone by hand.
                raise ValueError('Choose the supplier: every stock-in is recorded with its supplier.')

    except submissions.AlreadySubmitted:
        request.session.pop(REORDER_LINES, None)
        messages.info(request, 'That stock-in was already recorded - it was not added again.')
        return redirect('inbound')
    except Product.DoesNotExist:
        context['error'] = 'One product not found by barcode.'
    except ValueError as e:
        context['error'] = str(e)
    except Exception as e:
        context['error'] = 'Unexpected error: ' + str(e)

    if context.get('success') and not context.get('error'):
        # Redirect, so a refresh shows the page again instead of resending it.
        request.session.pop(REORDER_LINES, None)
        messages.success(request, context['success'])
        return redirect('inbound')

    # 刷新待收货列表（可能刚新增了一张暂定单）
    context.update(_pending_context())
    return render(request, 'stock/inbound.html', context)


@login_required
@manager_required
def inbound_invoice(request, order_id):
    """The invoice kept with an inbound order: it has no public address."""
    order = get_object_or_404(InboundOrder, pk=order_id)
    if not order.invoice_file:
        raise Http404('No invoice on this order.')
    try:
        return FileResponse(order.invoice_file.open('rb'), filename=os.path.basename(order.invoice_file.name))
    except FileNotFoundError:
        raise Http404('The invoice file is missing.')


def _pending_order(request, order_id):
    """``(order, None)``, or ``(None, response)`` for an order nothing is coming on.

    The status is not part of the lookup: a repeated submit (a double tap, the
    browser sending the POST again) reaches an order the first request finished,
    and must say so instead of showing a 404."""
    order = get_object_or_404(InboundOrder.objects.select_related('supplier')
                              .prefetch_related('items__product', 'pending_items__product__images'), id=order_id)
    if order.status != 'pending_receipt':
        messages.info(request, f'Order #{order.id} was already received.')
        return None, redirect('inbound')
    return order, None


@login_required
@manager_required
@_refreshes_low_stock
def inbound_receive_view(request, order_id):
    """Count what arrived and put it in stock; the rest stays on its way.

    POST ``action``: ``arrive`` (``now-<line>-<shop>``: units), ``close`` (the
    rest is not coming), or the order's own form (Edit order) - ``save``,
    ``cancel``, and ``receive``, which takes in everything on that form (a page
    left open from before part deliveries still sends it)."""
    order, response = _pending_order(request, order_id)
    if response is not None:
        return response
    if request.method != 'POST':
        return _receive_page(request, order)
    action = (request.POST.get('action') or 'save').strip()
    if action == 'arrive':
        return _receive_counted(request, order)
    if action == 'close':
        return _close_rest(request, order)
    return _save_pending_order(request, order, action)


def _receive_page(request, order):
    from .services.inbound_costs import check_shipping
    from .services.inbound_receipt import arrived_by_line, progress
    from .services.store_stock import active_stores, merge_batches
    shops = active_stores()
    active_store, is_all = resolve_active_store(request)
    into = active_store if active_store in shops and not is_all else (shops[0] if shops else None)
    arrived = arrived_by_line(order)
    lines = []
    for item in order.pending_items.all():
        saved = item.allocation or {}
        lines.append({
            'pk': item.pk, 'left': item.quantity, 'arrived': arrived[item.pk],
            'name': build_product_label(item.product), 'ean': item.product.barcode or '',
            'image_url': get_product_image_url(item.product),
            'split': [{'id': s.id, 'short': s.name.split()[0], 'plan': saved.get(str(s.id), 0)} for s in shops]
                     or [{'id': 0, 'short': '', 'plan': 0}],
        })
    batches, deliveries = list(order.items.all()), []
    for number in sorted({b.delivery for b in batches}, reverse=True):
        part = [b for b in batches if b.delivery == number]
        merged = merge_batches(part, by='received', stores=shops)
        for item in merged:
            item.name = build_product_label(item.product)
        deliveries.append({'number': number, 'when': min(b.date for b in part),
                           'units': sum(b.quantity for b in part), 'lines': merged})
    shipping_error = ''
    if not batches:
        try:
            check_shipping(order.shipping, [i.shipping_share for i in order.pending_items.all()])
        except ValueError as e:
            shipping_error = str(e)
    return render(request, 'stock/inbound_receive.html', {
        'order': order,
        'lines': lines,
        'shops': [{'id': s.id, 'short': s.name.split()[0]} for s in shops],
        'into_id': into.id if into else None,
        'progress': progress(order),
        'deliveries': deliveries,
        'next_delivery': max((b.delivery for b in batches), default=0) + 1,
        'coming_amount': finance.order_coming(order),
        'shipping_error': shipping_error,
    })


def _receive_counted(request, order):
    from .services.inbound_receipt import receive
    here = redirect('inbound_receive', order_id=order.id)
    counts = {}
    try:
        for key, value in request.POST.items():
            match = re.fullmatch(r'now-([0-9]+)-([0-9]+)', key)
            if not match or not value.strip():
                continue
            if not re.fullmatch(r'[0-9]{1,6}', value.strip()):
                raise ValueError('Units must be whole numbers.')
            counts.setdefault(int(match[1]), {})[int(match[2])] = int(value)
        with transaction.atomic():
            submissions.claim(request)      # rolls back with the receipt if it fails
            done = receive(order, counts, build_product_label)
            _log_received(request, order, done)
    except submissions.AlreadySubmitted:
        messages.info(request, 'That delivery was already recorded - it was not added again.')
        return here
    except ValueError as e:
        messages.error(request, f'Order #{order.id} not received. {e}')
        return here
    return _say_received(request, order, done)


def _log_received(request, order, done):
    inbound_log.record(request.user, 'received', order, f"{done['units']} in stock, {done['left']} still to come")


def _say_received(request, order, done):
    from .models import RestockRequest
    asked = (RestockRequest.objects.filter(product__in=done['products'], notified_at__isnull=True)
             .values('product').distinct().count())
    units = f"{done['units']} unit{'' if done['units'] == 1 else 's'}"
    text = (f"Order #{order.id}: {units} in stock, {done['left']} still to come." if done['left']
            else f"Order #{order.id} received. {units} added to stock.")
    if asked:
        text += f' Customers asked for {asked} of them: tell them on Restock requests.'
    messages.success(request, text)
    return redirect('inbound_receive', order_id=order.id) if done['left'] else redirect('inbound')


def _close_rest(request, order):
    from .services.inbound_receipt import close_rest
    try:
        with transaction.atomic():
            done = close_rest(order)
            inbound_log.record(request.user, 'closed', order,
                               f"{done['units']} unit(s) not coming, €{done['amount']:.2f} off the bill")
    except ValueError as e:
        messages.error(request, f'Order #{order.id} not closed. {e}')
        return redirect('inbound_receive', order_id=order.id)
    text = f"Order #{order.id} closed. {done['units']} unit(s) cancelled, €{done['amount']:.2f} off the bill."
    if has_admin_access(request.user):
        fresh = InboundOrder.objects.get(pk=order.pk)
        over = finance.order_paid(fresh) - finance.order_due(fresh)
        if over >= finance.ROUNDING:
            text += f' €{over:.2f} was paid too much.'
    messages.success(request, text)
    return redirect('inbound')


@login_required
@manager_required
def inbound_pending_edit_view(request, order_id):
    """What was ordered, at what price, for which shop and how it is paid. The
    form is sent to ``inbound_receive``."""
    from .services.inbound_receipt import arrived_by_line, progress
    from .services.store_stock import active_stores
    order, response = _pending_order(request, order_id)
    if response is not None:
        return response
    locked = bool(order.items.all())
    all_shops = active_stores()
    shops = all_shops if len(all_shops) > 1 else []
    formset = InboundPendingFormSet(instance=order, prefix='lines', form_kwargs={'locked': locked})
    arrived = arrived_by_line(order)
    lines = []
    for line_form in formset.forms:
        item = line_form.instance
        item.image_url = get_product_image_url(item.product)
        item.display_name = build_product_label(item.product)
        saved = item.allocation or {}
        lines.append({'form': line_form, 'item': item, 'arrived': arrived.get(item.pk, 0),
                      'ship_unit': item.shipping_share / (item.shipping_units or item.quantity),
                      'alloc': [{'store': s, 'short': s.name.split()[0], 'value': saved.get(str(s.id), '')}
                                for s in shops]})
    can_pay = has_admin_access(request.user)
    return render(request, 'stock/inbound_pending_edit.html', {
        'order': order,
        'locked': locked,
        'progress': progress(order),
        'arrived_cost': finance.order_due(order) - finance.order_coming(order),
        'form': InboundReceiveForm(instance=order, locked=locked),
        'formset': formset,
        'lines': lines,
        'alloc_stores': shops,
        'iva_rate': current_iva_rate(),
        'can_pay': can_pay,
        'pay': finance.terms_form(order) if can_pay else None,
        'pay_term': finance.BusinessSettings.current().supplier_term_days,
        'pay_shops': all_shops,
        'pay_methods': PAID_METHODS,
        'today': timezone.localdate(),
    })


def _save_pending_order(request, order, action):
    from .services.inbound_receipt import finish, receive, refresh_total, shipping_carried
    from .services.store_stock import active_stores, clean_allocation, split_for_receipt
    locked = bool(order.items.all())        # part of it arrived: IVA and shipping are fixed
    if action == 'cancel':
        if locked:
            messages.error(request, f'Order #{order.id} cannot be cancelled: part of it has arrived. '
                                    f'Close it, or roll back the delivery first.')
            return redirect('inbound_receive', order_id=order.id)
        if order.payments.exists():
            messages.error(request, f'Order #{order.id} cannot be removed: ask an admin.')
            return redirect('inbound')
        deleted_id = order.id
        with transaction.atomic():
            summary = inbound_log.goods(order)
            order.delete()
            inbound_log.record(request.user, 'cancelled', ref=deleted_id, summary=summary)
        messages.success(request, f'Pending order #{deleted_id} cancelled.')
        return redirect('inbound')

    back = redirect('inbound_pending_edit', order_id=order.id)
    form = InboundReceiveForm(request.POST, request.FILES, instance=order, locked=locked)
    formset = InboundPendingFormSet(request.POST, instance=order, prefix='lines', form_kwargs={'locked': locked})
    if not (form.is_valid() and formset.is_valid()):
        messages.error(request, 'Please fix the highlighted fields.')
        return back
    terms = None
    if has_admin_access(request.user) and request.POST.get('pay_mode'):
        try:
            terms = finance.read_terms(request.POST, {s.id: s for s in active_stores()})
        except ValidationError as e:
            messages.error(request, f"Order #{order.id} not saved. {'; '.join(e.messages)}")
            return back
    done = None
    with transaction.atomic():
        order = form.save(commit=False)
        if not locked:
            order.iva_rate = current_iva_rate() if request.POST.get('add_iva') == '1' else Decimal('0.00')
        else:       # a line taken off takes the shipping it still carried with it
            gone = sum((shipping_carried(f.instance) for f in formset.deleted_forms), Decimal('0.00'))
            order.shipping = max(order.shipping - gone, Decimal('0.00'))
        order.save()
        formset.save()

        items = list(order.pending_items.select_related('product').all())
        if not items and not locked:
            if order.payments.exists():
                transaction.set_rollback(True)
                messages.error(request, f'Order #{order.id} cannot be removed: ask an admin.')
                return redirect('inbound')
            deleted_id = order.id
            order.delete()
            inbound_log.record(request.user, 'cancelled', ref=deleted_id, summary='No products left')
            messages.success(request, f'Pending order #{deleted_id} cancelled (no products left).')
            return redirect('inbound')
        if not items:
            finish(order)

        # The split between the shops, kept as typed; it must add up only
        # when the goods come in.
        shops = active_stores()
        split_error = ''
        for it in items:
            it.inbound_order = order
            raw = {str(s.id): request.POST.get(f'alloc-{it.pk}-{s.id}', '') for s in shops}
            try:
                it.allocation = {str(k): v for k, v in clean_allocation(raw, shops).items()}
            except ValueError as e:
                split_error = str(e)
                continue
            it.save(update_fields=['allocation'])
        refresh_total(order)
        if action == 'receive' and items:
            try:
                if split_error:
                    raise ValueError(split_error)
                counts = {it.pk: split_for_receipt(it.allocation, it.quantity, shops, build_product_label(it.product))
                          for it in items}
                done = receive(order, counts, build_product_label)
                _log_received(request, order, done)
            except ValueError as e:
                messages.error(request, f'Order #{order.id} not received. {e}')
                return back
        if not done:
            inbound_log.record(request.user, 'edited', order, inbound_log.goods(order))
        if terms:
            finance.apply_terms(order, terms, request.user)
    if done:
        return _say_received(request, order, done)
    if split_error:
        messages.error(request, split_error)
        return back
    messages.success(request, f'Order #{order.id} saved.')
    return redirect('inbound_receive', order_id=order.id) if items else redirect('inbound')


@login_required
@manager_required
@require_POST
def direct_stock_in_rollback(request):
    """Undo a stock-in made without a supplier (Orders -> Purchases)."""
    from django.utils.http import url_has_allowed_host_and_scheme
    from .services.inbound_rollback import roll_back_direct

    ids = [int(x) for x in (request.POST.get('ids') or '').split(',') if x.strip().isdigit()]
    ok, message = roll_back_direct(ids) if ids else (False, 'Nothing to roll back.')
    if ok:
        inbound_log.record(request.user, 'rolled_back', summary=message)
    (messages.success if ok else messages.error)(request, message)
    nxt = request.POST.get('next') or ''
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                               require_https=request.is_secure()):
        return redirect(nxt)
    return redirect(f"{reverse('sales_records')}?view=purchases")


@login_required
@manager_required
@require_POST
def inbound_order_rollback(request, order_id):
    """Undo a receipt confirmed by mistake, from the supplier's order list.

    Manager-only: this removes stock, and the person who mis-tapped Confirm is
    often the person who would tap Undo just as quickly.
    """
    from .services.inbound_rollback import roll_back_receipt

    order = get_object_or_404(InboundOrder, pk=order_id)
    ok, message = roll_back_receipt(order, request.user)
    if ok:
        inbound_log.record(request.user, 'rolled_back', order, inbound_log.goods(InboundOrder.objects.get(pk=order.pk)))
    (messages.success if ok else messages.error)(request, message)

    nxt = request.POST.get('next') or ''
    if nxt.startswith('/'):
        return redirect(nxt)
    if order.supplier_id:
        return redirect('supplier_detail', supplier_id=order.supplier_id)
    return redirect('inbound')


@login_required
@admin_required
@require_POST
def inbound_order_terms(request, order_id):
    """Change how an inbound order is paid, from its record page."""
    order = get_object_or_404(InboundOrder, pk=order_id)
    from .services.store_stock import active_stores
    try:
        terms = finance.read_terms(request.POST, {s.id: s for s in active_stores()})
        with transaction.atomic():
            finance.apply_terms(order, terms, request.user)
        messages.success(request, f'Payment saved on inbound #{order.id}.')
    except ValidationError as e:
        messages.error(request, '; '.join(e.messages))
    nxt = (request.POST.get('next') or '').strip()
    from django.utils.http import url_has_allowed_host_and_scheme
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return redirect(nxt)
    return redirect('inbound_order_edit', order_id=order.id)


@login_required
@manager_required
def inbound_order_edit_view(request, order_id):
    order = get_object_or_404(
        InboundOrder.objects.select_related('supplier').prefetch_related('items__product', 'items__product__images'),
        id=order_id,
    )
    pay_terms = finance.terms_form(order) if has_admin_access(request.user) else None
    next_url = request.GET.get('next', '').strip() or request.POST.get('next', '').strip() or reverse('sales_records')

    if request.method == 'POST':
        form = InboundOrderEditForm(request.POST, request.FILES, instance=order)
        formset = InboundPurchaseFormSet(request.POST, instance=order, prefix='lines')

        if form.is_valid() and formset.is_valid():
            recorded_at = normalize_recorded_at(form.cleaned_data['recorded_at'])
            # The goods keep the days they came in (several, for an order that
            # came in parts) unless the recorded time itself was changed.
            same_minute = lambda at: timezone.localtime(at).replace(second=0, microsecond=0)
            moved = same_minute(recorded_at) != same_minute(order.created_at)
            with transaction.atomic():
                order = form.save(commit=False)
                if moved:
                    order.created_at = recorded_at
                order.save()

                for line_form in formset.forms:
                    cleaned = getattr(line_form, 'cleaned_data', None)
                    if not cleaned:
                        continue

                    purchase = line_form.instance
                    sold_units = max((purchase.quantity or 0) - (purchase.remaining or 0), 0)

                    if cleaned.get('DELETE'):
                        purchase.delete()
                        continue

                    new_quantity = cleaned['quantity']
                    purchase.quantity = new_quantity
                    purchase.remaining = new_quantity - sold_units
                    purchase.cost_price = cleaned['cost_price']
                    purchase.supplier = order.supplier
                    if moved:
                        purchase.date = recorded_at
                    purchase.inbound_order = order
                    purchase.save()

                still_coming = order.pending_items.exists()
                if not order.items.exists() and not still_coming:
                    if order.payments.exists():
                        transaction.set_rollback(True)
                        messages.error(request, f'Order #{order.id} cannot be removed: ask an admin.')
                        return redirect(next_url)
                    deleted_order_id = order.id
                    order.delete()
                    inbound_log.record(request.user, 'deleted', ref=deleted_order_id, summary='No products left')
                    transaction.on_commit(rebuild_all_daily_summaries)
                    messages.success(request, f'Order #{deleted_order_id} deleted (no products left).')
                    return redirect(next_url)

                from .services.inbound_receipt import refresh_total
                order.save(update_fields=['supplier', 'invoice_no', 'invoice_date', 'note', 'created_at'])
                refresh_total(order)
                inbound_log.record(request.user, 'edited', order,
                                   inbound_log.goods(InboundOrder.objects.get(pk=order.pk)))
                transaction.on_commit(rebuild_all_daily_summaries)

            messages.success(request, f'Order #{order.id} updated.')
            return redirect(next_url)

        messages.error(request, 'Please fix the highlighted fields.')
    else:
        form = InboundOrderEditForm(instance=order)
        formset = InboundPurchaseFormSet(instance=order, prefix='lines')

    annotate_inbound_formset_runtime(formset)
    line_summary = []
    for line_form in formset.forms:
        purchase = line_form.instance
        purchase.image_url = get_product_image_url(purchase.product)
        purchase.display_name = build_product_label(purchase.product)
        line_summary.append(purchase)

    return render(request, 'stock/inbound_order_edit.html', {
        'pay': pay_terms,
        'bill': finance.bill(order) if pay_terms else None,
        'units_coming': sum(i.quantity for i in order.pending_items.all()),
        'pay_shops': finance.active_shops() if pay_terms else [],
        'pay_methods': PAID_METHODS,
        'pay_term': finance.BusinessSettings.current().supplier_term_days,
        'today': timezone.localdate(),
        'order': order,
        'form': form,
        'formset': formset,
        'next_url': next_url,
        'line_count': len(line_summary),
    })


@login_required
@manager_required
def direct_purchase_edit_view(request, purchase_id):
    purchase = get_object_or_404(
        Purchase.objects.select_related('product', 'supplier', 'inbound_order').prefetch_related('product__images'),
        id=purchase_id,
    )
    if purchase.inbound_order_id:
        next_url = request.GET.get('next', '').strip() or reverse('sales_records')
        return redirect(f"{reverse('inbound_order_edit', args=[purchase.inbound_order_id])}?{urlencode({'next': next_url})}")

    next_url = request.GET.get('next', '').strip() or request.POST.get('next', '').strip() or reverse('sales_records')
    sold_units = max((purchase.quantity or 0) - (purchase.remaining or 0), 0)

    if request.method == 'POST':
        if 'delete_purchase' in request.POST:
            if sold_units > 0:
                messages.error(request, "This purchase already has sold units and can't be deleted.")
            else:
                purchase_label = build_product_label(purchase.product)
                with transaction.atomic():
                    purchase.delete()
                    inbound_log.record(request.user, 'deleted', summary=f'Direct stock-in: {purchase_label}')
                    transaction.on_commit(rebuild_all_daily_summaries)
                messages.success(request, f'Purchase "{purchase_label}" deleted.')
                return redirect(next_url)

        form = DirectPurchaseEditForm(request.POST, instance=purchase)
        if form.is_valid():
            recorded_at = normalize_recorded_at(form.cleaned_data['recorded_at'])
            with transaction.atomic():
                purchase = form.save(commit=False)
                purchase.quantity = form.cleaned_data['quantity']
                purchase.remaining = purchase.quantity - sold_units
                purchase.date = recorded_at
                purchase.inbound_order = None
                purchase.save()
                transaction.on_commit(rebuild_all_daily_summaries)
            messages.success(request, f'Purchase "{build_product_label(purchase.product)}" updated.')
            return redirect(next_url)
        messages.error(request, 'Please fix the highlighted fields.')
    else:
        form = DirectPurchaseEditForm(instance=purchase)

    purchase.sold_units = sold_units
    purchase.image_url = get_product_image_url(purchase.product)
    purchase.display_name = build_product_label(purchase.product)

    return render(request, 'stock/direct_purchase_edit.html', {
        'purchase': purchase,
        'form': form,
        'next_url': next_url,
    })
