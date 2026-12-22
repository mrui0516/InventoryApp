"""Today, the Dashboard, the old sales records address and the low stock panel."""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import F, Q, Sum
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date

from .services.days import on_days
from .models import Category, Customer, Product, Purchase, Sale, SaleOrder
from .permissions import (
    has_manager_access, has_order_reconciliation_access, has_sales_sensitive_access, manager_required,
)
from .services.dashboard import (
    build_monthly_dashboard_snapshot, build_period_comparison, build_target_progress, normalise_channel,
    order_tender_amounts, orders_in_channel, payment_rows, resolve_dashboard_month, sales_in_channel,
)
from .services.low_stock import low_stock_data
from .services.product_display import build_product_label, get_product_image_url
from .services.profit import sale_profit_map_for_sale_ids
from .services.sales_bars import by_day
from .stores import resolve_active_store, scope_sales_by_store


@login_required
def dashboard_view(request):
    isManger = has_manager_access(request.user)
    show_sales_sensitive = has_sales_sensitive_access(request.user)
    show_order_financials = has_order_reconciliation_access(request.user)
    show_profit = bool(request.user.is_superuser)

    active_store, store_is_all = resolve_active_store(request)
    store_scope = None if store_is_all else active_store
    store_cache_key = store_scope.id if store_scope else 'all'

    today = timezone.localdate()
    selected_cat_ids = request.GET.getlist('cat')
    selected_cat_ids_int = [int(x) for x in selected_cat_ids if str(x).isdigit()]

    all_categories = Category.objects.order_by('name')
    perfume_category = (
        all_categories
        .filter(Q(name__iexact='Perfumes') | Q(name__icontains='perfume'))
        .first()
    )
    dashboard_defaulted_to_perfume = False
    if not selected_cat_ids_int and perfume_category:
        selected_cat_ids_int = [perfume_category.id]
        dashboard_defaulted_to_perfume = True
    categories = all_categories
    selected_cats = list(categories.filter(id__in=selected_cat_ids_int))

    month_context = resolve_dashboard_month(request.GET.get('month', '').strip(), today)
    # Retail / Revenda: every sales figure below follows it (?ch=).
    channel = normalise_channel(request.GET.get('ch'))

    # Short-TTL cache for the monthly snapshot (the heavy part: FIFO profit replay,
    # inventory/AR scans). Today's live order list below is computed fresh, so the
    # ~60s staleness only affects the monthly overview, not today's operations.
    cache_scope = ','.join(str(cid) for cid in sorted(selected_cat_ids_int))
    snapshot_cache_key = (
        f"dash:snap:{month_context['month_value']}:{cache_scope}:"
        f"{int(show_profit)}:{month_context['period_end'].isoformat()}:store{store_cache_key}:ch{channel}"
    )
    # A finished month no longer changes (bar a correction): keep it for hours.
    dashboard_ttl = 300 if month_context['period_end'] >= today else 6 * 3600
    monthly_overview = cache.get(snapshot_cache_key)
    if monthly_overview is None:
        monthly_overview = build_monthly_dashboard_snapshot(
            month_start=month_context['month_start'],
            period_end=month_context['period_end'],
            selected_category_ids=selected_cat_ids_int,
            show_profit=show_profit,
            store=store_scope,
            channel=channel,
        )
        cache.set(snapshot_cache_key, monthly_overview, dashboard_ttl)

    current_headline = {
        'sales_amount': monthly_overview['month_sales_amount'],
        'profit': monthly_overview['month_sales_profit'],
        'order_count': monthly_overview['month_order_count'],
        'avg_ticket': monthly_overview['month_avg_ticket'],
    }
    comparison_cache_key = f"dash:cmp:{month_context['month_value']}:{cache_scope}:{int(show_profit)}:{month_context['period_end'].isoformat()}:store{store_cache_key}:ch{channel}"
    mom_comparison = cache.get(comparison_cache_key)
    if mom_comparison is None:
        mom_comparison = build_period_comparison(
            month_context, current_headline,
            selected_category_ids=selected_cat_ids_int,
            show_profit=show_profit,
            store=store_scope,
            channel=channel,
        )
        cache.set(comparison_cache_key, mom_comparison, dashboard_ttl)

    # The target is the whole shop's: it means nothing against one channel.
    target_progress = None if channel else build_target_progress(
        month_context, monthly_overview['month_sales_amount'],
        selected_category_ids=selected_cat_ids_int,
        store=store_scope,
    )

    def build_dashboard_url(month_value=None, category_ids=None, ch=None):
        ch = channel if ch is None else ch
        params = []
        if month_value:
            params.append(('month', month_value))
        for category_id in category_ids or []:
            params.append(('cat', str(category_id)))
        if ch:
            params.append(('ch', ch))
        query = urlencode(params, doseq=True)
        base_url = reverse('dashboard')
        return f'{base_url}?{query}' if query else base_url

    for point in monthly_overview['chart_data']:
        point['detail_url'] = (
            f"{reverse('sales_records')}?"
            f"{urlencode({'start_date': point['date'].isoformat(), 'end_date': point['date'].isoformat()})}"
        )

    month_value = month_context['month_value']
    channel_tabs = [
        {'value': value, 'label': label, 'on': value == channel,
         'url': build_dashboard_url(month_value, selected_cat_ids_int, ch=value)}
        for value, label in (('', 'All'), ('retail', 'Retail'), ('revenda', 'Revenda'))
    ]
    for row in monthly_overview['channel_split']:
        # A card picks its channel; the picked one goes back to both.
        row['url'] = build_dashboard_url(month_value, selected_cat_ids_int, ch='' if row['active'] else row['kind'])

    selected_cat_chips = []
    for category in selected_cats:
        remaining_ids = [cat_id for cat_id in selected_cat_ids_int if cat_id != category.id]
        selected_cat_chips.append({
            'name': category.name,
            'remove_url': build_dashboard_url(month_context['month_value'], remaining_ids),
        })

    payment_labels = dict(Sale.PAYMENT_METHOD_CHOICES)

    # Employees have no access to the manager-only /today page, so give them
    # today's sales here. Managers keep the clean dashboard + /today, so this is
    # only computed for employees (no profit replay — they never see profit).
    sale_orders_today = []
    today_sales_qty = 0
    total_sales_today = Decimal('0.00')
    today_payment_breakdown = []
    if not isManger:
        orders_qs = (
            SaleOrder.objects
            .filter(**on_days('created_at', today, today))
            .select_related('customer')
            .prefetch_related('items__product', 'items__product__images', 'payments', 'charges')
            .order_by('-created_at')
            .distinct()
        )
        orders_qs = scope_sales_by_store(orders_qs, store_scope, store_is_all)
        if selected_cat_ids_int:
            orders_qs = orders_qs.filter(items__product__category_id__in=selected_cat_ids_int).distinct()

        today_payment_totals = defaultdict(Decimal)
        today_payment_qty = defaultdict(int)
        for order in orders_qs:
            view_total_qty = 0
            view_total_amount = Decimal('0.00')
            items_today = []
            for item in order.items.all():
                if selected_cat_ids_int and item.product.category_id not in selected_cat_ids_int:
                    continue
                item.line_total = (item.unit_price or Decimal('0.00')) * item.quantity
                item.payment_label = payment_labels.get(item.payment_method, (item.payment_method or 'Other').title())
                item.image_url = get_product_image_url(item.product)
                items_today.append(item)
                view_total_qty += item.quantity
                view_total_amount += item.line_total
                today_sales_qty += item.quantity
                total_sales_today += item.line_total
                today_payment_qty[item.payment_method] += item.quantity
            if items_today:
                # Order-level tender (split payments), scaled to the filtered subtotal.
                for method, amount in order_tender_amounts(order, view_total_amount, items_today).items():
                    today_payment_totals[method] += amount
                order.view_total_qty = view_total_qty
                order.view_total_amount = view_total_amount
                order.view_items_today = items_today
                sale_orders_today.append(order)

        for code, amount in sorted(today_payment_totals.items(), key=lambda kv: (-kv[1], kv[0] or '')):
            today_payment_breakdown.append({
                'code': code,
                'label': payment_labels.get(code, (code or 'Other').title()),
                'amount': amount,
                'qty': today_payment_qty.get(code, 0),
                'share_pct': (amount / total_sales_today * Decimal('100')) if total_sales_today else Decimal('0.00'),
            })

    # Low stock is not on this page (2026-10-29): it lives in the alerts panel
    # behind the bell on every page, and computing it here doubled the load time.

    prod_for_totals = Product.objects.all()
    if selected_cat_ids_int:
        prod_for_totals = prod_for_totals.filter(category_id__in=selected_cat_ids_int)

    total_products = prod_for_totals.count()
    total_stock = monthly_overview['current_stock_units']


    return render(request, 'stock/dashboard.html', {
        'categories': categories,
        'selected_cat_ids': [str(i) for i in selected_cat_ids_int],
        'selected_cats': selected_cats,
        'selected_cat_chips': selected_cat_chips,
        'selected_month': month_context['month_value'],
        'month_label': month_context['month_label'],
        'month_scope_label': month_context['scope_label'],
        'period_start': month_context['month_start'],
        'period_end': month_context['period_end'],
        'prev_month_url': build_dashboard_url(month_context['prev_month_value'], selected_cat_ids_int),
        'current_month_url': build_dashboard_url(today.strftime('%Y-%m'), selected_cat_ids_int),
        'next_month_url': build_dashboard_url(month_context['next_month_value'], selected_cat_ids_int) if month_context['next_month_value'] else '',
        'sales_records_month_url': (
            f"{reverse('sales_records')}?"
            f"{urlencode({'start_date': month_context['month_start'].isoformat(), 'end_date': month_context['period_end'].isoformat()})}"
        ),
        'channel_tabs': channel_tabs,
        'channel_label': dict(Customer.KIND_CHOICES).get(channel, '') if channel else '',
        'today': today,
        'today_sales_qty': today_sales_qty,
        'today_order_count': sum(not order.is_return for order in sale_orders_today),
        'total_sales_today': total_sales_today,
        'today_payment_breakdown': today_payment_breakdown,
        'sale_orders_today': sale_orders_today,
        'total_products': total_products,
        'total_stock': total_stock,
        'isManger': isManger,
        'dashboard_defaulted_to_perfume': dashboard_defaulted_to_perfume,
        'dashboard_default_category_name': perfume_category.name if perfume_category else '',
        'employee_daily_only': not isManger,
        'show_purchase_metrics': isManger,
        'show_sales_sensitive': show_sales_sensitive,
        'show_order_financials': show_order_financials,
        'show_profit': show_profit,
        'ar_scope_note': bool(selected_cat_ids_int),
        'mom_comparison': mom_comparison,
        'target_progress': target_progress,
        'store_is_all': store_is_all,
        **monthly_overview,
    })


