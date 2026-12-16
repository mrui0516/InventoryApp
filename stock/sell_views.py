"""Sell: the till, its drafts, quick import and what it looks up."""
import hashlib
import json
import logging
from collections import defaultdict
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache

from .models import Customer, PedidoDraft, Product, Sale, SaleOrder, SaleOrderPayment
from .permissions import has_manager_access
from .services import card_fees, order_charges, returns, submissions
from .services.product_display import _last_net
from .services.stock_ops import consume_for_sale
from .services.wholesale_discount import discount_applies
from .stores import resolve_active_store, store_for_new_sale
from .view_helpers import _lookup_scope

logger = logging.getLogger(__name__)


# 出库（一次订单多个产品 + 每行可选支付方式）
# 前端通过 items_json 提交：[{barcode, qty, price, payment}, ...]
# 可选 customer_id
# -----------------------------
def _sell_draft(request, raw_id):
    """The open Pedido draft of this store that Sell was asked to open."""
    raw_id = str(raw_id or '').strip()
    if not raw_id.isdigit() or not has_manager_access(request.user):
        return None
    store, is_all = resolve_active_store(request)
    if is_all or store is None:
        return None
    return (PedidoDraft.objects.select_related('customer')
            .filter(id=int(raw_id), store=store, status=PedidoDraft.OPEN).first())


def _sell_line_ctx(product, store=None):
    """A product as the Sell cart knows it - the fields check_barcode returns."""
    from .services.store_stock import till_stock
    shop_stock = till_stock(product, store)
    stock = shop_stock['stock']
    last_purchase = product.purchase_set.order_by('-date').first()
    image_url = ''
    for image in product.images.all():
        try:
            image_url = image.image.url
        except ValueError:
            image_url = ''
        break
    return {
        'barcode': product.barcode,
        'title': product.display_name,
        'brand': product.brand or '',
        'model': product.model or '',
        'pname': product.name,
        'spec': ' '.join(filter(None, [product.spec, product.color])),
        'stock': int(stock),
        'total': int(shop_stock['total']),
        'sampleHere': shop_stock['sample_here'],
        'shops': shop_stock['shops'],
        'retail': float(product.default_price) if product.default_price is not None else None,
        'wholesale': float(product.wholesale_price) if product.wholesale_price is not None else None,
        'lastCost': float(last_purchase.cost_price) if last_purchase else None,
        'lastNet': _last_net(last_purchase),
        'image_url': image_url,
    }


def _pedido_cart(draft):
    """A Pedido draft as a Sell cart: lines at the quoted prices with the
    quote's discount spread over them, and transport and fees as charges."""
    if draft is None:
        return None
    from .services.pedido_drafts import sell_payload
    ids = [line.get('product_id') for line in draft.lines or []]
    products = {p.id: p for p in Product.objects.filter(id__in=ids).prefetch_related('images')}
    payload = sell_payload(draft, products)
    customer = draft.customer
    return {
        'draft_id': draft.id,
        'customer': ({'id': customer.id, 'label': str(customer)}
                     if customer else None),
        'customer_name': draft.customer_name,
        'lines': [dict(_sell_line_ctx(line['product'], draft.store), qty=line['quantity'],
                       base=f"{line['unit_price']:.2f}", discount=f"{line['discount']:.2f}",
                       sample=bool(line.get('sample')))
                  for line in payload['lines']],
        'charges': [{'label': c['label'], 'amount': f"{c['amount']:.2f}"} for c in payload['charges']],
        'discount_total': f"{payload['discount_total']:.2f}",
    }


BUSY_NOT_RECORDED = 'The database was busy, so this sale was NOT recorded. Please enter it again.'


def _sell_exchange(request, raw_id):
    """The refund Sell was opened with (``?exchange=``), or None."""
    store, is_all = resolve_active_store(request)
    back = None if is_all else returns.open_exchange(raw_id, store)
    if back is None:
        return None
    customer = back.customer
    paid = back.payments.first()
    return {'id': back.pk, 'refund': str(returns.refund_of(back)), 'method': paid.get_method_display() if paid else '',
            'customer': {'id': customer.pk, 'label': customer.name} if customer else None}


