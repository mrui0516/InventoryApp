"""Suppliers and what was bought from them."""
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Max, Q, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from .forms import SupplierForm
from .models import InboundOrder, Purchase, Supplier
from .permissions import has_manager_access, manager_required
from .services.product_display import build_product_label, get_product_image_url
from .view_helpers import _back_to, comparable_recorded_at, group_purchases_by_recorded_second


@login_required
def suppliers_autocomplete(request):
    q = (request.GET.get('q') or '').strip()
    qs = Supplier.objects.all()
    if q:
        qs = qs.filter(name__icontains=q)
    results = [{'id': s.id, 'name': s.name, 'adds_iva': s.adds_iva} for s in qs.order_by('name')[:10]]
    return JsonResponse({'results': results})


@login_required
@manager_required
def supplier_list_view(request):
    query = (request.GET.get('q') or '').strip()
    country_filter = (request.GET.get('country') or '').strip()
    suppliers_qs = (
        Supplier.objects
        .prefetch_related('product_types')
        .annotate(
            purchase_count=Count('purchase', distinct=True),
            inbound_count=Count('inboundorder', distinct=True),
            last_purchase_at=Max('purchase__date'),
        )
        .order_by('country', 'name')
    )

    if query:
        suppliers_qs = suppliers_qs.filter(
            Q(name__icontains=query) |
            Q(phone__icontains=query) |
            Q(country__icontains=query) |
            Q(address__icontains=query) |
            Q(product_types__name__icontains=query)
        ).distinct()
    if country_filter == '__none__':
        suppliers_qs = suppliers_qs.filter(Q(country__isnull=True) | Q(country=''))
    elif country_filter:
        suppliers_qs = suppliers_qs.filter(country=country_filter)

    suppliers = list(suppliers_qs)
    # Lead-time comparison across suppliers: one query for the whole page, then
    # rank the ones that have timed orders so the fastest is obvious.
    from .services.lead_time import lead_stats_by_supplier
    lead_by_id = lead_stats_by_supplier()
    ranked = sorted((sid for sid in lead_by_id), key=lambda sid: lead_by_id[sid]['avg_days'])
    fastest_supplier_id = ranked[0] if ranked else None
    slowest_supplier_id = ranked[-1] if len(ranked) > 1 else None
    for supplier in suppliers:
        supplier.lead = lead_by_id.get(supplier.id)
        supplier.is_fastest = (supplier.id == fastest_supplier_id)
        supplier.is_slowest = (supplier.id == slowest_supplier_id)
    supplier_count = len(suppliers)
    linked_suppliers = sum(1 for supplier in suppliers if supplier.purchase_count or supplier.inbound_count)

    # 按国家分组（未填国家排在最后）
    groups_map = {}
    for supplier in suppliers:
        groups_map.setdefault((supplier.country or '').strip(), []).append(supplier)
    supplier_groups = [
        {'country': key or 'No country', 'suppliers': groups_map[key]}
        for key in sorted(groups_map, key=lambda k: (k == '', k.lower()))
    ]

    country_options = list(
        Supplier.objects.exclude(country__isnull=True).exclude(country='')
        .values_list('country', flat=True).distinct().order_by('country')
    )

    return render(request, 'stock/supplier_list.html', {
        'supplier_groups': supplier_groups,
        'query': query,
        'country_filter': country_filter,
        'country_options': country_options,
        'supplier_count': supplier_count,
        'linked_suppliers': linked_suppliers,
        'lead_tracked': len(lead_by_id),
        'can_manage': has_manager_access(request.user),
    })