@login_required
def yearly_sales_view(request):
    """Sales Trend was merged into the Sales records page (its no-range state is
    the yearly overview). Keep this route as a redirect for old links."""
    params = []
    year_value = (request.GET.get('year') or '').strip()
    if year_value:
        params.append(('year', year_value))
    for category_id in request.GET.getlist('cat'):
        params.append(('cat', str(category_id)))
    query = urlencode(params, doseq=True)
    base_url = reverse('sales_records')
    return redirect(f'{base_url}?{query}' if query else base_url)


@login_required
@manager_required
def export_sales_purchases_pdf(request):
    """Orders > Export PDF. Built from the Orders page's own rows
    (orders_views.export_report) so the paper matches the screen."""
    from .orders_views import export_report
    return export_report(request)


def _margin(profit, revenue):
    """Profit as a whole percent of the revenue, or None with no revenue (a
    free sample, a return)."""
    if not revenue or revenue <= 0:
        return None
    return round(profit / revenue * 100)


@login_required
@manager_required
def daily_summary_view(request):
    """A focused, store-scoped end-of-day summary: today's orders, KPIs, payment
    mix, top products and stock received. Defaults to today; ?date= views a day."""
    show_profit = bool(getattr(request.user, 'is_superuser', False))
    show_order_financials = has_order_reconciliation_access(request.user)
    active_store, store_is_all = resolve_active_store(request)
    payment_labels = dict(Sale.PAYMENT_METHOD_CHOICES)

    today = timezone.localdate()
    day = parse_date((request.GET.get('date') or '').strip()) or today
    if day > today:
        day = today
    # All / Retail / Revenda: everything below but the stock received is that channel's
    channel = normalise_channel(request.GET.get('ch'))

    def day_url(on_day=None, ch=channel):
        params = {k: v for k, v in (('ch', ch), ('date', on_day.isoformat() if on_day else '')) if v}
        return reverse('daily_summary') + (f'?{urlencode(params)}' if params else '')

    orders_qs = orders_in_channel(scope_sales_by_store(
        SaleOrder.objects
        .filter(**on_days('created_at', day, day))
        .select_related('customer', 'store')
        .prefetch_related('items__product', 'items__product__images', 'payments', 'charges'),
        active_store, store_is_all,
    ), channel).order_by('-created_at', '-id')  # most recent sale first

    profit_map = {}
    if show_profit:
        sale_ids_qs = sales_in_channel(scope_sales_by_store(
            Sale.objects.filter(**on_days('order__created_at', day, day)), active_store, store_is_all,
        ), channel)
        profit_map = sale_profit_map_for_sale_ids(sale_ids_qs.values_list('id', flat=True))

    total_amount = Decimal('0.00')
    total_qty = 0
    total_profit = Decimal('0.00')
    pay_totals = defaultdict(Decimal)
    channel_totals = {kind: {'amount': Decimal('0.00'), 'orders': 0, 'qty': 0} for kind in ('retail', 'revenda')}
    product_stats = {}
    orders = []
    # Shipping and fees: in the money taken (the payment mix), not in sales.
    total_charges = Decimal('0.00')

    for order in orders_qs:
        items = list(order.items.all())
        order_total = Decimal('0.00')
        order_qty = 0
        order_profit = Decimal('0.00')

        for item in items:
            item.display_name = build_product_label(item.product)
            item.image_url = get_product_image_url(item.product)
            item.line_total = (item.unit_price or Decimal('0.00')) * item.quantity
            item.payment_label = payment_labels.get(item.payment_method, (item.payment_method or 'Other').title())
            item.line_profit = profit_map.get(item.id, {}).get('profit', Decimal('0.00')) if show_profit else Decimal('0.00')
            item.line_margin = _margin(item.line_profit, item.line_total) if show_profit else None
            order_total += item.line_total
            order_qty += item.quantity
            order_profit += item.line_profit

            stats = product_stats.setdefault(item.product_id, {
                'product': item.product, 'name': item.display_name,
                'qty': 0, 'revenue': Decimal('0.00'), 'profit': Decimal('0.00'),
            })
            stats['qty'] += item.quantity
            stats['revenue'] += item.line_total
            stats['profit'] += item.line_profit

        # Payment mix from the authoritative order-level tender (SaleOrderPayment)
        # so split payments (card + cash) are shown, not just the primary method.
        order_pay = order_tender_amounts(order, order_total, items)
        order.summary_charges = sum((c.amount for c in order.charges.all()), Decimal('0.00'))
        total_charges += order.summary_charges

        order.summary_total = order_total
        order.summary_qty = order_qty
        order.summary_profit = order_profit
        order.summary_customer = order.customer.name if order.customer_id else 'Walk-in'
        order.summary_store = order.store.name if order.store_id else '—'
        order.summary_time = timezone.localtime(order.created_at).strftime('%H:%M')
        order.summary_pay = [
            {'label': payment_labels.get(m, (m or 'Other').title()), 'amount': a}
            for m, a in sorted(order_pay.items(), key=lambda kv: (-kv[1], kv[0] or '')) if m
        ]
        order.summary_items = items
        order.detail_url = reverse('sale_order_detail', args=[order.id])
        orders.append(order)

        total_amount += order_total
        total_qty += order_qty
        total_profit += order_profit
        for method, amount in order_pay.items():
            if method:
                pay_totals[method] += amount
        # Retail or Revenda (wholesale), by the customer's type; walk-ins are retail
        kind = 'revenda' if (order.customer_id and order.customer.kind == 'revenda') else 'retail'
        bucket = channel_totals[kind]
        bucket['amount'] += order_total
        bucket['orders'] += not order.is_return
        bucket['qty'] += order_qty

    order_count = sum(not order.is_return for order in orders)
    records_url = f"{reverse('sales_records')}?start_date={day.isoformat()}&end_date={day.isoformat()}"
    channel_rows = [dict(channel_totals[kind], kind=kind, label=label, url=f"{records_url}&ch={kind}")
                    for kind, label in (('retail', 'Retail'), ('revenda', 'Revenda'))
                    if channel in ('', kind)]
    channel_tabs = [{'value': value, 'label': label, 'on': value == channel, 'url': day_url(day if day != today else None, ch=value)}
                    for value, label in (('', 'All'), ('retail', 'Retail'), ('revenda', 'Revenda'))]
    avg_order = (total_amount / order_count) if order_count else Decimal('0.00')

    # The two weeks up to this day, and the same weekday a week earlier - only up
    # to the same hour while the day is still running.
    shop_sales = sales_in_channel(scope_sales_by_store(Sale.objects.all(), active_store, store_is_all), channel)
    trend = by_day(shop_sales, day, money=show_order_financials)
    week_ago = day - timedelta(days=7)
    before = shop_sales.filter(**on_days('order__created_at', week_ago, week_ago))
    if day == today:
        before = before.filter(order__created_at__lte=timezone.now() - timedelta(days=7))
    last_week = before.aggregate(s=Sum(F('unit_price') * F('quantity')))['s'] or Decimal('0.00')
    change = round(float((total_amount - last_week) / last_week) * 100) if last_week > 0 else None

    stats_list = sorted(product_stats.values(), key=lambda s: (s['revenue'], s['qty']), reverse=True)
    max_revenue = max((s['revenue'] for s in stats_list), default=Decimal('0.00'))
    top_products = [
        {
            'product': s['product'], 'name': s['name'], 'qty': s['qty'], 'revenue': s['revenue'],
            'profit': s['profit'], 'margin': _margin(s['profit'], s['revenue']) if show_profit else None,
            'bar': round(float(s['revenue']) / float(max_revenue) * 100, 1) if max_revenue else 0,
        }
        for s in stats_list[:8]
    ]

    # Stock received that day: the batches made when the goods came in (dated
    # at receipt - an order placed earlier and received today counts today),
    # by the shop they were delivered to. A transfer keeps both the date and
    # that shop, so moving goods afterwards changes nothing here.
    from .services.store_stock import active_stores
    shops = active_stores()
    received = Purchase.objects.filter(**on_days('date', day, day))
    if not store_is_all and active_store is not None:
        received = received.filter(received_store=active_store)
    by_shop = {s.id: {'label': s.name.split()[0], 'units': 0, 'cost': Decimal('0.00')} for s in shops}
    receipts = set()
    received_units = 0
    received_cost = Decimal('0.00')
    for purchase in received.only('quantity', 'cost_price', 'received_store_id', 'inbound_order_id', 'date'):
        line_cost = (purchase.cost_price or Decimal('0.00')) * purchase.quantity
        received_units += purchase.quantity
        received_cost += line_cost
        receipts.add(f'in-{purchase.inbound_order_id}' if purchase.inbound_order_id
                     else f'direct-{purchase.date:%Y%m%d%H%M%S}')
        shop = by_shop.get(purchase.received_store_id)
        if shop is not None:
            shop['units'] += purchase.quantity
            shop['cost'] += line_cost
    received_orders = len(receipts)
    # all shops: each shop's part, also a shop that received nothing
    received_shops = list(by_shop.values()) if (store_is_all and len(shops) > 1 and received_units) else []

    next_day = day + timedelta(days=1)
    return render(request, 'stock/daily_summary.html', {
        'day': day,
        'is_today': day == today,
        'prev_day_url': day_url(day - timedelta(days=1)),
        'next_day_url': day_url(next_day) if next_day <= today else '',
        'today_url': day_url(),
        'bars_base': day_url() + ('&' if channel else '?') + 'date=',
        'channel': channel,
        'channel_tabs': channel_tabs,
        'full_records_url': records_url + (f'&ch={channel}' if channel else ''),
        'orders': orders,
        'order_count': order_count,
        'total_amount': total_amount,
        'total_charges': total_charges,
        'total_qty': total_qty,
        'total_profit': total_profit,
        'avg_order': avg_order,
        'payment_rows': payment_rows(pay_totals),
        'trend': trend,
        'week_ago': week_ago,
        'last_week': last_week,
        'change': change,
        'top_products': top_products,
        'channel_rows': channel_rows,
        'received_orders': received_orders,
        'received_units': received_units,
        'received_cost': received_cost,
        'received_shops': received_shops,
        'received_url': (f"{reverse('sales_records')}?"
                         + urlencode({'view': 'purchases', 'start_date': day.isoformat(),
                                      'end_date': day.isoformat()})),
        'show_profit': show_profit,
        'show_order_financials': show_order_financials,
        'store_is_all': store_is_all,
    })