def _sell_failed(request, exc):
    """A sale that raised. Its one-time token tells whether it was recorded
    after all: the claim commits with the sale, so a claimed token means the
    failure came after the commit (2026-11-22: the till said "Unexpected error:
    database is locked" for sales that were in the books)."""
    logger.warning('Sale at the till raised %s', type(exc).__name__, exc_info=exc)
    try:
        recorded = submissions.already_claimed(request)
    except Exception:
        recorded = False
    if recorded:
        messages.warning(request, 'The sale was recorded, but a step after it failed. Check it in Orders.')
        return redirect('outbound')
    if isinstance(exc, OperationalError):
        return _sell_error(request, BUSY_NOT_RECORDED)
    return _sell_error(request, 'Unexpected error: ' + str(exc))


def _sell_error(request, message):
    """Sell's error page; a sale from a Pedido draft comes back with its cart."""
    draft = _sell_draft(request, request.POST.get('pedido_draft_id'))
    return render(request, 'stock/outbound.html', {
        'error': message,
        'pedido_payload': _pedido_cart(draft),
        'exchange': _sell_exchange(request, request.POST.get('exchange_id')),
    })


@login_required
@never_cache        # a reopened phone browser loads it fresh, not an old copy
def outbound_view(request):
    # A sale must land on one concrete store. Managers viewing the "All stores"
    # aggregate have no unambiguous target, so block selling until they pick a
    # store (employees are always locked to their home store, never blocked).
    _store, store_is_all = resolve_active_store(request)
    if request.method != 'POST':
        draft = None if store_is_all else _sell_draft(request, request.GET.get('pedido'))
        return render(request, 'stock/outbound.html', {
            'outbound_blocked': store_is_all,
            'active_store_name': _store.name if _store else '',
            'pedido_payload': _pedido_cart(draft),
            'exchange': _sell_exchange(request, request.GET.get('exchange')),
        })

    if store_is_all:
        return render(request, 'stock/outbound.html', {
            'outbound_blocked': True,
            'error': 'Select a specific store before selling — you are viewing "All stores". '
                     'Switch to the store you are selling from, then try again.',
        })
    draft = _sell_draft(request, request.POST.get('pedido_draft_id'))

    items_json = request.POST.get('items_json', '[]')
    payments_json = request.POST.get('payments_json', '[]')
    customer_id = request.POST.get('customer_id') or None
    customer = Customer.objects.filter(id=customer_id).first() if customer_id else None

    # The same form posted again (refresh, a reopened browser resending, a
    # double tap) is recognised by its one-time token and not recorded twice.
    if submissions.already_claimed(request):
        messages.info(request, 'That sale was already recorded - it was not added again.')
        return redirect('outbound')
    # A page cached before tokens existed: the old short guard still applies.
    if not submissions.token_of(request):
        idem_raw = '|'.join([request.path, items_json, payments_json,
                             request.POST.get('charges_json') or '', str(customer_id or '')])
        idem_key = 'idem:' + hashlib.sha256(idem_raw.encode('utf-8', 'ignore')).hexdigest()
        if not cache.add(idem_key, 1, timeout=8):
            messages.info(request, 'That sale was already recorded - it was not added again.')
            return redirect('outbound')

    try:
        items = json.loads(items_json)
        assert isinstance(items, list) and len(items) > 0
    except Exception:
        return _sell_error(request, 'Cart is empty or invalid.')

    valid_methods = {'cash', 'card', 'mbway'}
    method_priority = {'cash': 0, 'card': 1, 'mbway': 2}

    # 先解析行项目并计算订单总额（price 已是折后单价）
    parsed_items = []
    order_revenue = Decimal('0.00')
    order_qty = 0
    line_payment_totals = defaultdict(Decimal)  # 旧格式（按行支付）回退用
    try:
        for row in items:
            barcode = str(row.get('barcode', '')).strip()
            try:
                qty = int(row.get('qty', 0))
                price = Decimal(str(row.get('price', 0)))
            except Exception:
                raise ValueError('Quantity/price must be numbers.')
            if not barcode or qty < 1 or price <= 0:
                raise ValueError('Invalid product line.')
            line_payment = str(row.get('payment', '')).strip()  # 旧格式可选
            # the shop's opened sample, sold at a price typed at the till
            sample = row.get('sample') in (True, 1, '1', 'true')
            parsed_items.append({'barcode': barcode, 'qty': qty, 'price': price, 'payment': line_payment,
                                 'sample': sample})
            line_total = price * qty
            order_revenue += line_total
            order_qty += qty
            if line_payment in valid_methods:
                line_payment_totals[line_payment] += line_total
    except ValueError as e:
        return _sell_error(request, str(e))

    # 解析订单级支付拆分（新格式）；缺省时回退到按行支付聚合（旧格式）
    try:
        raw_payments = json.loads(payments_json) if payments_json else []
    except Exception:
        raw_payments = []

    payment_totals = defaultdict(Decimal)
    if isinstance(raw_payments, list) and raw_payments:
        for entry in raw_payments:
            method = str(entry.get('method', '')).strip()
            try:
                amount = Decimal(str(entry.get('amount', 0)))
            except Exception:
                return _sell_error(request, 'Payment amount must be a number.')
            if method not in valid_methods or amount <= 0:
                continue
            payment_totals[method] += amount
    elif line_payment_totals:
        payment_totals = line_payment_totals  # 旧格式回退

    if not payment_totals:
        return _sell_error(request, 'Please choose at least one payment method.')

    # Shipping and fees are paid with the goods but are not sales lines.
    try:
        charges = order_charges.parse_charges(request.POST.get('charges_json'))
    except ValueError as e:
        return _sell_error(request, str(e))
    charge_sum = order_charges.charges_total(charges)

    paid_total = sum(payment_totals.values(), Decimal('0.00'))
    due = order_revenue + charge_sum
    if abs(paid_total - due) > Decimal('0.01'):
        return _sell_error(request, f'Payments (€{paid_total:.2f}) must add up to the total (€{due:.2f}).')

    # 主支付方式：金额最大者（并列时按 cash→card→mbway）
    primary_method = min(
        payment_totals.items(),
        key=lambda kv: (-kv[1], method_priority.get(kv[0], 9)),
    )[0]

    active_store = store_for_new_sale(request)
    exchanged = None
    try:
        with transaction.atomic():
            submissions.claim(request)      # rolls back with the sale if it fails
            order = SaleOrder.objects.create(customer=customer, store=active_store, created_by=request.user)

            for row in parsed_items:
                try:
                    product = Product.objects.get(barcode=row['barcode'])
                except Product.DoesNotExist:
                    raise ValueError(f"Product not found by barcode: {row['barcode']}")

                # Out of this shop; what it lacks comes from the other shop (a
                # transfer, owed at cost + markup). Units beyond full-price stock
                # are the shops' samples: sold, never refused, and written as
                # their own sample line (2026-11-26). Each part keeps its FIFO cost.
                line_method = row['payment'] if row['payment'] in valid_methods else primary_method
                for part in consume_for_sale(product, row['qty'], active_store, sample=row['sample'],
                                             user=request.user, sale_order=order):
                    Sale.objects.create(
                        order=order,
                        product=product,
                        customer=customer,
                        store=active_store,
                        quantity=part.quantity,
                        unit_price=row['price'],
                        cost_basis=part.cost_basis,
                        payment_method=line_method,
                        is_sample=part.is_sample,
                        date=timezone.now(),
                    )

            # 订单级支付拆分（权威记录）
            for method, amount in payment_totals.items():
                SaleOrderPayment.objects.create(order=order, method=method, amount=amount)
            order_charges.save_charges(order, charges)
            # The card terminal's cut, at today's rate, kept with the order.
            # Against a return, its refund is used up first.
            taken = payment_totals
            if request.POST.get('exchange_id'):
                back = returns.open_exchange(request.POST.get('exchange_id'), active_store)
                if back is None:
                    raise ValueError('That return was already exchanged. Open Sell again for a normal sale.')
                taken = returns.settle_exchange(back, order, payment_totals)
                exchanged = order_revenue + charge_sum - returns.refund_of(back)
            card_fees.record(order, taken)

            # The quote is now a sale; it leaves the Pedido drafts list. The
            # status is checked in the update itself, so the same draft sold
            # twice at once rolls the second sale back instead of doubling it.
            if draft is not None:
                sold = PedidoDraft.objects.filter(id=draft.id, status=PedidoDraft.OPEN).update(
                    status=PedidoDraft.SOLD, sale_order=order, updated_at=timezone.now())
                if not sold:
                    raise ValueError(f'Pedido draft #{draft.id} was already sold.')
                from .services.wholesale_orders import complete_from_sale
                complete_from_sale(draft, order)

    except submissions.AlreadySubmitted:
        messages.info(request, 'That sale was already recorded - it was not added again.')
        return redirect('outbound')
    except ValidationError as e:
        return _sell_error(request, '; '.join(e.messages))
    except ValueError as e:
        return _sell_error(request, str(e))
    except Exception as e:
        return _sell_failed(request, e)

    pay_summary = ', '.join(
        f'{label} €{payment_totals[code]:.2f}'
        for code, label in (('cash', 'Cash'), ('card', 'Card'), ('mbway', 'MBWay'))
        if payment_totals.get(code)
    )
    charge_note = f' + €{charge_sum:.2f} shipping/fees' if charge_sum else ''
    draft_note = f' Pedido draft #{draft.id} marked sold.' if draft is not None else ''
    exchange_note = ''
    if exchanged is not None:
        exchange_note = f' Exchange: give back €{-exchanged:.2f}.' if exchanged < 0 else f' Exchange: take €{exchanged:.2f}.'
    # Redirect, so a refresh shows the page again instead of resending the sale.
    messages.success(request, f'Sale completed. {order_qty} item(s), €{order_revenue:.2f}{charge_note} ({pay_summary}).{draft_note}{exchange_note}')
    return redirect('outbound')


