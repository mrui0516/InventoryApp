"""The Orders page for managers: Sales | Purchases | Analysis over one date range.

Employees keep their own single-day page (dashboard_views._employee_sales_day_view).

Top to bottom the page has five layers and nothing else: the title and store,
the view switch, one query bar, one summary line, the records. A few decisions
are worth knowing before changing it:

* A search returns whole orders. It used to filter the sale lines first and
  rebuild orders from what was left, so an order holding A (EUR 10) and
  B (EUR 20) listed as EUR 10 when searched for A - and printed as EUR 30.
  Now an order matches or it does not, it always carries its full total, and
  the lines that made it match are marked.
* Payments are counted the way the Today page counts them - from the
  order-level SaleOrderPayment split, so a line paid card + cash shows as
  both - so Cash / Card / MBWay here reconcile against Today.
* Sales follow the active store. Purchases do not: stock is shared between
  the shops, and the Purchases view says so rather than letting a shop's
  purchase total be read as its own spending.
* List or calendar is an explicit choice. It used to be decided by whether
  the URL carried dates, so "This month" and the default page landed in two
  different layouts.
* Profit here is revenue minus the FIFO cost of the goods sold - gross
  profit. Part of the page used to call the same number "Net Profit".
"""
import copy
from calendar import Calendar, monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone

from .models import InboundOrder, PrintProfile, Purchase, Sale, SaleOrder, Store
from .permissions import (has_admin_access, has_manager_access,
                          has_order_reconciliation_access,
                          has_sales_sensitive_access, manager_required)
from .services import finance
from .services.store_stock import merge_batches
from .services.inbound_rollback import can_roll_back, last_delivery
from .services.dashboard import (build_yearly_sales_overview,
                                 order_tender_amounts, resolve_year)
from .services.profit import sale_profit_map_for_sale_ids
from .stores import resolve_active_store, scope_sales_by_store
from .services.product_display import build_product_label, get_product_image_url

PAGE_SIZE = 40
VIEWS = ('sales', 'purchases', 'analysis')
LAYOUTS = ('list', 'calendar')
DEFAULT_DAYS = 7          # the page opens on the last seven days, today included
PAYMENT_LABELS = dict(Sale.PAYMENT_METHOD_CHOICES)
ZERO = Decimal('0.00')


