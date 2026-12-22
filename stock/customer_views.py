"""Customers: search, page, discount, adding and editing."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import (
    Count, DateTimeField, DecimalField, Exists, ExpressionWrapper, F, IntegerField, OuterRef, Q, Subquery,
    Sum, Value,
)
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from .forms import CustomerForm
from .models import ARInvoice, Customer, Sale, SaleOrder
from .permissions import has_manager_access, has_sales_sensitive_access, manager_required
from .services.product_display import build_product_label, get_product_image_url
from .services.profit import sale_profit_map_for_sale_ids
from .stores import resolve_active_store, scope_sales_by_store
from .view_helpers import _back_to, _querystring, customer_initials, page_with_focus


@login_required
def check_customer(request):
    query = request.GET.get('q', '').strip()
    if not query:
        return JsonResponse({'exists': False})

    customer = Customer.objects.filter(
        Q(nif__icontains=query) | Q(name__icontains=query)
    ).first()

    if customer:
        return JsonResponse({
            'exists': True,
            'id': customer.id,
            'name': customer.name,
            'phone': customer.phone,
            'email': customer.email,
        })

    return JsonResponse({'exists': False})


@login_required
def customers_autocomplete(request):
    query = request.GET.get('q', '').strip()
    results = []

    if query:
        # Phone is searchable because most customers here never gave a usable
        # NIF, so it is often the only thing that identifies them.
        customers = Customer.objects.filter(
            Q(name__icontains=query) | Q(nif__icontains=query)
            | Q(phone__icontains=query)
        )
        # ?kind=revenda: Pedido quotes resellers only.
        kind = (request.GET.get('kind') or '').strip().lower()
        if kind in (Customer.RETAIL, Customer.REVENDA):
            customers = customers.filter(kind=kind)
        customers = customers.order_by('name')[:10]

        # Extra keys are additive - the till reads name and id and ignores the
        # rest; the quote screen shows the phone and address it will print.
        results = [{'id': c.id, 'name': c.name, 'nif': c.nif or '', 'label': str(c),
                    'phone': c.phone or '', 'address': c.address or '',
                    'kind': c.kind} for c in customers]

    return JsonResponse({'results': results})


@login_required
@manager_required
def customer_wholesale_discount(request):
    """How far below wholesale a customer bought last time: the export and
    Pedido start from it once the customer is picked."""
    from .services.wholesale_discount import last_discount
    raw = (request.GET.get('customer') or '').strip()
    found = last_discount(int(raw)) if raw.isdigit() else None
    if found is None:
        return JsonResponse({'discount': None})
    return JsonResponse({'discount': f"{found['discount']:.2f}", 'date': found['date'],
                         'order_id': found['order_id'], 'source': found['source']})


@login_required
@manager_required
@require_POST
def customer_discount_set(request, customer_id):
    """The customer's page: set the discount off wholesale by hand, or clear it
    (empty, or "Use last sale") so their last sale decides again."""
    customer = get_object_or_404(Customer, id=customer_id)
    raw = (request.POST.get('amount') or '').strip().replace(',', '.').replace('€', '')
    if request.POST.get('clear') or not raw:
        Customer.objects.filter(pk=customer.pk).update(wholesale_discount=None, wholesale_discount_set_at=None)
        messages.success(request, f'{customer.name}: the discount follows their last sale again.')
        return redirect('customer_detail', customer_id=customer.id)
    try:
        amount = Decimal(raw)
        if amount < 0 or amount > 1000:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        messages.error(request, 'Enter the discount in euro, e.g. 3 or 2.50.')
        return redirect('customer_detail', customer_id=customer.id)
    amount = amount.quantize(Decimal('0.01'))
    Customer.objects.filter(pk=customer.pk).update(wholesale_discount=amount,
                                                   wholesale_discount_set_at=timezone.now())
    messages.success(request, f'{customer.name}: €{amount} off wholesale.')
    return redirect('customer_detail', customer_id=customer.id)


@require_POST
@login_required
def add_customer(request):
    nif = (request.POST.get('nif') or '').strip()
    name = (request.POST.get('name') or '').strip()
    from .services.contacts import with_prefix
    phone = with_prefix(request.POST.get('phone_prefix'), request.POST.get('phone')) or None
    email = (request.POST.get('email') or '').strip() or None
    notes = (request.POST.get('notes') or '').strip() or None
    address = (request.POST.get('address') or '').strip()
    # Anything but a known kind falls back to Retail: this endpoint is posted to
    # from the till as well, where no kind is sent at all.
    kind = (request.POST.get('kind') or '').strip().lower()
    if kind not in (Customer.RETAIL, Customer.REVENDA):
        kind = Customer.RETAIL

    # Name and phone are required; NIF is optional since 2026-10-25 (most
    # customers never give a usable one). The phone is what tells customers
    # apart now, so the same number twice is refused.
    from .services.contacts import customer_with_phone
    if not name:
        return JsonResponse({'success': False, 'error': 'Name is required.'})
    if not phone:
        return JsonResponse({'success': False, 'error': 'Phone is required.'})
    taken = customer_with_phone(phone)
    if taken:
        return JsonResponse({'success': False,
                             'error': f'This phone already belongs to {taken.name}.'})
    if nif and (not nif.isdigit() or len(nif) != 9):
        return JsonResponse({'success': False, 'error': 'NIF must be exactly 9 digits.'})
    if nif and Customer.objects.filter(nif=nif).exists():
        return JsonResponse({'success': False, 'error': 'Customer with this NIF already exists.'})

    customer = Customer.objects.create(
        nif=nif or None, name=name, kind=kind, phone=phone, email=email,
        address=address, notes=notes
    )

    return JsonResponse({
        'success': True,
        'id': customer.id,
        'name': customer.name,
        'nif': customer.nif or '',
        'label': str(customer),
        'phone': customer.phone,
        'email': customer.email,
        'address': customer.address,
        'kind': customer.kind,
    })


def _employee_customer_search_view(request):
    """Employee Customers: search + add only; no full list, no history."""
    query = (request.GET.get('q') or '').strip()
    customers = []
    if query:
        customers = list(
            Customer.objects.filter(
                Q(name__icontains=query)
                | Q(phone__icontains=query)
                | Q(email__icontains=query)
                | Q(nif__icontains=query)
            ).order_by('name')[:50]
        )
    return render(request, 'stock/customer_search_employee.html', {
        'query': query,
        'customers': customers,
    })


# What the customer list can be narrowed to. Each one mirrors a label the page
# already showed, so a filter never means something different from the badge.
CUSTOMER_STATUSES = ('active', 'quiet', 'new', 'debt')

# Sortable columns, by the querystring name. A whitelist rather than taking the
# field name from the URL: an arbitrary order_by is an open door.
CUSTOMER_SORTS = {
    'last': 'last_order_at',
    'orders': 'total_orders',
    'spent': 'total_spent',
    'balance': 'balance_due',
    'name': 'name',
}

# Money columns. Today nobody without the permission reaches this view at all
# (employees are handed a different one), so these guards never fire - they are
# here to keep the sort options and the columns in step if
# has_sales_sensitive_access ever stops being an alias for manager access,
# which is the only reason it is a separate function.
CUSTOMER_SENSITIVE_SORTS = {'spent', 'balance'}


def _customer_in_status(customer, status, cutoff):
    """The same three activity states the rows show, plus open balance."""
    last = customer.last_order_at
    if status == 'active':
        return last is not None and last >= cutoff
    if status == 'quiet':
        return customer.total_orders > 0 and (last is None or last < cutoff)
    if status == 'new':
        return customer.total_orders == 0
    if status == 'debt':
        return customer.balance_due > 0
    return True


def _sort_customers(customers, sort_key, descending):
    """In place, in the order the list always had: the column (no last order
    always at the end), then by last order the newest customer first, by any
    other column name and id A-Z."""
    sign = -1 if descending else 1
    if sort_key == 'name':
        customers.sort(key=lambda c: c.id)
        customers.sort(key=lambda c: c.name or '', reverse=descending)   # stable: ties keep id A-Z
    elif sort_key == 'last':
        customers.sort(key=lambda c: (c.last_order_at is None,
                                      sign * c.last_order_at.timestamp() if c.last_order_at else 0,
                                      -c.id))
    else:
        field = CUSTOMER_SORTS[sort_key]
        customers.sort(key=lambda c: (sign * getattr(c, field), c.name or '', c.id))


@login_required
def customer_search_view(request):
    if not has_manager_access(request.user):
        return _employee_customer_search_view(request)
    query = request.GET.get('q', '').strip()
    show_sensitive = has_manager_access(request.user)
    show_sales_sensitive = has_sales_sensitive_access(request.user)

    kind_filter = (request.GET.get('kind') or '').strip().lower()
    if kind_filter not in (Customer.RETAIL, Customer.REVENDA):
        kind_filter = ''

    status_filter = (request.GET.get('status') or '').strip().lower()
    if status_filter not in CUSTOMER_STATUSES:
        status_filter = ''
    if status_filter == 'debt' and not show_sensitive:
        status_filter = ''

    sort_key = (request.GET.get('sort') or '').strip().lower()
    if sort_key not in CUSTOMER_SORTS:
        sort_key = 'last'
    if sort_key in CUSTOMER_SENSITIVE_SORTS and not show_sales_sensitive:
        sort_key = 'last'
    # Names read naturally A-Z; everything else is a "most first" question.
    default_dir = 'asc' if sort_key == 'name' else 'desc'
    sort_dir = (request.GET.get('dir') or '').strip().lower()
    if sort_dir not in ('asc', 'desc'):
        sort_dir = default_dir

    money_field = DecimalField(max_digits=12, decimal_places=2)
    recent_cutoff = timezone.now() - timedelta(days=60)

    active_store, store_is_all = resolve_active_store(request)
    store_q = Q() if (store_is_all or active_store is None) else Q(store=active_store)

    order_count_subquery = (
        SaleOrder.objects
        .filter(store_q, customer=OuterRef('pk'), is_return=False)
        .values('customer')
        .annotate(total=Count('id'))
        .values('total')[:1]
    )
    spent_subquery = (
        Sale.objects
        .filter(store_q, order__customer=OuterRef('pk'))
        .values('order__customer')
        .annotate(
            total=Sum(
                ExpressionWrapper(
                    F('unit_price') * F('quantity'),
                    output_field=money_field,
                )
            )
        )
        .values('total')[:1]
    )
    balance_subquery = (
        ARInvoice.objects
        .filter(store_q, customer=OuterRef('pk'))
        .values('customer')
        .annotate(
            total=Sum(
                ExpressionWrapper(
                    F('total_amount') - F('amount_paid'),
                    output_field=money_field,
                )
            )
        )
        .values('total')[:1]
    )
    last_order_subquery = (
        SaleOrder.objects
        .filter(store_q, customer=OuterRef('pk'), is_return=False)
        .order_by('-created_at')
        .values('created_at')[:1]
    )

    base_qs = (
        Customer.objects
        .annotate(
            total_orders=Coalesce(Subquery(order_count_subquery, output_field=IntegerField()), Value(0)),
            total_spent=Coalesce(Subquery(spent_subquery, output_field=money_field), Value(Decimal('0.00'))),
            balance_due=Coalesce(Subquery(balance_subquery, output_field=money_field), Value(Decimal('0.00'))),
            last_order_at=Subquery(last_order_subquery, output_field=DateTimeField()),
            bought_anywhere=Exists(SaleOrder.objects.filter(customer=OuterRef('pk'))),
        )
    )

    if query:
        base_qs = base_qs.filter(
            Q(nif__icontains=query)
            | Q(name__icontains=query)
            | Q(phone__icontains=query)
            | Q(email__icontains=query)
        )

    # Under a specific store: its own buyers, and every customer who has not
    # bought anywhere yet - a customer just added belongs to no shop and must
    # still be found. A search looks through everybody.
    if not store_is_all and active_store is not None and not query:
        base_qs = base_qs.filter(Q(total_orders__gt=0) | Q(bought_anywhere=False))

    # The four per-customer figures are correlated subqueries over every order:
    # worked out once, in this one query, and counted, filtered and sorted
    # below in Python. Counting each set in SQL ran them five or six times, and
    # on PythonAnywhere's disk that was ~3 s a page (2026-12-22).
    everyone = list(base_qs)
    in_kind = [c for c in everyone if not kind_filter or c.kind == kind_filter]
    in_status = [c for c in everyone if _customer_in_status(c, status_filter, recent_cutoff)]

    # Each set of counts is taken before its own filter and after the other, so
    # the numbers on screen always match what clicking them would show. Counted
    # the other way round, picking "Revenda" would leave every status reading 0.
    kind_counts = {
        'all_count': len(in_status),
        'retail_count': sum(c.kind == Customer.RETAIL for c in in_status),
        'revenda_count': sum(c.kind == Customer.REVENDA for c in in_status),
    }
    status_counts = {'all_count': len(in_kind)}
    for status in ('active', 'quiet', 'new', 'debt'):
        status_counts[f'{status}_count'] = sum(_customer_in_status(c, status, recent_cutoff) for c in in_kind)

    customers_list = [c for c in in_kind if _customer_in_status(c, status_filter, recent_cutoff)]
    _sort_customers(customers_list, sort_key, sort_dir == 'desc')

    with_orders = sum(c.total_orders > 0 for c in customers_list)
    customer_summary = {
        'customer_count': len(customers_list),
        'active_count': sum(_customer_in_status(c, 'active', recent_cutoff) for c in customers_list),
        'with_orders_count': with_orders,
        'open_balance_count': sum(c.balance_due > 0 for c in customers_list),
        'open_balance_total': sum((c.balance_due for c in customers_list), Decimal('0.00')),
        'new_count': len(customers_list) - with_orders,
    }

    # Which direction a header should ask for when clicked, and the arrow it
    # wears now. Worked out here because a template cannot flip a value without
    # a thicket of ifs, and getting it wrong makes a column un-reversible.
    sort_next, sort_arrow = {}, {}
    for key in CUSTOMER_SORTS:
        key_default = 'asc' if key == 'name' else 'desc'
        if key == sort_key:
            sort_next[key] = 'asc' if sort_dir == 'desc' else 'desc'
            sort_arrow[key] = '↑' if sort_dir == 'asc' else '↓'
        else:
            sort_next[key] = key_default
            sort_arrow[key] = ''

    paginator = Paginator(customers_list, 40)
    page_obj = paginator.get_page(page_with_focus(request, customers_list, 40))
    customers = []
    for customer in page_obj.object_list:
        balance_due = customer.balance_due or Decimal('0.00')
        total_orders = customer.total_orders or 0
        last_order_at = customer.last_order_at
        if balance_due > 0 and show_sensitive:
            customer.activity_label = 'Open balance'
            customer.activity_class = 'warning'
        elif total_orders == 0:
            customer.activity_label = 'New'
            customer.activity_class = 'neutral'
        elif last_order_at and last_order_at >= recent_cutoff:
            customer.activity_label = 'Active'
            customer.activity_class = 'success'
        else:
            customer.activity_label = 'Quiet'
            customer.activity_class = 'neutral'
        customer.initials = customer_initials(customer.name)
        customers.append(customer)

    return render(request, 'stock/customer_search.html', {
        'query': query,
        'kind_filter': kind_filter,
        'kind_counts': kind_counts,
        'status_filter': status_filter,
        'status_counts': status_counts,
        'sort_key': sort_key,
        'sort_dir': sort_dir,
        'sort_next': sort_next,
        'sort_arrow': sort_arrow,
        'filters_on': bool(status_filter) or (sort_key, sort_dir) != ('last', 'desc'),
        # Each link changes one thing and keeps the rest, pagination included.
        'qs_keep_all': _querystring(q=query, kind=kind_filter, status=status_filter,
                                    sort=sort_key, dir=sort_dir),
        'qs_without_kind': _querystring(q=query, status=status_filter,
                                        sort=sort_key, dir=sort_dir),
        'qs_without_status': _querystring(q=query, kind=kind_filter,
                                          sort=sort_key, dir=sort_dir),
        'qs_without_sort': _querystring(q=query, kind=kind_filter,
                                        status=status_filter),
        'customers': customers,
        'page_obj': page_obj,
        'customer_summary': customer_summary,
        'show_sensitive': show_sensitive,
        'show_sales_sensitive': show_sales_sensitive,
    })


def _employee_customer_orders_view(request, customer_id):
    """Employee: a customer's orders only (for reconciliation) - no analytics."""
    customer = get_object_or_404(Customer, id=customer_id)
    active_store, store_is_all = resolve_active_store(request)
    orders_qs = (
        SaleOrder.objects.filter(customer=customer)
        .prefetch_related('items', 'payments')
        .order_by('-created_at', '-id')
    )
    orders_qs = scope_sales_by_store(orders_qs, active_store, store_is_all)
    payment_labels = {'cash': 'Cash', 'card': 'Card', 'mbway': 'MBWay'}
    orders = []
    for order in orders_qs:
        items = list(order.items.all())
        total = sum((i.quantity * (i.unit_price or Decimal('0.00')) for i in items), Decimal('0.00'))
        methods = [payment_labels.get(p.method, (p.method or '').title()) for p in order.payments.all()]
        orders.append({
            'order_id': order.id,
            'is_return': order.is_return,
            'created_at': timezone.localtime(order.created_at).strftime('%Y-%m-%d %H:%M'),
            'item_count': sum(i.quantity for i in items),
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
    return render(request, 'stock/customer_orders_employee.html', {
        'customer': customer,
        'orders': orders,
    })


@login_required
def customer_detail_view(request, customer_id):
    if not has_manager_access(request.user):
        return _employee_customer_orders_view(request, customer_id)
    customer = get_object_or_404(Customer, id=customer_id)
    show_sensitive = has_manager_access(request.user)
    show_sales_sensitive = has_sales_sensitive_access(request.user)
    show_profit = bool(getattr(request.user, 'is_superuser', False))

    payment_labels = dict(Sale.PAYMENT_METHOD_CHOICES)

    def build_product_label(product):
        return globals()['build_product_label'](product)

    def build_payment_breakdown(source_breakdown):
        return [
            {
                'code': method,
                'label': payment_labels.get(method, (method or 'Other').title()),
                'amount': amount,
            }
            for method, amount in sorted(source_breakdown.items(), key=lambda item: (-item[1], item[0] or ''))
            if method
        ]

    # Date-range scope (presets + custom). Default = all time.
    today = timezone.now().date()
    preset = (request.GET.get('preset') or '').strip()
    if preset == 'month':
        range_key, range_start, range_end = 'month', today.replace(day=1), today
    elif preset == 'year':
        range_key, range_start, range_end = 'year', today.replace(month=1, day=1), today
    elif preset == 'all':
        range_key, range_start, range_end = 'all', None, None
    else:
        range_start = parse_date((request.GET.get('start_date') or '').strip())
        range_end = parse_date((request.GET.get('end_date') or '').strip())
        range_key = 'custom' if (range_start or range_end) else 'all'

    if range_key == 'all':
        range_label = 'All time'
    elif range_key == 'month':
        range_label = today.strftime('%B %Y')
    elif range_key == 'year':
        range_label = str(today.year)
    else:
        range_label = f"{range_start.isoformat() if range_start else '…'} → {range_end.isoformat() if range_end else '…'}"

    active_store, store_is_all = resolve_active_store(request)
    orders_qs = scope_sales_by_store(
        SaleOrder.objects
        .filter(customer=customer)
        .prefetch_related('items__product')
        .order_by('-created_at'),
        active_store, store_is_all,
    )
    if range_start:
        orders_qs = orders_qs.filter(created_at__date__gte=range_start)
    if range_end:
        orders_qs = orders_qs.filter(created_at__date__lte=range_end)

    customer_sale_ids = list(
        Sale.objects.filter(order__in=orders_qs).values_list('id', flat=True)
    )
    sale_profit_map = sale_profit_map_for_sale_ids(customer_sale_ids) if show_profit else {}

    total_spent = Decimal('0.00')
    total_items = 0
    total_orders = 0
    total_profit = Decimal('0.00')
    largest_order_total = Decimal('0.00')
    month_map = defaultdict(lambda: {
        'days': defaultdict(lambda: {
            'orders': [],
            'totals': {'amount': Decimal('0.00'), 'qty': 0, 'profit': Decimal('0.00')},
        }),
        'totals': {'amount': Decimal('0.00'), 'qty': 0, 'profit': Decimal('0.00'), 'orders': 0},
        'payments': defaultdict(Decimal),
    })
    payment_totals = defaultdict(Decimal)
    product_stats = {}
    order_dts = []

    for order in orders_qs:
        items = list(order.items.all())
        pay_break = defaultdict(Decimal)
        order_total = Decimal('0.00')
        order_qty = 0
        order_profit = Decimal('0.00')

        for item in items:
            item.display_name = build_product_label(item.product)
            item.image_url = get_product_image_url(item.product)
            item.total_price = (item.unit_price or Decimal('0.00')) * (item.quantity or 0)
            item.payment_label = payment_labels.get(item.payment_method, (item.payment_method or 'Other').title())
            item.line_profit = sale_profit_map.get(item.id, {}).get('profit', Decimal('0.00')) if show_profit else Decimal('0.00')
            order_total += item.total_price
            order_qty += item.quantity or 0
            order_profit += item.line_profit
            pay_break[item.payment_method] += item.total_price

            stats = product_stats.get(item.product_id)
            if stats is None:
                stats = product_stats[item.product_id] = {
                    'product': item.product,
                    'name': item.display_name,
                    'image_url': item.image_url,
                    'qty': 0,
                    'spend': Decimal('0.00'),
                }
            stats['qty'] += item.quantity or 0
            stats['spend'] += item.total_price

        order.display_total_amount = order_total
        order.display_total_qty = order_qty
        order.display_total_profit = order_profit
        order.display_pay_break = build_payment_breakdown(pay_break)
        order.items_list = items
        order.detail_url = reverse('sale_order_detail', args=[order.id])
        order.detail_id = f'customer-order-{order.id}'

        total_spent += order_total
        total_items += order_qty
        total_profit += order_profit
        if not order.is_return:             # a return lowers the figures, it is not an order
            total_orders += 1
            order_dts.append(order.created_at)
        if order_total > largest_order_total:
            largest_order_total = order_total

        day = order.created_at.date()
        month_key = day.replace(day=1)
        month_entry = month_map[month_key]
        day_entry = month_entry['days'][day]
        day_entry['orders'].append(order)
        day_entry['totals']['amount'] += order_total
        day_entry['totals']['qty'] += order_qty
        day_entry['totals']['profit'] += order_profit
        month_entry['totals']['amount'] += order_total
        month_entry['totals']['qty'] += order_qty
        month_entry['totals']['profit'] += order_profit
        month_entry['totals']['orders'] += not order.is_return
        for method, amount in pay_break.items():
            month_entry['payments'][method] += amount
            payment_totals[method] += amount

    month_blocks = []
    for month_key in sorted(month_map.keys(), reverse=True):
        month_entry = month_map[month_key]
        day_blocks = []
        for day in sorted(month_entry['days'].keys(), reverse=True):
            day_entry = month_entry['days'][day]
            day_entry['orders'].sort(key=lambda item: item.created_at, reverse=True)
            day_blocks.append({
                'date': day,
                'orders': day_entry['orders'],
                'totals': day_entry['totals'],
                'order_count': sum(not order.is_return for order in day_entry['orders']),
            })

        month_blocks.append({
            'month': month_key,
            'month_label': month_key.strftime('%B %Y'),
            'day_blocks': day_blocks,
            'totals': month_entry['totals'],
            'payment_breakdown': build_payment_breakdown(month_entry['payments']),
        })

    # Monthly spend trend (oldest -> newest) for the chart.
    spend_trend = [
        {
            'label': month_key.strftime('%b %Y'),
            'amount': float(month_map[month_key]['totals']['amount']),
        }
        for month_key in sorted(month_map.keys())
    ]

    # Customer-level payment-method mix across all orders.
    pay_total_sum = sum(payment_totals.values())
    payment_mix = [
        {
            'label': payment_labels.get(method, (method or 'Other').title()),
            'amount': float(amount),
            'pct': round(float(amount) / float(pay_total_sum) * 100, 1) if pay_total_sum else 0,
        }
        for method, amount in sorted(payment_totals.items(), key=lambda kv: (-kv[1], kv[0] or ''))
        if method
    ]

    # Top products bought by this customer (by spend when allowed, else units).
    stats_list = list(product_stats.values())
    if show_sales_sensitive:
        stats_list.sort(key=lambda s: (s['spend'], s['qty']), reverse=True)
        max_metric = max((s['spend'] for s in stats_list), default=Decimal('0.00'))
    else:
        stats_list.sort(key=lambda s: (s['qty'], s['spend']), reverse=True)
        max_metric = max((s['qty'] for s in stats_list), default=0)
    top_products = []
    for stats in stats_list[:8]:
        metric = stats['spend'] if show_sales_sensitive else stats['qty']
        top_products.append({
            'product': stats['product'],
            'name': stats['name'],
            'image_url': stats['image_url'],
            'qty': stats['qty'],
            'spend': stats['spend'],
            'bar': round(float(metric) / float(max_metric) * 100, 1) if max_metric else 0,
        })

    # Purchase cadence KPIs.
    cadence = {'since': None, 'avg_gap_days': None, 'orders_per_month': None}
    if order_dts:
        first_dt = min(order_dts)
        last_dt = max(order_dts)
        cadence['since'] = first_dt
        if total_orders > 1:
            span_days = (last_dt - first_dt).days
            cadence['avg_gap_days'] = round(span_days / (total_orders - 1), 1)
            span_months = (last_dt.year - first_dt.year) * 12 + (last_dt.month - first_dt.month) + 1
            cadence['orders_per_month'] = round(total_orders / span_months, 1) if span_months else None

    today = timezone.now().date()
    ar_qs = scope_sales_by_store(
        ARInvoice.objects.filter(customer=customer).order_by('-created_at'),
        active_store, store_is_all,
    )

    if ar_qs.exists():
        agg = ar_qs.aggregate(
            total_due=Sum('total_amount'),
            total_paid=Sum('amount_paid'),
        )
        total_due = agg['total_due'] or Decimal('0.00')
        total_paid = agg['total_paid'] or Decimal('0.00')
    else:
        total_due = total_paid = Decimal('0.00')

    ar_totals = {
        'total_due': total_due,
        'total_paid': total_paid,
        'balance': total_due - total_paid,
    }

    ar_list = []
    for inv in ar_qs:
        inv.balance_val = inv.balance
        inv.is_overdue = bool(inv.due_date and inv.balance_val > 0 and inv.due_date < today)
        ar_list.append(inv)

    ar_open = [inv for inv in ar_list if inv.balance_val > 0]
    show_ar = show_sensitive and (ar_totals['balance'] > 0 and len(ar_open) > 0)

    ar_counts = {
        'unpaid': sum(1 for inv in ar_open if inv.status == 'unpaid'),
        'partial': sum(1 for inv in ar_open if inv.status == 'partial'),
        'paid': sum(1 for inv in ar_list if inv.status == 'paid'),
    }
    ar_overdue = {'count': sum(1 for inv in ar_open if inv.is_overdue)}
    ar_next_due = scope_sales_by_store(
        ARInvoice.objects
        .filter(customer=customer, status__in=['unpaid', 'partial'], due_date__isnull=False)
        .order_by('due_date'),
        active_store, store_is_all,
    ).first()
    last_order_at = orders_qs.first().created_at if total_orders else None
    average_order_value = (
        (total_spent / total_orders).quantize(Decimal('0.01'))
        if total_orders else Decimal('0.00')
    )

    from .services.wholesale_discount import last_discount
    from .models import CustomerAccount
    from .services.contacts import whatsapp_url
    from urllib.parse import quote as url_quote
    portal_account = CustomerAccount.objects.filter(customer=customer).first()
    portal_link = ''
    if request.session.get('portal_link_for') == customer.pk:
        portal_link = request.session.pop('portal_link', '')
        request.session.pop('portal_link_for', None)
    portal_whatsapp = ''
    if portal_link and whatsapp_url(customer.phone):
        text = f'Olá! Aqui está o link para entrar no nosso catálogo grossista: {portal_link}'
        portal_whatsapp = f'{whatsapp_url(customer.phone)}?text={url_quote(text)}'
    return render(request, 'stock/customer_detail.html', {
        'portal_account': portal_account,
        'portal_link': portal_link,
        'portal_whatsapp': portal_whatsapp,
        'customer': customer,
        'wholesale_discount': last_discount(customer.id) if customer.is_revenda else None,
        'month_blocks': month_blocks,
        'spend_trend': spend_trend,
        'payment_mix': payment_mix,
        'top_products': top_products,
        'cadence': cadence,
        'range_key': range_key,
        'range_label': range_label,
        'range_active': bool(range_start or range_end),
        'start_date': range_start.isoformat() if range_start else '',
        'end_date': range_end.isoformat() if range_end else '',
        'total_spent': total_spent,
        'total_items': total_items,
        'total_orders': total_orders,
        'total_profit': total_profit,
        'largest_order_total': largest_order_total,
        'average_order_value': average_order_value,
        'last_order_at': last_order_at,
        'show_sensitive': show_sensitive,
        'show_sales_sensitive': show_sales_sensitive,
        'show_profit': show_profit,
        'show_ar': show_ar,
        'ar_totals': ar_totals,
        'ar_counts': ar_counts,
        'ar_overdue': ar_overdue,
        'ar_next_due': ar_next_due,
        'ar_open': ar_open,
    })


@login_required
@manager_required
def edit_customer_view(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id)

    if request.method == 'POST':
        form = CustomerForm(request.POST, instance=customer)
        if form.is_valid():
            form.save()
            return redirect('customer_detail', customer_id=customer.id)
    else:
        form = CustomerForm(instance=customer)

    return render(request, 'stock/edit_customer.html', {
        'form': form,
        'customer': customer
    })


@login_required
@manager_required
def delete_customer(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    has_sales = Sale.objects.filter(customer=customer).exists()

    if has_sales:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'message': 'Cannot delete: this customer has sales records.'})
        messages.error(request, 'Cannot delete: this customer has sales records.')
        return redirect('customer_detail', customer_id=pk)

    if request.method == 'POST':
        name = customer.name
        customer.delete()
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': f'Customer "{name}" deleted.'})
        messages.success(request, f'Customer "{name}" deleted.')
        return _back_to(request, 'customer_search', avoid=(reverse('customer_detail', args=[pk]),))