@login_required
def check_barcode(request):
    barcode = request.GET.get('barcode', '').strip()
    try:
        qs = _lookup_scope(
            request,
            Product.objects.select_related('brand_master', 'series_master').prefetch_related('images'))
        product = qs.get(barcode=barcode)
        # The till sells full-price units of both shops (each keeps its
        # sample) and the sample of its own; inbound only needs the total.
        from .services.store_stock import till_stock
        active, _is_all = resolve_active_store(request)
        shop_stock = till_stock(product, None if request.GET.get('scope') == 'stock' else active)
        stock = shop_stock['stock']
        # 最近一次进价
        last_purchase = product.purchase_set.order_by('-date').first()
        last_cost = last_purchase.cost_price if last_purchase else None
        image_url = ''
        for image in product.images.all():
            try:
                image_url = image.image.url
            except ValueError:
                image_url = ''
            break
        display_name = product.display_name

        return JsonResponse({
            'exists': True,
            'name': display_name,
            'display_name': display_name,
            'brand': product.brand,
            'model': product.model or '',
            'product_name': product.name,
            'spec': product.spec or '',
            'color': product.color or '',
            'stock': int(stock),
            'total': int(shop_stock['total']),
            'sample_here': shop_stock['sample_here'],
            'shops': shop_stock['shops'],
            'last_cost': float(last_cost) if last_cost is not None else None,
            'last_net_cost': _last_net(last_purchase),
            'retail_price': float(product.default_price) if product.default_price is not None else None,
            'wholesale_price': float(product.wholesale_price) if product.wholesale_price is not None else None,
            'image_url': image_url,
        })
    except Product.DoesNotExist:
        return JsonResponse({'exists': False})