@login_required
@manager_required
def supplier_detail_view(request, supplier_id):
    from .services.inbound_rollback import can_roll_back

    supplier = get_object_or_404(Supplier.objects.prefetch_related('product_types'), id=supplier_id)
    query = (request.GET.get('q') or '').strip()
    start_date = parse_date((request.GET.get('start_date') or '').strip())
    end_date = parse_date((request.GET.get('end_date') or '').strip())
    next_url = request.get_full_path()

    inbound_orders_qs = (
        InboundOrder.objects
        .filter(Q(supplier=supplier) | Q(items__supplier=supplier))
        .select_related('supplier')
        .prefetch_related('items__product', 'items__product__images', 'items__supplier')
        # Newest activity first. Ordering by invoice_date alone buried an
        # order that arrived today under one carrying a later invoice.
        .annotate(activity_at=Coalesce('received_at', 'created_at'))
        .order_by('-activity_at', '-id')
        .distinct()
    )
    direct_purchases_qs = (
        Purchase.objects
        .filter(supplier=supplier, inbound_order__isnull=True)
        .select_related('product')
        .prefetch_related('product__images')
        .order_by('-date', '-id')
    )

    if query:
        inbound_orders_qs = inbound_orders_qs.filter(
            Q(invoice_no__icontains=query) |
            Q(note__icontains=query) |
            Q(items__product__barcode__icontains=query) |
            Q(items__product__name__icontains=query) |
            Q(items__product__brand__icontains=query) |
            Q(items__product__model__icontains=query)
        ).distinct()
        direct_purchases_qs = direct_purchases_qs.filter(
            Q(product__barcode__icontains=query) |
            Q(product__name__icontains=query) |
            Q(product__brand__icontains=query) |
            Q(product__model__icontains=query)
        )

    if start_date:
        inbound_orders_qs = inbound_orders_qs.filter(created_at__date__gte=start_date)
        direct_purchases_qs = direct_purchases_qs.filter(date__date__gte=start_date)
    if end_date:
        inbound_orders_qs = inbound_orders_qs.filter(created_at__date__lte=end_date)
        direct_purchases_qs = direct_purchases_qs.filter(date__date__lte=end_date)

    history_rows = []
    history_total_amount = Decimal('0.00')
    history_total_qty = 0
    product_ids = set()
    last_purchase_at = None

    from .services.store_stock import merge_batches
    for order in inbound_orders_qs:
        if order.supplier_id == supplier.id:
            items = list(order.items.all())
        else:
            items = [item for item in order.items.all() if item.supplier_id == supplier.id]
        if not items:
            continue
        items = merge_batches(items, by='received')    # one line per product, each shop's part on it

        row_amount = Decimal('0.00')
        row_qty = 0
        for item in items:
            item.line_total = (item.cost_price or Decimal('0.00')) * item.quantity
            item.image_url = get_product_image_url(item.product)
            item.display_name = build_product_label(item.product)
            row_amount += item.line_total
            row_qty += item.quantity
            product_ids.add(item.product_id)

        # Sort on the day the goods actually landed; an invoice can be dated
        # a week either side of when the shipment turns up.
        #
        # The last resort is the order's own creation date, never "today":
        # falling back to today floated every order with no invoice date and
        # no receipt time straight to the top, which is how an order from May
        # came to sit above one that arrived this morning.
        # A delivery that came in parts and is not complete: its latest part.
        partly = order.status == 'pending_receipt'
        arrived_on = order.received_at.date() if order.received_at else None
        if partly:
            arrived_on = timezone.localtime(max(item.date for item in order.items.all())).date()
        created_on = order.created_at.date() if order.created_at else timezone.localdate()
        sort_at = arrived_on or order.invoice_date or created_on
        created_anchor = comparable_recorded_at(
            order.received_at or order.created_at or timezone.now())
        sort_dt = comparable_recorded_at(
            created_anchor.replace(year=sort_at.year, month=sort_at.month, day=sort_at.day)
        )
        rollback_ok, rollback_reason = can_roll_back(order)
        history_rows.append({
            'kind': 'Inbound order',
            'title': order.invoice_no or f'Inbound Order #{order.id}',
            'sort_at': sort_dt,
            'display_date': arrived_on or order.invoice_date or order.created_at.date(),
            'meta': (f'{len(items)} items'
                     + (f' | invoice {order.invoice_date:%Y-%m-%d}'
                        if order.invoice_date and arrived_on
                           and order.invoice_date != arrived_on else '')
                     + (' | partly received' if partly else '')),
            'amount': row_amount,
            'qty': row_qty,
            'items': items,
            'note': order.note or '',
            'edit_url': f"{reverse('inbound_order_edit', args=[order.id])}?{urlencode({'next': next_url})}",
            'invoice_url': reverse('inbound_invoice', args=[order.id]) if order.invoice_file else '',
            # Offered only on orders that were actually received, and only
            # while none of the stock has moved - see services/inbound_rollback.
            'rollback_url': (reverse('inbound_order_rollback', args=[order.id])
                             if order.items.all() else ''),
            'rollback_reason': rollback_reason,
            'can_rollback': rollback_ok,
        })
        history_total_amount += row_amount
        history_total_qty += row_qty
        if not last_purchase_at or sort_dt > comparable_recorded_at(last_purchase_at):
            last_purchase_at = sort_dt

    direct_groups = group_purchases_by_recorded_second(direct_purchases_qs)

    from .orders_views import _direct_edit_links
    for group_key, items in direct_groups.items():
        group_key = comparable_recorded_at(group_key)
        row_amount = Decimal('0.00')
        row_qty = 0
        items = merge_batches(items, by='received')
        _direct_edit_links(items, next_url)
        for item in items:
            item.line_total = (item.cost_price or Decimal('0.00')) * item.quantity
            item.image_url = get_product_image_url(item.product)
            item.display_name = build_product_label(item.product)
            row_amount += item.line_total
            row_qty += item.quantity
            product_ids.add(item.product_id)

        history_rows.append({
            'kind': 'Direct purchases',
            'title': group_key.strftime('%Y-%m-%d %H:%M:%S'),
            'sort_at': group_key,
            'display_date': group_key.date(),
            'meta': f'{len(items)} direct purchases',
            'amount': row_amount,
            'qty': row_qty,
            'items': items,
            'note': '',
        })
        history_total_amount += row_amount
        history_total_qty += row_qty
        if not last_purchase_at or group_key > comparable_recorded_at(last_purchase_at):
            last_purchase_at = group_key

    history_rows.sort(
        key=lambda row: (comparable_recorded_at(row['sort_at']), row['title']),
        reverse=True,
    )


    # ===== Scorecard (all-time, independent of the history filters above) =====
    spend_expr = ExpressionWrapper(
        F('cost_price') * F('quantity'),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    )
    today_local = timezone.localdate()
    all_purchases = Purchase.objects.filter(supplier=supplier)
    agg = all_purchases.aggregate(
        spend=Sum(spend_expr),
        units=Sum('quantity'),
        skus=Count('product', distinct=True),
        orders=Count('inbound_order', distinct=True),
        last=Max('date'),
    )
    lifetime_spend = agg['spend'] or Decimal('0.00')
    year_spend = (all_purchases.filter(date__year=today_local.year)
                  .aggregate(s=Sum(spend_expr))['s'] or Decimal('0.00'))
    month_spend = (all_purchases.filter(date__year=today_local.year, date__month=today_local.month)
                   .aggregate(s=Sum(spend_expr))['s'] or Decimal('0.00'))
    direct_batches = all_purchases.filter(inbound_order__isnull=True).count()
    order_events = (agg['orders'] or 0) + direct_batches
    avg_order_value = (lifetime_spend / order_events) if order_events else Decimal('0.00')

    first_purchase = all_purchases.order_by('date').values_list('date', flat=True).first()
    orders_per_month = None
    if first_purchase and agg['last'] and order_events:
        months_active = max(1, (agg['last'].year - first_purchase.year) * 12
                            + (agg['last'].month - first_purchase.month) + 1)
        orders_per_month = order_events / months_active

    top_products = []
    for row in (all_purchases
                .values('product_id', 'product__brand', 'product__model', 'product__name', 'product__barcode')
                .annotate(spend=Sum(spend_expr), qty=Sum('quantity'))
                .order_by('-spend')[:5]):
        label = ' - '.join(p for p in [row['product__brand'], row['product__model'], row['product__name']] if p) or row['product__barcode']
        top_products.append({
            'product_id': row['product_id'],
            'label': label,
            'spend': row['spend'] or Decimal('0.00'),
            'qty': row['qty'] or 0,
        })

    # Lead time: order placed (created_at) → received (received_at). See
    # services/lead_time.py for why same-moment rows are excluded.
    from .services.lead_time import supplier_lead_stats, recent_lead_times
    lead = supplier_lead_stats(supplier)
    lead_recent = recent_lead_times(supplier)

    scorecard = {
        'lifetime_spend': lifetime_spend,
        'year_spend': year_spend,
        'month_spend': month_spend,
        'units': agg['units'] or 0,
        'skus': agg['skus'] or 0,
        'order_events': order_events,
        'inbound_orders': agg['orders'] or 0,
        'direct_batches': direct_batches,
        'avg_order_value': avg_order_value,
        'orders_per_month': orders_per_month,
        'last_purchase': agg['last'],
        'lead': lead,
        'avg_lead_days': lead['avg_days'] if lead else None,
        'lead_sample': lead['sample'] if lead else 0,
        'top_products': top_products,
    }

    history_page = Paginator(history_rows, 20).get_page(request.GET.get('page'))

    return render(request, 'stock/supplier_detail.html', {
        'supplier': supplier,
        'lead_recent': lead_recent,
        'query': query,
        'history_page': history_page,
        'history_count': len(history_rows),
        'total_amount': history_total_amount,
        'total_qty': history_total_qty,
        'product_count': len(product_ids),
        'last_purchase_at': last_purchase_at,
        'scorecard': scorecard,
        'start_date': request.GET.get('start_date', ''),
        'end_date': request.GET.get('end_date', ''),
    })