def _employee_sales_day_view(request):
    """Employee Sales: a single day's orders, amounts only, no charts."""
    day = timezone.localdate()
    day_str = (request.GET.get('date') or '').strip()
    if day_str:
        try:
            day = datetime.strptime(day_str, '%Y-%m-%d').date()
        except ValueError:
            day = timezone.localdate()

    active_store, store_is_all = resolve_active_store(request)

    order_str = (request.GET.get('order') or '').strip()
    if order_str:
        oq = SaleOrder.objects.filter(id=order_str) if order_str.isdigit() else SaleOrder.objects.none()
        found = scope_sales_by_store(oq, active_store, store_is_all).first()
        if found:
            return redirect('sale_order_detail', order_id=found.id)
        messages.warning(request, f'Order #{order_str} not found.')

    orders_qs = (
        SaleOrder.objects
        .filter(**on_days('created_at', day, day))
        .select_related('customer')
        .prefetch_related('items', 'payments')
        .order_by('-created_at', '-id')
    )
    # Reuse the shared store scoping (unfiltered when store is None / "all stores").
    orders_qs = scope_sales_by_store(orders_qs, active_store, store_is_all)

    payment_labels = {'cash': 'Cash', 'card': 'Card', 'mbway': 'MBWay'}
    orders = []
    day_total = Decimal('0.00')
    for order in orders_qs:
        items = list(order.items.all())
        total = sum((i.quantity * (i.unit_price or Decimal('0.00')) for i in items), Decimal('0.00'))
        qty = sum(i.quantity for i in items)
        methods = [payment_labels.get(p.method, (p.method or '').title()) for p in order.payments.all()]
        orders.append({
            'order_id': order.id,
            'is_return': order.is_return,
            'created_hhmm': timezone.localtime(order.created_at).strftime('%H:%M'),
            'customer_name': order.customer.name if order.customer_id else 'Walk-in / No customer',
            'item_count': qty,
            'payment_label': ', '.join(dict.fromkeys(methods)) or '-',
            'total_amount': total,
            'items': [
                {
                    'name': build_product_label(i.product),
                    'qty': i.quantity,
                    'unit_price': i.unit_price or Decimal('0.00'),
                    'line_total': (i.unit_price or Decimal('0.00')) * i.quantity,
                    'is_sample': i.is_sample,
                }
                for i in items
            ],
        })
        day_total += total

    return render(request, 'stock/sales_records_employee.html', {
        'day': day,
        'date_value': day.strftime('%Y-%m-%d'),
        'orders': orders,
        'order_count': sum(not order['is_return'] for order in orders),
        'day_total': day_total,
    })


@login_required
def record_view(request):
    """Orders. Employees get their single-day page; managers get Sales /
    Purchases / Analysis over one date range (stock/orders_views.py)."""
    if not has_manager_access(request.user):
        return _employee_sales_day_view(request)
    from .orders_views import orders_page
    return orders_page(request)


@login_required
@manager_required
def alerts_low_stock(request):
    """The alerts panel: every product running out, as an HTML fragment.

    Fetched by base.html after a page loads, so no page waits for it; the data
    is cached for a few minutes (services/low_stock.py).
    """
    return render(request, 'stock/_low_stock_panel.html', {'low': low_stock_data()})