@login_required
def quick_import(request):
    """Quick import for Inbound, Sell and Pedido: read pasted text or a PDF.

    POST ``text`` or ``file`` (+ ``mode``) -> the lines read, each with the
    product it matched (by EAN, else by name) and up to three guesses.
    GET ``?product=<id>`` -> one product in the same shape, for a line the
    person matched by hand. Nothing is saved here: the page shows the lines
    for confirmation, then fills its own form.
    """
    from .services import quick_import as qi
    mode = (request.POST.get('mode') or request.GET.get('mode') or 'sell').strip()
    if mode not in ('inbound', 'sell', 'pedido'):
        mode = 'sell'
    if mode != 'sell' and not has_manager_access(request.user):
        return JsonResponse({'error': 'Not allowed.'}, status=403)

    if request.method == 'GET':
        raw = (request.GET.get('product') or '').strip()
        product = Product.objects.filter(id=int(raw)).first() if raw.isdigit() else None
        if product is None:
            return JsonResponse({'error': 'Product not found.'}, status=404)
        return JsonResponse({'product': _quick_import_product(product)})

    if request.method != 'POST':
        return JsonResponse({'error': 'POST text or a PDF.'}, status=405)
    try:
        upload = request.FILES.get('file')
        if upload is not None:
            if not (upload.name or '').lower().endswith('.pdf'):
                raise qi.QuickImportError('Only PDF files can be read - or paste the text.')
            text = qi.pdf_text(upload)
        else:
            text = request.POST.get('text') or ''
        if not text.strip():
            raise qi.QuickImportError('Paste the lines or choose a PDF first.')
        rows = qi.match_products(qi.parse_text(text))
    except qi.QuickImportError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    if not rows:
        return JsonResponse({'error': 'No product lines found in this text.'}, status=400)

    def money(v):
        return f'{v:.2f}' if v is not None else None

    return JsonResponse({'rows': [{
        'ean': row['ean'] or '',
        'name': row['name'],
        'qty': row['qty'],
        'qty_read': row['qty_read'],
        'unit_price': money(row['unit_price']),
        'total': money(row['total']),
        'check': row['check'],
        'match': row['match'],
        'product': _quick_import_product(row['product']) if row['product'] else None,
        'candidates': [{'id': p.id, 'title': p.display_name, 'barcode': p.barcode}
                       for p in row['candidates']],
    } for row in rows]})