@login_required
@manager_required
def supplier_create_view(request):
    if request.method == 'POST':
        form = SupplierForm(request.POST)
        if form.is_valid():
            supplier = form.save()
            messages.success(request, f'Supplier "{supplier.name}" created.')
            return _back_to(request, 'supplier_list')
    else:
        form = SupplierForm()

    return render(request, 'stock/supplier_form.html', {
        'form': form,
        'supplier': None,
        'is_create': True,
    })


@login_required
@manager_required
def supplier_edit_view(request, supplier_id):
    supplier = get_object_or_404(Supplier.objects.prefetch_related('product_types'), id=supplier_id)

    if request.method == 'POST':
        form = SupplierForm(request.POST, instance=supplier)
        if form.is_valid():
            supplier = form.save()
            messages.success(request, f'Supplier "{supplier.name}" updated.')
            return _back_to(request, 'supplier_list')
    else:
        form = SupplierForm(instance=supplier)

    return render(request, 'stock/supplier_form.html', {
        'form': form,
        'supplier': supplier,
        'is_create': False,
    })


@login_required
@manager_required
@require_POST
def supplier_delete_view(request, supplier_id):
    supplier = get_object_or_404(Supplier, id=supplier_id)
    supplier_name = supplier.name
    supplier.delete()
    messages.success(request, f'Supplier "{supplier_name}" deleted. Past records were kept.')
    return _back_to(request, 'supplier_list', avoid=(reverse('supplier_detail', args=[supplier_id]),))