# ---------------------------------------------------------------- parameters
def _parse_date(raw):
    try:
        return datetime.strptime((raw or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def resolve_params(get, today):
    """Read the querystring into one settled set of choices.

    Three older link shapes still arrive from other pages and keep working:
    ``?start_date&end_date`` (a range), ``?month=YYYY-MM`` (that month's
    calendar) and ``?view=year`` (the yearly overview, now under Analysis).
    """
    view = (get.get('view') or '').strip().lower()
    if view == 'year':
        view = 'analysis'
    if view not in VIEWS:
        view = 'sales'

    start = _parse_date(get.get('start_date'))
    end = _parse_date(get.get('end_date'))
    month_raw = (get.get('month') or '').strip()

    layout = (get.get('layout') or '').strip().lower()
    if layout not in LAYOUTS:
        layout = 'calendar' if (month_raw and not start and not end) else 'list'
    if view != 'sales':
        layout = 'list'

    if layout == 'calendar':
        anchor = end or start or today
        year, month = anchor.year, anchor.month
        if month_raw:
            try:
                year, month = (int(part) for part in month_raw.split('-')[:2])
                date(year, month, 1)
            except (ValueError, TypeError):
                year, month = anchor.year, anchor.month
        start = date(year, month, 1)
        end = date(year, month, monthrange(year, month)[1])
    else:
        if not start and not end:
            end = today
            start = today - timedelta(days=DEFAULT_DAYS - 1)
        start = start or end
        end = end or start
        if start > end:
            start, end = end, start

    payment = (get.get('payment') or '').strip().lower()
    if payment not in PAYMENT_LABELS:
        payment = ''
    from .services.dashboard import normalise_channel
    try:
        page = max(int(get.get('page') or 1), 1)
    except (TypeError, ValueError):
        page = 1

    return {
        'view': view,
        'layout': layout,
        'start': start,
        'end': end,
        # product_q is the old name of the search box; links built with it
        # still search.
        'q': (get.get('q') or get.get('product_q') or '').strip()[:80],
        'payment': payment,
        # Retail / Revenda (wholesale) by the customer's type; '' = both
        'ch': normalise_channel(get.get('ch')),
        # Purchases by the day the goods arrived (default) or were ordered
        # (recorded); 'paid' stays the URL value so old links still work.
        'pdate': 'paid' if (get.get('pdate') or '').strip().lower() == 'paid' else 'received',
        # Unpaid: every order still owing, whatever the dates (admins, 2026-11-27)
        'pay': 'unpaid' if (get.get('pay') or '').strip().lower() == 'unpaid' else '',
        'page': page,
        'year_raw': get.get('year'),
    }


def page_url(params, **changes):
    """The Orders URL for these choices with some of them changed.

    Values set to None are dropped, so a link carries only what is in force.
    """
    merged = {
        'view': params['view'],
        'layout': params['layout'] if params['view'] == 'sales' else None,
        'start_date': params['start'].isoformat(),
        'end_date': params['end'].isoformat(),
        'q': params['q'] or None,
        'payment': params['payment'] or None,
        'ch': params['ch'] or None,
        'pdate': 'paid' if params.get('pdate') == 'paid' and params['view'] == 'purchases' else None,
        'pay': 'unpaid' if params.get('pay') == 'unpaid' and params['view'] == 'purchases' else None,
    }
    if merged['layout'] == 'list':
        merged['layout'] = None
    if merged['view'] == 'sales':
        merged['view'] = None
    merged.update(changes)
    clean = [(key, value) for key, value in merged.items()
             if value not in (None, '')]
    base = reverse('sales_records')
    return f"{base}?{urlencode(clean)}" if clean else base


def range_text(start, end):
    """``16 Dec 2026``, ``1 – 16 Dec 2026``, ``16 Nov – 16 Dec 2026``."""
    last = f'{end.day} {end:%b %Y}'
    if start == end:
        return last
    first = f'{start.day}'
    if start.year != end.year:
        first += f' {start:%b %Y}'
    elif start.month != end.month:
        first += f' {start:%b}'
    return f'{first} – {last}'


# ---------------------------------------------------------------- sales
def _pay_display(pay):
    return [
        {'code': method, 'label': PAYMENT_LABELS.get(method, (method or 'Other').title()),
         'amount': amount}
        for method, amount in sorted(pay.items(), key=lambda kv: (-kv[1], kv[0] or ''))
        if method and amount
    ]


def load_orders(start, end, *, active_store, store_is_all, show_profit):
    """Every order in the range, whole, newest first."""
    lines = list(scope_sales_by_store(
        Sale.objects
        .annotate(business_at=Coalesce('order__created_at', 'date'))
        .filter(Q(order__created_at__date__gte=start, order__created_at__date__lte=end)
                | Q(order__isnull=True, date__date__gte=start, date__date__lte=end))
        .select_related('order__customer', 'order__store', 'order__created_by', 'product', 'customer')
        .prefetch_related('product__images', 'order__payments', 'order__charges', 'order__returns')
        .order_by('-business_at', '-order_id', '-id'),
        active_store, store_is_all))
    profit_map = (sale_profit_map_for_sale_ids([line.id for line in lines])
                  if show_profit and lines else {})

    orders = {}
    for line in lines:
        order = line.order
        key = str(order.id) if order else f'legacy-{line.id}'
        row = orders.get(key)
        if row is None:
            customer = order.customer if (order and order.customer_id) else line.customer
            created = timezone.localtime(order.created_at if order else (line.business_at or line.date))
            row = orders[key] = {
                'key': key,
                'order': order,
                'order_id': order.id if order else None,
                'detail_url': reverse('sale_order_detail', args=[order.id]) if order else '',
                'correct_url': (reverse('sale_order_correction_edit', args=[order.id])
                                if order else ''),
                'customer': customer,
                'customer_name': customer.name if customer else 'Walk-in',
                'customer_url': reverse('customer_detail', args=[customer.id]) if customer else '',
                # wholesale or retail, by the customer's type; walk-ins are retail
                'kind': 'revenda' if (customer and customer.kind == 'revenda') else 'retail',
                'store_name': order.store.name if (order and order.store_id) else '',
                'sold_by': ((order.created_by.get_full_name() or order.created_by.username)
                            if order and order.created_by_id else ''),
                'is_return': bool(order and order.is_return),
                'return_of': order.return_of_id if order else None,
                'created_at': created,
                'day': created.date(),
                'items': [],
                'qty': 0,
                'amount': ZERO,
                'profit': ZERO,
                'matched_items': [],
            }
        line.display_name = build_product_label(line.product)
        line.line_total = (line.unit_price or ZERO) * line.quantity
        line.payment_label = PAYMENT_LABELS.get(line.payment_method,
                                                (line.payment_method or 'Other').title())
        line.image_url = get_product_image_url(line.product)
        line.line_profit = (profit_map.get(line.id, {}).get('profit', ZERO)
                            if show_profit else ZERO)
        line.is_match = False
        row['items'].append(line)
        row['qty'] += line.quantity
        row['amount'] += line.line_total
        row['profit'] += line.line_profit

    result = []
    for row in orders.values():
        row['items'].sort(key=lambda item: (item.display_name.lower(), item.id))
        if row['order'] is not None:
            pay = order_tender_amounts(row['order'], row['amount'], row['items'])
        else:
            pay = defaultdict(Decimal)
            for item in row['items']:
                pay[item.payment_method] += item.line_total
        # Shipping and fees: in the money taken (pay), never in the sales amount.
        row['charges_list'] = list(row['order'].charges.all()) if row['order'] is not None else []
        row['charges'] = sum((c.amount for c in row['charges_list']), ZERO)
        row['order_total'] = row['amount'] + row['charges']
        row['pay'] = {method: amount for method, amount in pay.items() if method}
        row['pay_display'] = _pay_display(row['pay'])
        row['pay_summary'] = ' + '.join(p['label'] for p in row['pay_display']) or '-'
        result.append(row)
    result.sort(key=lambda row: (row['created_at'], row['order_id'] or 0), reverse=True)
    return result


def _fold(text):
    return (text or '').casefold()


def search_orders(orders, q):
    """Whole orders matching ``q``: an order number, a customer, or a product.

    The lines that matched a product search are marked, so the list can say
    why an order is there; the order's total is never touched.
    """
    if not q:
        return orders
    needle = _fold(q).lstrip('#').strip()
    if not needle:
        return orders
    as_number = needle.isdigit()
    found = []
    for row in orders:
        hit = as_number and row['order_id'] is not None and str(row['order_id']) == needle
        customer = row['customer']
        if customer and any(needle in _fold(value) for value in
                            (customer.name, customer.nif, customer.phone)):
            hit = True
        for item in row['items']:
            product = item.product
            fields = ((product.name, product.brand, product.model, product.barcode,
                       item.display_name) if product else (item.display_name,))
            if any(needle in _fold(value) for value in fields):
                item.is_match = True
                hit = True
        if hit:
            row['matched_items'] = [item for item in row['items'] if item.is_match]
            found.append(row)
    return found


def filter_payment(orders, payment):
    if not payment:
        return orders
    return [row for row in orders if row['pay'].get(payment, ZERO)]


def filter_channel(orders, channel):
    """Retail or Revenda orders only (``''`` = both)."""
    if not channel:
        return orders
    return [row for row in orders if row['kind'] == channel]


def summarize(orders):
    amount = sum((row['amount'] for row in orders), ZERO)
    count = sum(not row['is_return'] for row in orders)
    pay = defaultdict(Decimal)
    for row in orders:
        for method, value in row['pay'].items():
            pay[method] += value
    profit = sum((row['profit'] for row in orders), ZERO)
    pay_display = _pay_display(pay)
    # The money taken includes shipping and fees, so shares are of that, not
    # of the goods-only sales figure (they would add up past 100%).
    taken = sum(pay.values(), ZERO)
    for p in pay_display:
        # Whole-number share for the payment bar; widths only, not a figure.
        p['share'] = round(float(p['amount']) / float(taken) * 100, 1) if taken > 0 and p['amount'] > 0 else 0
    return {
        'charges': sum((row.get('charges', ZERO) for row in orders), ZERO),
        'amount': amount,
        'orders': count,
        'qty': sum(row['qty'] for row in orders),
        'avg': (amount / count) if count else ZERO,
        'profit': profit,
        'margin': round(float(profit) / float(amount) * 100) if amount else 0,
        'pay_display': pay_display,
        'pay': dict(pay),
    }


def day_totals(orders):
    totals = defaultdict(lambda: {'orders': 0, 'qty': 0, 'amount': ZERO})
    for row in orders:
        bucket = totals[row['day']]
        bucket['orders'] += not row['is_return']
        bucket['qty'] += row['qty']
        bucket['amount'] += row['amount']
    return totals


def paginate(orders, page):
    """One page of rows, each knowing whether it opens a new day.

    The day heading is decided against the row before it - including the last
    row of the previous page - so "load more" never repeats a heading.
    """
    pages = max((len(orders) + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = min(page, pages)
    first = (page - 1) * PAGE_SIZE
    rows = orders[first:first + PAGE_SIZE]
    previous_day = orders[first - 1]['day'] if first > 0 else None
    for row in rows:
        row['opens_day'] = row['day'] != previous_day
        previous_day = row['day']
    remaining = max(len(orders) - (first + len(rows)), 0)
    return rows, page, remaining


def order_elsewhere(q, start, end, active_store, store_is_all):
    """An order number typed in but outside the date range - say where it is.

    Searching "#1234" with the default last-seven-days would otherwise answer
    "nothing found" for an order that plainly exists.
    """
    needle = (q or '').lstrip('#').strip()
    if not needle.isdigit():
        return None
    order = scope_sales_by_store(SaleOrder.objects.filter(id=int(needle)),
                                 active_store, store_is_all).first()
    if order is None:
        return None
    day = timezone.localtime(order.created_at).date()
    if start <= day <= end:
        return None
    return {'id': order.id, 'day': day}


def month_calendar(orders, year, month, today, params):
    by_day = day_totals(orders)
    weeks = []
    for week in Calendar(firstweekday=0).monthdatescalendar(year, month):
        cells = []
        for cell_day in week:
            bucket = by_day.get(cell_day)
            cells.append({
                'day': cell_day.day,
                'in_month': cell_day.month == month,
                'is_today': cell_day == today,
                'orders': bucket['orders'] if bucket else 0,
                'amount': bucket['amount'] if bucket else ZERO,
                # a day opens as the list for that day
                'url': page_url(params, layout=None, start_date=cell_day.isoformat(),
                                end_date=cell_day.isoformat()),
            })
        weeks.append(cells)
    return weeks


# ---------------------------------------------------------------- purchases
def _annotate_purchase_items(items):
    items = list(items)
    for item in items:
        item.display_name = build_product_label(item.product)
        item.line_total = (item.cost_price or ZERO) * item.quantity
        item.image_url = get_product_image_url(item.product)
        item.is_match = False
    return items


def _direct_edit_links(items, next_url):
    """A direct purchase's "Adjust" link edits one batch: a merged line gets
    one link per shop's batch instead."""
    for item in items:
        urls = [f"{reverse('direct_purchase_edit', args=[b.id])}?{urlencode({'next': next_url})}"
                for b in item.parts]
        item.edit_url = urls[0] if len(urls) == 1 else ''
        item.edit_links = [] if len(urls) == 1 else [
            {'label': shop['label'], 'url': f"{reverse('direct_purchase_edit', args=[b.id])}?{urlencode({'next': next_url})}"}
            for shop in (item.shops or [{'label': 'batch', 'batches': item.parts}]) for b in shop['batches']]


def _scope_to_shop(items, store):
    """A shop's part of a delivery: each line cut to what that shop received."""
    kept = []
    for item in items:
        qty = item.by_shop.get(store.id, 0)
        if qty:
            item.quantity, item.shops = qty, []
            item.parts = [b for b in item.parts if b.received_store_id == store.id]
            kept.append(item)
    return kept


def _shop_totals(items, shop_names, stores=None):
    """``[{label, qty, cost}]`` - what each active shop received of these lines
    (one that received nothing too, so every record names each shop)."""
    from .services.store_stock import active_stores
    out = {s.id: {'label': s.name.split()[0], 'qty': 0, 'cost': ZERO}
           for s in (active_stores() if stores is None else stores)}
    if len(out) < 2:
        return []
    for item in items:
        for shop_id, qty in item.by_shop.items():
            row = out.setdefault(shop_id, {'label': (shop_names.get(shop_id) or 'No shop').split()[0],
                                           'qty': 0, 'cost': ZERO})
            row['qty'] += qty
            row['cost'] += (item.cost_price or ZERO) * qty
    return list(out.values())


def _pending_lines(order, store):
    """An order still on the way: its lines as they were ordered, each shop's
    part from the split saved on the line (none yet: all shops only)."""
    lines = []
    for item in map(copy.copy, order.pending_items.all()):       # the bill is worked out from the originals
        by_shop = {int(k): v for k, v in (item.allocation or {}).items() if str(k).isdigit() and v}
        if store is not None:
            if not by_shop.get(store.id):
                continue
            item.quantity, by_shop = by_shop[store.id], {store.id: by_shop[store.id]}
        item.cost_price = item.unit_cost    # for this list: what it comes to with IVA and shipping
        item.by_shop, item.shops, item.parts, item.coming = by_shop, [], [], True
        item.supplier, item.supplier_id = order.supplier, order.supplier_id
        item.edit_url, item.edit_links = '', []
        lines.append(item)
    return lines


def _owing_order_ids(cut_off, store=None):
    """Ids of the tracked orders (recorded from ``cut_off`` on, or paid
    something) that still owe the supplier, or whose part for ``store`` does:
    three queries, however many orders."""
    tracked = Q(payments__isnull=False)
    if cut_off:
        tracked |= Q(created_at__date__gte=cut_off)
    orders = (InboundOrder.objects.filter(tracked).distinct()
              .prefetch_related('items', 'pending_items', 'payments'))
    return [order.id for order in orders if finance.owes(order, store)]


def load_purchases(start, end, q, next_url, store=None, by='received', with_payments=False, unpaid_only=False):
    """Inbound orders and direct purchases in the range, newest first.

    ``by='received'``: an order counts on the day its goods came in (its
    batches' date, as Today counts them). ``by='paid'`` (labelled "Ordered"):
    on the day it was recorded, orders still on the way included (``pending``).
    Each group carries both dates (``ordered_on``, ``received_on``).

    The recorded day is not a payment: since orders can be paid later
    (2026-11-06) it was wrongly shown as "paid" (fixed 2026-11-27). With
    ``with_payments`` (admins) a tracked order carries ``pay_state`` - 'paid'
    with ``last_paid_on``, or 'unpaid' with its next due day. ``unpaid_only``:
    every order still owing, whatever the dates, soonest due first. Each shop
    pays its own part (2026-12-16): with ``store`` the state, the due day and
    the money (``order_paid``, ``order_owing``) are that shop's; without, the
    order's, and ``owing_shops`` says who still owes what.

    Each product shows once per delivery (merge_batches, by the shop it was
    delivered to). With ``store``: only what that shop received, at its own
    quantities and cost. Without: everything, with each shop's part
    (``shops``: quantity and cost) on every line and delivery.
    """
    from .models import BusinessSettings, Store
    from .services.store_stock import active_stores
    # the shops are read once, not for every delivery
    shop_names = dict(Store.objects.values_list("id", "name"))
    shops_now = active_stores()
    labels = {shop_id: name.split()[0] for shop_id, name in shop_names.items()}

    def lines_of(batches):
        items = merge_batches(batches, by='received', stores=shops_now, names=shop_names)
        return _scope_to_shop(items, store) if store is not None else items

    groups = []
    cut_off = BusinessSettings.get().payables_from if with_payments else None
    inbound = (InboundOrder.objects
               .select_related('supplier')
               .prefetch_related('items__product', 'items__product__images',
                                 'items__supplier', 'pending_items__product__images', 'payments')
               .order_by('-created_at'))
    if unpaid_only:
        # every order, whatever its dates: the owing ones are found first from
        # their payments and costs alone, so no paid order has its lines built
        inbound = inbound.filter(pk__in=_owing_order_ids(cut_off, store))
    elif by == 'paid':
        inbound = inbound.filter(created_at__date__gte=start, created_at__date__lte=end)
    else:
        inbound = inbound.filter(items__date__date__gte=start, items__date__date__lte=end).distinct()
    for order in inbound:
        batches = list(order.items.all())
        pending = not batches and order.status == 'pending_receipt'
        whole = by == 'paid' or unpaid_only
        if pending and not whole:
            continue
        # By the day received, an order that came in parts shows the part that
        # came in these days; as ordered, all of it, what is still coming too.
        came = batches if whole else [b for b in batches if start <= timezone.localtime(b.date).date() <= end]
        coming = _pending_lines(order, store) if order.status == 'pending_receipt' else []
        items = _annotate_purchase_items(lines_of(came) + (coming if whole else []))
        if not items:
            continue
        supplier = order.supplier or next((i.supplier for i in items if i.supplier_id), None)
        rollback_ok, rollback_reason = can_roll_back(order, batches) if batches else (False, '')
        pay_state = last_paid_on = None
        bill = {}
        if with_payments and (cut_off and order.created_at.date() >= cut_off or order.payments.exists()):
            bill, payments = finance.bill(order, labels=labels), list(order.payments.all())
            if store is not None:
                bill = finance.shop_bill(bill, store)
                # its own payments; another shop's only where that one paid for it
                payments = [p for p in payments if p.store_id == store.id] or (payments if bill['paid'] else [])
            pay_state = 'unpaid' if bill['unpaid'] else 'paid'
            last_paid_on = max((p.paid_on for p in payments), default=None)
        if unpaid_only and pay_state != 'unpaid':
            continue
        ordered = timezone.localtime(order.created_at)
        arrived = timezone.localtime(min(b.date for b in came)) if came else None
        last = last_delivery(batches)
        parts = max((b.delivery for b in batches), default=0)
        created = ordered if by == 'paid' or arrived is None else arrived
        groups.append({
            'pending': pending,
            'coming': sum(i.quantity for i in coming),
            'received_days': sorted({timezone.localtime(b.date).date() for b in came}),
            'iva_rate': order.iva_rate,
            'shipping': order.shipping,
            'invoice_url': reverse('inbound_invoice', args=[order.id]) if order.invoice_file else '',
            'pdf_url': reverse('inbound_order_pdf', args=[order.id]),
            'order_paid': bill.get('paid'),
            'order_owing': bill.get('owed'),
            'owing_shops': ([s for s in bill['shops'] if s['unpaid']]
                            if store is None and len(bill.get('shops', ())) > 1 else []),
            'next_due': bill.get('next_due'),
            'overdue': bill.get('overdue'),
            'pay_state': pay_state,
            'pay_url': (f"{reverse('finance_payment_panel', args=[order.id])}?{urlencode({'next': next_url})}"
                        if pay_state == 'unpaid' else ''),
            'last_paid_on': last_paid_on,
            'ordered_on': ordered.date(),
            'received_on': arrived.date() if arrived else None,
            'key': f'in-{order.id}',
            'ref': f'Inbound #{order.id}',
            'short_ref': f'#{order.id}',
            'invoice_no': order.invoice_no or '',
            'supplier_name': supplier.name if supplier else 'No supplier linked',
            'has_supplier': bool(supplier),
            'created_at': created,
            'day': created.date(),
            'items': items,
            'qty': sum(i.quantity for i in items),
            'cost': sum((i.line_total for i in items), ZERO),
            'shops': [] if store is not None else _shop_totals(items, shop_names, shops_now),
            'edit_url': (f"{reverse('inbound_order_edit', args=[order.id])}"
                         f"?{urlencode({'next': next_url})}"),
            'rollback_url': (reverse('inbound_order_rollback', args=[order.id])
                             if batches else ''),
            'rollback_what': f'delivery {parts} of Inbound #{order.id}' if parts > 1 else f'Inbound #{order.id}',
            'rollback_units': sum(b.quantity for b in last),
            'can_rollback': rollback_ok if batches else False,
            'rollback_reason': rollback_reason if batches else '',
        })

    # A stock-in without an order has no payment record: never "unpaid".
    direct = Purchase.objects.none() if unpaid_only else (
        Purchase.objects
        .filter(inbound_order__isnull=True, date__date__gte=start, date__date__lte=end)
        .select_related('product', 'supplier')
        .prefetch_related('product__images')
        .order_by('date', 'id'))
    # One stock-in = the batches saved together (a cart is saved in well under
    # a few seconds; two stock-ins are never that close).
    stock_ins = []
    for purchase in direct:
        if stock_ins and (purchase.date - stock_ins[-1][-1].date).total_seconds() <= 10:
            stock_ins[-1].append(purchase)
        else:
            stock_ins.append([purchase])
    from .services.inbound_rollback import can_roll_back_direct
    for purchases in stock_ins:
        day = timezone.localtime(purchases[0].date).date()
        items = _annotate_purchase_items(lines_of(purchases))
        if not items:
            continue
        _direct_edit_links(items, next_url)
        names = sorted({i.supplier.name for i in items if i.supplier_id})
        rollback_ok, rollback_reason = can_roll_back_direct(purchases)
        groups.append({
            'key': f'direct-{purchases[0].id}',
            'ref': 'Stock-in without supplier',
            'short_ref': 'Direct',
            'rollback_what': 'this stock-in',
            'rollback_units': sum(b.quantity for b in purchases),
            'rollback_ids': ','.join(str(b.id) for b in purchases),
            'pdf_url': f"{reverse('direct_purchase_pdf')}?{urlencode({'ids': ','.join(str(b.id) for b in purchases)})}",
            'can_rollback': rollback_ok,
            'rollback_reason': rollback_reason,
            'invoice_no': '',
            'supplier_name': (names[0] if len(names) == 1 else
                              'Mixed suppliers' if names else 'No supplier linked'),
            'has_supplier': bool(names),
            'created_at': timezone.localtime(max(i.date for i in items)),
            'pending': False,
            'pay_state': None,
            'ordered_on': day,
            'received_on': day,
            'day': day,
            'items': items,
            'qty': sum(i.quantity for i in items),
            'cost': sum((i.line_total for i in items), ZERO),
            'shops': [] if store is not None else _shop_totals(items, shop_names, shops_now),
            'edit_url': '',
        })

    if q:
        needle = _fold(q)
        kept = []
        for group in groups:
            hit = needle in _fold(group['supplier_name']) or needle in _fold(group['invoice_no'])
            for item in group['items']:
                product = item.product
                fields = ((product.name, product.brand, product.model, product.barcode)
                          if product else ()) + (item.display_name,)
                if any(needle in _fold(value) for value in fields):
                    item.is_match = True
                    hit = True
            if hit:
                group['matched_items'] = [i for i in group['items'] if i.is_match]
                kept.append(group)
        groups = kept

    if unpaid_only:
        # soonest due first; the day heading is the due day
        groups.sort(key=lambda group: (group['next_due'] or date.max, group['created_at']))
        for group in groups:
            group['day'] = group['next_due']
    else:
        groups.sort(key=lambda group: group['created_at'], reverse=True)
    previous_day = None
    for group in groups:
        group['opens_day'] = group['day'] != previous_day
        previous_day = group['day']
    return groups


def _purchase_shop_totals(groups):
    totals = {}
    for group in groups:
        for row in group['shops']:
            total = totals.setdefault(row['label'], {'label': row['label'], 'qty': 0, 'cost': ZERO})
            total['qty'] += row['qty']
            total['cost'] += row['cost']
    return list(totals.values())


# ---------------------------------------------------------------- analysis
def build_analysis(orders, purchases, show_profit):
    sales_by_day = defaultdict(Decimal)
    profit_by_day = defaultdict(Decimal)
    pay = defaultdict(Decimal)
    products = {}
    for row in orders:
        sales_by_day[row['day']] += row['amount']
        profit_by_day[row['day']] += row['profit']
        for method, value in row['pay'].items():
            pay[method] += value
        for item in row['items']:
            stats = products.setdefault(item.product_id, {
                'product': item.product, 'name': item.display_name,
                'qty': 0, 'revenue': ZERO, 'profit': ZERO})
            stats['qty'] += item.quantity
            stats['revenue'] += item.line_total
            stats['profit'] += item.line_profit
    purchases_by_day = defaultdict(Decimal)
    for group in purchases:
        purchases_by_day[group['day']] += group['cost']

    trend = [
        {'label': day.strftime('%m-%d'),
         'sales': float(sales_by_day.get(day, 0)),
         'purchases': float(purchases_by_day.get(day, 0)),
         'profit': float(profit_by_day.get(day, 0)) if show_profit else 0.0}
        for day in sorted(set(sales_by_day) | set(purchases_by_day))
    ]
    payment_chart = [{'label': p['label'], 'amount': float(p['amount'])}
                     for p in _pay_display(pay)]
    ranked = sorted(products.values(), key=lambda s: (s['revenue'], s['qty']), reverse=True)
    top_revenue = ranked[0]['revenue'] if ranked else ZERO
    top_products = [
        {**s, 'bar': round(float(s['revenue']) / float(top_revenue) * 100, 1) if top_revenue else 0}
        for s in ranked[:8]
    ]
    return trend, payment_chart, top_products


# ---------------------------------------------------------------- the page
def orders_page(request):
    today = timezone.localdate()
    params = resolve_params(request.GET, today)
    start, end, view = params['start'], params['end'], params['view']
    show_profit = bool(getattr(request.user, 'is_superuser', False))
    active_store, store_is_all = resolve_active_store(request)

    context = {
        'params': params,
        'view': view,
        'layout': params['layout'],
        'calendar_mode': params['layout'] == 'calendar',
        'start_date': start.isoformat(),
        'range_text': range_text(start, end),
        'end_date': end.isoformat(),
        'q': params['q'],
        'payment': params['payment'],
        'payment_options': list(Sale.PAYMENT_METHOD_CHOICES),
        'show_profit': show_profit,
        'show_sales_sensitive': has_sales_sensitive_access(request.user),
        'show_order_financials': has_order_reconciliation_access(request.user),
        'show_purchases': has_manager_access(request.user),
        'can_correct': has_admin_access(request.user),
        'store_label': 'All stores' if store_is_all or active_store is None else active_store.name,
        'show_store_col': store_is_all or active_store is None,
        'view_urls': {
            'sales': page_url(params, view=None, layout=None),
            'purchases': page_url(params, view='purchases', layout=None, payment=None),
            'analysis': page_url(params, view='analysis', layout=None, q=None, payment=None),
        },
        'layout_urls': {
            'list': page_url(params, layout=None),
            'calendar': page_url(params, layout='calendar', start_date=None, end_date=None,
                                 month=end.strftime('%Y-%m')),
        },
        'quick_urls': {
            'today': page_url(params, layout=None, start_date=today.isoformat(),
                              end_date=today.isoformat()),
            'last7': page_url(params, layout=None,
                              start_date=(today - timedelta(days=DEFAULT_DAYS - 1)).isoformat(),
                              end_date=today.isoformat()),
            'last30': page_url(params, layout=None, start_date=(today - timedelta(days=29)).isoformat(),
                               end_date=today.isoformat()),
            'month': page_url(params, layout=None, start_date=today.replace(day=1).isoformat(),
                              end_date=today.isoformat()),
        },
        'quick_active': (
            'today' if (start == end == today) else
            'last7' if (start == today - timedelta(days=DEFAULT_DAYS - 1) and end == today) else
            'last30' if (start == today - timedelta(days=29) and end == today) else
            'month' if (start == today.replace(day=1) and end == today) else ''),
        'payment_label': PAYMENT_LABELS.get(params['payment'], ''),
        'clear_q_url': page_url(params, q=None),
        'clear_payment_url': page_url(params, payment=None),
        'channel': params['ch'],
        'channel_urls': [{'label': label, 'on': params['ch'] == value, 'url': page_url(params, ch=value or None)}
                         for value, label in (('', 'All'), ('retail', 'Retail'), ('revenda', 'Revenda'))],
        # The PDF prints what is on screen: the same part, range and filters.
        'export_url': (f"{reverse('export_sales_purchases_pdf')}?" + urlencode(
            [(k, v) for k, v in (('view', '' if view == 'sales' else view),
                                 ('start_date', start.isoformat()), ('end_date', end.isoformat()),
                                 ('q', params['q']), ('payment', params['payment']), ('ch', params['ch']),
                                 ('pdate', params['pdate'] if view == 'purchases' and params['pdate'] == 'paid' else ''),
                                 ('pay', params['pay'] if view == 'purchases' else ''),
                                 ('year', params['year_raw'] if view == 'analysis' else '')) if v])),
    }

    if view in ('sales', 'analysis'):
        orders = load_orders(start, end, active_store=active_store,
                             store_is_all=store_is_all, show_profit=show_profit)

    if view == 'sales':
        orders = filter_channel(filter_payment(search_orders(orders, params['q']), params['payment']),
                                params['ch'])
        summary = summarize(orders)
        context.update({
            'summary': summary,
            'total_sales_amount': summary['amount'],
            'total_sales_orders': summary['orders'],
            'total_sales_qty': summary['qty'],
            'total_sales_profit': summary['profit'],
            'elsewhere': order_elsewhere(params['q'], start, end, active_store, store_is_all),
        })
        if params['layout'] == 'calendar':
            context.update({
                'calendar_weeks': month_calendar(orders, start.year, start.month, today, params),
                'calendar_weekdays': ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'],
                'calendar_month_label': start.strftime('%B %Y'),
                'prev_month_url': page_url(params, start_date=None, end_date=None,
                                           month=(start - timedelta(days=1)).strftime('%Y-%m')),
                'next_month_url': page_url(params, start_date=None, end_date=None,
                                           month=(end + timedelta(days=1)).strftime('%Y-%m')),
            })
        else:
            rows, page, remaining = paginate(orders, params['page'])
            totals = day_totals(orders)
            for row in rows:
                row['day_totals'] = totals[row['day']]
            context.update({
                'orders': rows,
                'remaining': remaining,
                'next_batch': min(remaining, PAGE_SIZE),
                'next_page_url': (page_url(params, page=page + 1, fragment='rows')
                                  if remaining else ''),
            })
            if request.GET.get('fragment') == 'rows':
                return render(request, 'stock/_orders_rows.html', context)

    elif view == 'purchases':
        # admins; one shop sees its part of the money (2026-11-27)
        with_payments = has_admin_access(request.user)
        unpaid_only = with_payments and params['pay'] == 'unpaid'
        purchases = load_purchases(start, end, params['q'], request.get_full_path(),
                                   store=None if store_is_all else active_store, by=params['pdate'],
                                   with_payments=with_payments, unpaid_only=unpaid_only)
        context['pdate'] = params['pdate']
        # "Ordered", not "Paid": it is the day the order was recorded (2026-11-27)
        context['pdate_urls'] = [{'label': label, 'on': params['pdate'] == value,
                                  'url': page_url(params, pdate=None if value == 'received' else value)}
                                 for value, label in (('received', 'Received'), ('paid', 'Ordered'))]
        context['pay'] = 'unpaid' if unpaid_only else ''
        context['pay_urls'] = ([{'label': label, 'on': context['pay'] == value,
                                 'url': page_url(params, pay=value or None)}
                                for value, label in (('', 'All'), ('unpaid', 'Unpaid'))]
                               if with_payments else [])
        context.update({
            'purchases': purchases,
            'total_purchase_amount': sum((g['cost'] for g in purchases), ZERO),
            'total_purchase_orders': len(purchases),
            'total_purchase_qty': sum(g['qty'] for g in purchases),
            'purchase_shop_totals': _purchase_shop_totals(purchases),
            'total_owing': sum((g.get('order_owing') or ZERO for g in purchases), ZERO),
        })

    else:  # analysis
        purchases = load_purchases(start, end, '', request.get_full_path(),
                                   store=None if store_is_all else active_store)
        trend, payment_chart, top_products = build_analysis(orders, purchases, show_profit)
        summary = summarize(orders)
        year = resolve_year(params['year_raw'], today)
        overview = build_yearly_sales_overview(
            year, today, selected_category_ids=[], show_profit=show_profit,
            store=None if store_is_all else active_store)
        year_chart = []
        for row in overview['monthly_rows']:
            month_value = f"{year:04d}-{row['month']:02d}"
            row['detail_url'] = page_url(params, view=None, layout='calendar',
                                         start_date=None, end_date=None, month=month_value)
            year_chart.append({'label': row['label'], 'amount': float(row['amount']),
                               'url': row['detail_url']})
        context.update({
            **overview,
            'show_trend': True,
            'summary': summary,
            'total_sales_amount': summary['amount'],
            'total_sales_profit': summary['profit'],
            'total_purchase_amount': sum((g['cost'] for g in purchases), ZERO),
            'trend_data': trend,
            'payment_chart': payment_chart,
            'top_products': top_products,
            'year_chart': year_chart,
            'year_nav': {
                'prev': page_url(params, year=overview['prev_year']),
                'next': page_url(params, year=overview['next_year']) if overview['next_year'] else '',
                'current': page_url(params, year=today.year),
            },
        })

    return render(request, 'stock/sales_records.html', context)


def _pdf_response(pdf, name):
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{name}"'
    return response


def _range_label(start, end):
    return (start.strftime('%d/%m/%Y') if start == end else
            f"{start.strftime('%d/%m/%Y')} - {end.strftime('%d/%m/%Y')}")


def _file_range(start, end):
    return start.isoformat() if start == end else f'{start.isoformat()}_to_{end.isoformat()}'


def _generated():
    return timezone.localtime().strftime('%d/%m/%Y %H:%M')


def _export_purchases(request, params, store):
    from .services import inbound_report_pdf

    start, end = params['start'], params['end']
    # admins; one shop gets its part of what suppliers are owed, as on the page
    with_payments = has_admin_access(request.user)
    unpaid_only = with_payments and params.get('pay') == 'unpaid'
    groups = load_purchases(start, end, params['q'], '', store=store, by=params['pdate'],
                            with_payments=with_payments, unpaid_only=unpaid_only)
    pdf = inbound_report_pdf.build_inbound_report_pdf(
        profile=PrintProfile.get_for_store(store),
        range_label='All dates' if unpaid_only else _range_label(start, end),
        store_label=store.name if store else 'All stores',
        generated_label=_generated(),
        filter_label=f'Filtered: search "{params["q"]}"' if params['q'] else '',
        date_label=('Unpaid - soonest due first' if unpaid_only else
                    'By day ordered' if params['pdate'] == 'paid' else 'By day received'),
        empty_text='Nothing owed to suppliers.' if unpaid_only else 'Nothing came in during this range.',
        groups=groups,
        shop_totals=_purchase_shop_totals(groups),
        shop_columns=[] if store is not None else _shop_columns(),
        one_shop=store is not None,
        with_payments=with_payments,
    )
    return _pdf_response(pdf, f"Inbound_{'unpaid' if unpaid_only else _file_range(start, end)}.pdf")


def _export_analysis(request, params, store, today):
    from .services import analysis_report_pdf

    start, end = params['start'], params['end']
    show_profit = bool(getattr(request.user, 'is_superuser', False))
    active_store, store_is_all = resolve_active_store(request)
    orders = load_orders(start, end, active_store=active_store, store_is_all=store_is_all, show_profit=show_profit)
    purchases = load_purchases(start, end, '', '', store=store)
    trend, payments, top_products = build_analysis(orders, purchases, show_profit)
    overview = build_yearly_sales_overview(resolve_year(params['year_raw'], today), today,
                                           selected_category_ids=[], show_profit=show_profit, store=store)
    pdf = analysis_report_pdf.build_analysis_report_pdf(
        profile=PrintProfile.get_for_store(store),
        range_label=_range_label(start, end),
        store_label=store.name if store else 'All stores',
        generated_label=_generated(),
        summary=summarize(orders),
        purchases_total=sum((group['cost'] for group in purchases), ZERO),
        trend=trend, payments=payments, top_products=top_products, overview=overview,
        show_profit=show_profit,
    )
    return _pdf_response(pdf, f'Analysis_{_file_range(start, end)}.pdf')


def _shop_columns():
    """``[(id, label)]`` of the active shops, when there is more than one."""
    from .services.store_stock import active_stores
    shops = active_stores()
    return [(shop.id, shop.name.split()[0]) for shop in shops] if len(shops) > 1 else []


def _inbound_doc_shops(items, store):
    """The shop columns of a delivery: none for one shop's part, else those
    that received any of it."""
    if store is not None:
        return []
    names = {s.id: s.name.split()[0] for s in Store.objects.all()}
    used = sorted({shop_id for item in items for shop_id, qty in item.by_shop.items() if qty and shop_id},
                  key=lambda shop_id: names.get(shop_id, ''))
    return [(shop_id, names.get(shop_id, 'Shop')) for shop_id in used]


def _pdf_scope(request):
    active_store, store_is_all = resolve_active_store(request)
    return None if (store_is_all or active_store is None) else active_store


@login_required
@manager_required
def inbound_order_pdf(request, order_id):
    """One delivery on its own. Costs as on Purchases; the payment for an admin
    only, one shop's part of it when one shop is chosen."""
    from .services import inbound_report_pdf

    order = get_object_or_404(InboundOrder.objects.select_related('supplier'), pk=order_id)
    store = _pdf_scope(request)
    batches = list(order.items.select_related('product'))
    if batches:
        merged = merge_batches(batches, by='received')
        items = _scope_to_shop(merged, store) if store is not None else merged
    else:
        items = []
    coming = _pending_lines(order, store)
    items = items + coming
    if not items:
        raise Http404('Nothing of this delivery went to this shop.')
    items = _annotate_purchase_items(items)
    payment = None
    if has_admin_access(request.user) and (finance.tracks_payment(order) or order.payments.exists()):
        bill = finance.bill(order)
        if store is not None:
            bill = finance.shop_bill(bill, store)
        payment = {'paid': bill['paid'], 'owing': bill['owed'], 'schedule': bill['schedule'],
                   'shops': bill['shops'] if len(bill['shops']) > 1 else []}
    received = order.received_at if batches else None
    summary = []
    if order.iva_rate:
        summary.append((f'IVA {order.iva_rate:.0f}%', 'included'))
    if order.shipping:
        summary.append(('Shipping', 'its share included' if store is not None
                        else f'€{order.shipping:,.2f} included'))
    pdf = inbound_report_pdf.build_inbound_doc_pdf(
        profile=PrintProfile.get_for_store(store),
        title=f'INBOUND #{order.id}',
        right_lines=[timezone.localtime(order.created_at).strftime('%d/%m/%Y'),
                     ('On the way' if not batches else f'{sum(i.quantity for i in coming)} still to come' if coming else 'Received'),
                     store.name if store else 'All stores'],
        party=[('Supplier', order.supplier.name if order.supplier else ''), ('Invoice', order.invoice_no or ''),
               ('Invoice date', order.invoice_date.strftime('%d/%m/%Y') if order.invoice_date else ''),
               ('Received', timezone.localtime(received).strftime('%d/%m/%Y') if received else ''),
               ('Note', order.note or '')],
        items=items, shops=_inbound_doc_shops(items, store), summary=summary, payment=payment,
    )
    suffix = f"_{store.name.split()[0]}" if store else ''
    return _pdf_response(pdf, f'Inbound_{order.id}{suffix}.pdf')


@login_required
@manager_required
def direct_purchase_pdf(request):
    """A stock-in with no order: the batches saved together."""
    from .services import inbound_report_pdf

    ids = [int(pk) for pk in (request.GET.get('ids') or '').split(',') if pk.strip().isdigit()]
    batches = list(Purchase.objects.filter(pk__in=ids, inbound_order__isnull=True).select_related('product', 'supplier'))
    if not batches:
        raise Http404
    store = _pdf_scope(request)
    merged = merge_batches(batches, by='received')
    items = _scope_to_shop(merged, store) if store is not None else merged
    if not items:
        raise Http404('Nothing of this stock-in went to this shop.')
    items = _annotate_purchase_items(items)
    day = timezone.localtime(batches[0].date)
    names = sorted({b.supplier.name for b in batches if b.supplier_id})
    pdf = inbound_report_pdf.build_inbound_doc_pdf(
        profile=PrintProfile.get_for_store(store), title='STOCK-IN',
        right_lines=[day.strftime('%d/%m/%Y'), store.name if store else 'All stores'],
        party=[('Supplier', ', '.join(names))], items=items, shops=_inbound_doc_shops(items, store), summary=[],
    )
    return _pdf_response(pdf, f'Stock-in_{day.date().isoformat()}.pdf')


def export_report(request):
    """Orders > Export PDF: the part on screen, for exactly what the page shows.
    Sales, Purchases and Analysis each have a report of their own."""
    from .services import sales_report_pdf

    today = timezone.localdate()
    params = resolve_params(request.GET, today)
    if params['layout'] == 'calendar':
        params['layout'] = 'list'
    start, end = params['start'], params['end']
    show_profit = bool(getattr(request.user, 'is_superuser', False))
    active_store, store_is_all = resolve_active_store(request)
    scope = None if (store_is_all or active_store is None) else active_store
    if params['view'] == 'purchases':
        return _export_purchases(request, params, scope)
    if params['view'] == 'analysis':
        return _export_analysis(request, params, scope, today)

    orders = load_orders(start, end, active_store=active_store, store_is_all=store_is_all,
                         show_profit=show_profit)
    orders = filter_channel(filter_payment(search_orders(orders, params['q']), params['payment']),
                            params['ch'])
    summary = summarize(orders)

    days = {}
    for row in orders:
        day = days.setdefault(row['day'], {'day': row['day'], 'orders': 0, 'qty': 0,
                                           'amount': ZERO, 'charges': ZERO,
                                           'pay': defaultdict(Decimal)})
        day['charges'] += row.get('charges', ZERO)
        day['orders'] += 1
        day['qty'] += row['qty']
        day['amount'] += row['amount']
        for method, value in row['pay'].items():
            day['pay'][method] += value

    filters = []
    if params['q']:
        filters.append(f'search "{params["q"]}"')
    if params['payment']:
        filters.append(f"paid by {PAYMENT_LABELS.get(params['payment'], params['payment'])}")
    if params['ch']:
        filters.append('Revenda only' if params['ch'] == 'revenda' else 'Retail only')
    pdf = sales_report_pdf.build_sales_report_pdf(
        profile=PrintProfile.get_for_store(scope),
        range_label=_range_label(start, end),
        store_label=scope.name if scope else 'All stores',
        generated_label=_generated(),
        filter_label=('Filtered: ' + ', '.join(filters)) if filters else '',
        summary=summary,
        days=sorted(days.values(), key=lambda d: d['day'], reverse=True),
        orders=orders,
        show_profit=show_profit,
    )
    return _pdf_response(pdf, f'Sales_{_file_range(start, end)}.pdf')