def _quick_import_product(product):
    """Everything any of the three pages needs to add the product as a line."""
    from .pedido_views import _availability_label, _on_order_ids, pick_fields
    ctx = _sell_line_ctx(product)
    ctx.update({
        'id': product.id,
        'display_name': product.display_name,
        'wholesale_price': ctx['wholesale'],
        'discount_ok': discount_applies(product),
        'availability': _availability_label(product, _on_order_ids()),
        **pick_fields(product),
    })
    return ctx


@login_required
def customer_last_prices(request):
    """What a customer last paid for each product they have bought.

    Sell and Pedido load this once a customer is picked, and a product added
    after that starts at this price instead of retail or wholesale. Keyed by
    product id, with the barcode alongside because Sell works by barcode.
    """
    from .services.order_charges import last_prices
    raw = (request.GET.get('customer') or '').strip()
    if not raw.isdigit():
        return JsonResponse({'results': []})
    found = last_prices(int(raw))
    barcodes = dict(Product.all_objects.filter(id__in=found.keys())
                    .values_list('id', 'barcode'))
    results = [{'product_id': product_id,
                'barcode': barcodes.get(product_id) or '',
                'price': f"{info['price']:.2f}",
                'date': timezone.localtime(info['date']).strftime('%d/%m/%Y') if info['date'] else ''}
               for product_id, info in found.items()]
    return JsonResponse({'results': results})
