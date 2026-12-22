"""Products: the list, the page, adding, editing, prices and their search."""
import json
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    Case, Count, DateTimeField, F, IntegerField, OuterRef, Q, Subquery, Sum, Value, When,
)
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import ProductForm
from .models import (
    Brand, Category, Concentration, Product, ProductImage, ProductType, Purchase, Sale, StockAdjustmentLog,
    Store,
)
from .models.catalog import FORM_KINDS, GENERAL, PERFUME
from .permissions import has_manager_access, has_sales_sensitive_access, manager_required
from .services.availability import product_ids_on_order
from .services.product_contents import product_page_links
from .services.product_display import PT_AVAILABILITY, get_catalog_availability_parts, get_product_image_url
from .services.product_search import product_search_q
from .services.profit import sale_profit_map_for_sale_ids
from .services.stock_ledger import build_stock_ledger
from .services.wholesale_discount import discount_applies
from .stores import resolve_active_store, scope_products_by_store
from .view_helpers import _back_to, _lookup_scope, _price, category_with_descendants, page_with_focus


def build_brand_series_map():
    mapping = {}
    for brand in Brand.objects.order_by('name').prefetch_related('series'):
        mapping[str(brand.id)] = [
            {'id': series.id, 'name': series.name}
            for series in brand.series.all().order_by('name')
        ]
    return mapping


def build_type_rules():
    """``{code: rules}`` so the product form reshapes without a round trip."""
    return {t.code: {'word': t.name_word, 'conc': t.takes_concentration,
                     'volume': t.takes_volume, 'scent': t.shows_scent_details,
                     'contents': t.has_contents, 'gift': t.is_gift}
            for t in ProductType.all_cached()}


def build_brand_catalog():
    catalog = []
    for brand in Brand.objects.order_by('name'):
        catalog.append({
            'id': brand.id,
            'name': brand.name,
        })
    return catalog


def annotate_catalog_metrics(queryset):
    stock_subquery = (
        Purchase.objects
        .filter(product=OuterRef('pk'))
        .values('product')
        .annotate(total=Sum('remaining'))
        .values('total')[:1]
    )
    sold_subquery = (
        Sale.objects
        .filter(product=OuterRef('pk'))
        .values('product')
        .annotate(total=Sum('quantity'))
        .values('total')[:1]
    )

    return queryset.annotate(
        image_count=Count('images', distinct=True),
        total_stock=Coalesce(Subquery(stock_subquery, output_field=IntegerField()), Value(0)),
        total_sold=Coalesce(Subquery(sold_subquery, output_field=IntegerField()), Value(0)),
    )


@login_required
def product_list_view(request):
    show_sales_sensitive = has_sales_sensitive_access(request.user)
    query = request.GET.get('q', '').strip()
    selected_category = request.GET.get('category')
    selected_brand = request.GET.get('brand')
    stock_status = (request.GET.get('stock_status') or '').strip()
    sort_by = (request.GET.get('sort') or 'latest').strip()
    active_store, _is_all = resolve_active_store(request)
    from .services.store_stock import active_stores
    # in one shop the stock column, its filters and its sort are that shop's
    stock_store = None if _is_all or len(active_stores()) < 2 else active_store
    state = get_filtered_product_list_state(
        show_sales_sensitive=show_sales_sensitive,
        query=query,
        selected_category=selected_category,
        selected_brand=selected_brand,
        stock_status=stock_status,
        sort_by=sort_by,
        store=active_store,
        stock_store=stock_store,
        **product_list_extras(request),
    )

    products_qs = state['products_qs']
    categories = state['categories']
    brand_options = state['brand_options']
    selected_category_int = state['selected_category']
    selected_brand_id = state['selected_brand']
    sort_by = state['sort_by']
    active_filter_labels = state['active_filter_labels']

    total_types = products_qs.count()
    in_stock_types = products_qs.filter(list_stock__gt=0).count()

    paginator = Paginator(products_qs, 10)
    page_obj = paginator.get_page(page_with_focus(request, products_qs, 10))

    from .services.low_stock import in_transit_quantities
    from .services.store_stock import shop_split
    transit = in_transit_quantities(p.id for p in page_obj)
    here, here_is_all = resolve_active_store(request)
    split = shop_split([p.id for p in page_obj], here=None if here_is_all else here)
    for p in page_obj:
        p.shop_split = split.get(p.id, [])
        p.shop_here = next((s for s in p.shop_split if s['here']), None)
        p.shop_others = [s for s in p.shop_split if not s['here']]
        p.display_price = p.default_price
        p.primary_image_url = get_product_image_url(p)
        p.in_transit = transit.get(p.id, 0)
    if state['info']:
        from django.db.models import prefetch_related_objects
        from .services.scent_info import missing_parts
        prefetch_related_objects(list(page_obj), 'fragrance_families', 'scent_source__fragrance_families')
        for p in page_obj:
            p.missing = missing_parts(p)
    can_manage = has_manager_access(request.user)
    if can_manage:
        from .services.scent_info import incomplete_count
        info_missing = incomplete_count()
    else:
        info_missing = 0

    total_stock = sum(p.list_stock for p in page_obj)
    query_params = request.GET.copy()
    query_params.pop('page', None)
    context = {
        'products': page_obj,
        'page_obj': page_obj,
        'query': query,
        'categories': categories,
        'brands': brand_options,
        'selected_category': selected_category_int,
        'selected_brand': selected_brand_id,
        'stock_status': stock_status,
        'sort_by': sort_by,
        'total_types': total_types,
        'in_stock_types': in_stock_types,
        'total_stock': total_stock,
        'filter_querystring': query_params.urlencode(),
        'active_filter_labels': active_filter_labels,
        'filters_on': bool(selected_brand_id or stock_status or state['concentration'] or state['gender']
                           or state['info']) or sort_by != 'latest',
        'info': state['info'],
        'info_missing': info_missing,
        'perfume_type': state['perfume_type'],
        'concentration': state['concentration'],
        'gender': state['gender'],
        'type_tabs': [{'value': t.code, 'label': t.name_word or t.name, 'n': state['type_counts'][t.code]}
                      for t in ProductType.all_cached() if state['type_counts'].get(t.code)],
        'type_total': sum(state['type_counts'].values()),
        'concentrations': Concentration.objects.order_by('sort_order', 'name'),
        'genders': [c for c in Product.GENDER_CHOICES if c[0]],
        'can_manage': can_manage,
        'show_sales_sensitive': show_sales_sensitive,
        'export_defaults': {
            'price_mode': 'retail',
            'only_in_stock': stock_status == 'in_stock',
            'include_images': True,
        },
        'shopify_export_defaults': {
            'only_in_stock': stock_status == 'in_stock',
        },
    }
    return render(request, 'stock/product_list.html', context)


def product_list_extras(request):
    """The product list's newer filters, read the same way by the page and
    both exports: type, concentration and who it is for."""
    return {
        'perfume_type': (request.GET.get('type') or '').strip(),
        'concentration': (request.GET.get('conc') or '').strip(),
        'gender': (request.GET.get('gender') or '').strip(),
        'info': (request.GET.get('info') or '').strip(),
    }


def get_filtered_product_list_state(*, show_sales_sensitive, query, selected_category, selected_brand, stock_status, sort_by, store=None,
                                    perfume_type='', concentration='', gender='', stock_store=None, info=''):
    """``stock_store``: the stock filters and sorts count that shop's units
    (``list_stock``); without it, both shops together (as exports need)."""
    recent_sales_start = timezone.now() - timedelta(days=30)
    stock_subquery = (
        Purchase.objects
        .filter(product=OuterRef('pk'))
        .values('product')
        .annotate(total=Sum('remaining'))
        .values('total')[:1]
    )
    total_sales_subquery = (
        Sale.objects
        .filter(product=OuterRef('pk'))
        .values('product')
        .annotate(total=Sum('quantity'))
        .values('total')[:1]
    )
    recent_sales_subquery = (
        Sale.objects
        .filter(product=OuterRef('pk'), date__gte=recent_sales_start)
        .values('product')
        .annotate(total=Sum('quantity'))
        .values('total')[:1]
    )
    last_sold_subquery = (
        Sale.objects
        .filter(product=OuterRef('pk'))
        .order_by('-date')
        .values('date')[:1]
    )

    products_qs = scope_products_by_store(Product.objects, store).annotate(
        total_stock=Coalesce(Subquery(stock_subquery, output_field=IntegerField()), Value(0), output_field=IntegerField()),
    )
    if stock_store is not None:
        shop_stock = (Purchase.objects.filter(product=OuterRef('pk'), store=stock_store)
                      .values('product').annotate(total=Sum('remaining')).values('total')[:1])
        products_qs = products_qs.annotate(
            list_stock=Coalesce(Subquery(shop_stock, output_field=IntegerField()), Value(0), output_field=IntegerField()))
    else:
        products_qs = products_qs.annotate(list_stock=F('total_stock'))
    if show_sales_sensitive:
        products_qs = products_qs.annotate(
            total_sold_qty=Coalesce(Subquery(total_sales_subquery, output_field=IntegerField()), Value(0), output_field=IntegerField()),
            recent_sold_qty=Coalesce(
                Subquery(recent_sales_subquery, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
            last_sold_at=Subquery(last_sold_subquery, output_field=DateTimeField()),
        )
    else:
        products_qs = products_qs.annotate(
            total_sold_qty=Value(0, output_field=IntegerField()),
            recent_sold_qty=Value(0, output_field=IntegerField()),
            last_sold_at=Value(None, output_field=DateTimeField()),
        )
    products_qs = (
        products_qs
        .select_related('category', 'brand_master', 'series_master', 'scent_source', 'concentration')
        .prefetch_related('images')
    )

    if query:
        products_qs = products_qs.filter(product_search_q(query))

    category_ids = category_with_descendants(selected_category)
    if category_ids:
        products_qs = products_qs.filter(category_id__in=category_ids)
    if concentration.isdigit():
        products_qs = products_qs.filter(concentration_id=int(concentration))
    if gender in dict(Product.GENDER_CHOICES):
        products_qs = products_qs.filter(Product.gender_q(gender))
    else:
        gender = ''
    if info == 'incomplete':
        from .services.scent_info import incomplete_q
        products_qs = products_qs.filter(incomplete_q())
    else:
        info = ''

    brand_options = (
        Brand.objects
        .filter(products__isnull=False)
        .order_by('name')
        .distinct()
    )
    if category_ids:
        brand_options = brand_options.filter(
            products__category_id__in=category_ids).distinct()

    selected_brand_id = None
    selected_brand_obj = None
    if selected_brand and str(selected_brand).isdigit():
        selected_brand_id = int(selected_brand)
        selected_brand_obj = Brand.objects.filter(id=selected_brand_id).first()
        if selected_brand_obj:
            products_qs = products_qs.filter(
                Q(brand_master_id=selected_brand_id) |
                Q(brand__iexact=selected_brand_obj.name)
            )

    if stock_status == 'in_stock':
        products_qs = products_qs.filter(list_stock__gt=0)
    elif stock_status == 'low_stock':
        products_qs = products_qs.filter(list_stock__gt=0, list_stock__lte=5)
    elif stock_status == 'out_of_stock':
        products_qs = products_qs.filter(list_stock__lte=0)

    # Counted before the type itself is applied, so every type tab shows its own number.
    type_counts = dict(Product.objects.filter(id__in=products_qs.values('id'))
                       .values_list('product_type').annotate(n=Count('id')).order_by())
    if perfume_type in {t.code for t in ProductType.all_cached()}:
        products_qs = products_qs.filter(product_type=perfume_type)
    else:
        perfume_type = ''

    allowed_sort_options = {'latest', 'name_asc', 'name_desc', 'stock_desc', 'stock_asc', 'price_desc', 'price_asc'}
    if show_sales_sensitive:
        allowed_sort_options.update({'sales_desc', 'sales_asc', 'recent_sales_desc'})
    if sort_by not in allowed_sort_options:
        sort_by = 'latest'

    sort_options = {
        'latest': ['-id'],
        'name_asc': ['brand', 'model', 'name', 'id'],
        'name_desc': ['-brand', '-model', '-name', '-id'],
        'stock_desc': ['-list_stock', 'brand', 'model', 'name'],
        'stock_asc': ['list_stock', 'brand', 'model', 'name'],
        'sales_asc': ['total_sold_qty', 'recent_sold_qty', 'brand', 'model', 'name'],
        'sales_desc': ['-total_sold_qty', '-recent_sold_qty', 'brand', 'model', 'name'],
        'recent_sales_desc': ['-recent_sold_qty', '-total_sold_qty', 'brand', 'model', 'name'],
        'price_desc': ['-default_price', 'brand', 'model', 'name'],
        'price_asc': ['default_price', 'brand', 'model', 'name'],
    }
    # Bell off and sold out: after all the others, whatever the sort. A product
    # with the bell off but stock left keeps its place.
    products_qs = (products_qs
                   .annotate(stepped_back=Case(When(restock=False, total_stock__lte=0, then=Value(1)),
                                               default=Value(0), output_field=IntegerField()))
                   .order_by('stepped_back', *sort_options.get(sort_by, sort_options['latest'])))

    # Only the top-level categories are offered as filter chips: twelve chips
    # is not a filter, it is a wall. Picking one covers everything beneath it.
    categories = Category.objects.filter(parent__isnull=True).order_by('name')

    active_filter_labels = []
    if query:
        active_filter_labels.append({'label': f'Search: {query}'})
    if selected_category and str(selected_category).isdigit():
        category_obj = Category.objects.filter(id=int(selected_category)).first()
        if category_obj:
            active_filter_labels.append({'label': f'Category: {category_obj.name}'})
    if selected_brand_obj:
        active_filter_labels.append({'label': f'Brand: {selected_brand_obj.name}'})
    if stock_status:
        stock_label_map = {
            'in_stock': 'In stock',
            'low_stock': 'Low stock',
            'out_of_stock': 'Out of stock',
        }
        active_filter_labels.append({'label': f'Stock: {stock_label_map.get(stock_status, stock_status)}'})

    sort_label_map = {
        'latest': 'Latest added',
        'name_asc': 'Name A-Z',
        'stock_desc': 'Stock high to low',
        'sales_desc': 'Best selling',
        'recent_sales_desc': 'Best selling 30 days',
        'price_desc': 'Retail price high to low',
        'price_asc': 'Retail price low to high',
    }
    active_filter_labels.append({'label': f'Sort: {sort_label_map.get(sort_by, "Latest added")}'})

    return {
        'products_qs': products_qs,
        'categories': categories,
        'brand_options': brand_options,
        'selected_category': int(selected_category) if selected_category and str(selected_category).isdigit() else None,
        'selected_brand': selected_brand_id,
        'selected_brand_obj': selected_brand_obj,
        'stock_status': stock_status,
        'sort_by': sort_by,
        'active_filter_labels': active_filter_labels,
        'type_counts': type_counts,
        'perfume_type': perfume_type,
        'concentration': concentration,
        'gender': gender,
        'info': info,
    }


@login_required
@manager_required
@require_POST
def create_category(request):
    """Add a category, or a subcategory, from the add-product page.

    The shop decides what it sells, so new kinds of goods must not need a
    developer. A subcategory inherits its parent's form kind and its Shopify
    setting, which is almost always what is meant - "Minis" under Perfumes is
    a perfume, and goes to the storefront with them.
    """
    name = (request.POST.get('name') or '').strip()
    parent_id = (request.POST.get('parent') or '').strip()
    form_kind = (request.POST.get('form_kind') or '').strip()

    if not name:
        return JsonResponse({'ok': False, 'error': 'Give the category a name.'}, status=400)
    if len(name) > 50:
        return JsonResponse({'ok': False, 'error': 'Name is too long (50 characters).'},
                            status=400)

    parent = None
    if parent_id.isdigit():
        parent = Category.objects.filter(pk=int(parent_id)).first()
        if parent is None:
            return JsonResponse({'ok': False, 'error': 'That parent no longer exists.'},
                                status=400)

    # Two categories with the same name under the same parent are
    # indistinguishable at the till, so reuse rather than duplicate.
    existing = Category.objects.filter(name__iexact=name, parent=parent).first()
    if existing is not None:
        return JsonResponse({'ok': False, 'error': f'"{existing.name}" already exists.',
                             'id': existing.id}, status=409)

    if parent is not None:
        category = Category.objects.create(
            name=name, parent=parent,
            form_kind=parent.effective_form_kind,
            sync_to_shopify=parent.sync_to_shopify)
    else:
        valid = {choice for choice, _label in FORM_KINDS}
        category = Category.objects.create(
            name=name,
            form_kind=form_kind if form_kind in valid else GENERAL,
            sync_to_shopify=(form_kind == PERFUME))

    return JsonResponse({
        'ok': True,
        'id': category.id,
        'name': category.name,
        'kind': category.effective_form_kind,
        'parent': parent.id if parent else None,
    })


def build_category_picker():
    """Top-level categories, each with its subcategories, for the first step.

    Picking a top-level category with subcategories opens a second row; one
    without them is the whole answer. The parent itself stays selectable as
    "Other <parent>" for goods that fit no subcategory.
    """
    picker = []
    parents = (Category.objects
               .filter(parent__isnull=True)
               .prefetch_related('category_set')
               .order_by('name'))
    for parent in parents:
        children = list(parent.category_set.order_by('name'))
        entry = {
            'id': parent.id,
            'name': parent.name,
            'kind': parent.effective_form_kind,
            'children': [{'id': c.id, 'name': c.name, 'kind': c.effective_form_kind}
                         for c in children],
        }
        if children:
            entry['children'].append({
                'id': parent.id,
                'name': f'Other {parent.name.lower()}',
                'kind': parent.effective_form_kind,
            })
        picker.append(entry)
    return picker


def build_category_kind_map():
    """``{category_id: form_kind}`` so the page can reshape without a round trip."""
    return {str(c.id): c.effective_form_kind
            for c in Category.objects.select_related('parent')}


@login_required
@manager_required
def add_product_view(request):
    code = request.GET.get('type') or request.POST.get('product_type') or ''
    add_type = ProductType.objects.select_related('default_category').filter(code=code).first()
    if request.method != 'POST' and add_type is None:
        return render(request, 'stock/add_product_type.html', {'types': ProductType.all_cached()})

    if request.method == 'POST':
        form = ProductForm(request.POST, can_edit_prices=has_manager_access(request.user), add_type=add_type)
        if form.is_valid():
            product = form.save()
            for img in request.FILES.getlist('images'):
                ProductImage.objects.create(product=product, image=img)
            return redirect('product_detail', pk=product.pk)
    else:
        category = add_type.default_category or (
            Category.objects.filter(parent__isnull=True, form_kind=PERFUME).order_by('id').first())
        form = ProductForm(initial={'category': category.id if category else None, 'product_type': add_type.code},
                           can_edit_prices=has_manager_access(request.user), add_type=add_type)
    return render(request, 'stock/add_product.html', {
        'form': form,
        'add_type': add_type,
        'category_groups': build_category_picker(),
        'category_kind_json': json.dumps(build_category_kind_map()),
        'brand_series_map_json': json.dumps(build_brand_series_map()),
        'brand_catalog_json': json.dumps(build_brand_catalog()),
        'type_rules': build_type_rules(),
    })


@login_required
def product_detail_view(request, pk):
    product = get_object_or_404(
        Product.all_objects.select_related('category', 'brand_master', 'series_master').prefetch_related('images'),
        pk=pk
    )

    purchases = product.purchase_set.select_related('supplier').order_by('-date')
    from .services.store_stock import merge_batches
    purchase_lines = merge_batches(purchases, by='received')
    # the last three months show, older purchases fold away
    today = timezone.localdate()
    back = today.month - 3
    since = today.replace(year=today.year + (back - 1) // 12, month=(back - 1) % 12 + 1, day=1)
    purchases_recent = [p for p in purchase_lines if timezone.localtime(p.date).date() >= since]
    purchases_older = purchase_lines[len(purchases_recent):]

    # Sales History on this page shows only the last 30 days; the rest lives on the
    # dedicated product sales-history page (linked via full_sales_url).
    sales_base = (
        product.sale_set
        .annotate(business_at=Coalesce('order__created_at', 'date'))
        .select_related('customer', 'order', 'order__store', 'store', 'order__customer')
        .order_by('-business_at', '-id')
    )
    sales_total_count = sales_base.count()
    recent_cutoff = timezone.localdate() - timedelta(days=30)
    sales = list(sales_base.filter(business_at__date__gte=recent_cutoff))
    for sale in sales:
        shop = (sale.order.store if sale.order else None) or sale.store
        sale.shop_label = shop.name.split()[0] if shop else ''
    sales_more = sales_total_count - min(len(sales), 10)
    full_sales_url = f"{reverse('product_sales_history')}?product={product.id}"

    total_stock = sum(p.remaining for p in purchases if p.remaining > 0)
    from .services.low_stock import in_transit_quantities
    from .services.reorder import days_left
    from .services.sales_bars import by_week
    in_transit = in_transit_quantities([product.id]).get(product.id, 0)
    sold_total = product.sale_set.aggregate(q=Sum('quantity'))['q'] or 0
    sold_30d = (product.sale_set.filter(date__gte=timezone.now() - timedelta(days=30))
                .aggregate(q=Sum('quantity'))['q'] or 0)
    fifo_purchase = product.purchase_set.filter(remaining__gt=0).order_by('date').first()
    fifo_price = fifo_purchase.cost_price if fifo_purchase else None

    # Per-supplier cost comparison/trend (purchases is ordered -date, so first seen = latest);
    # a delivery split between the shops counts once.
    supplier_cost_map = {}
    for p in purchase_lines:
        entry = supplier_cost_map.setdefault(p.supplier_id, {
            'supplier_id': p.supplier_id,
            'name': p.supplier.name if p.supplier else 'No supplier',
            'batches': 0, 'units': 0, 'costs': [],
            'last_cost': None, 'last_date': None,
        })
        entry['batches'] += 1
        entry['units'] += p.quantity
        if p.cost_price is not None:
            entry['costs'].append(p.cost_price)
        if entry['last_date'] is None:
            entry['last_cost'] = p.cost_price
            entry['last_date'] = p.date

    supplier_costs = []
    for entry in supplier_cost_map.values():
        costs = entry.pop('costs')
        entry['min_cost'] = min(costs) if costs else None
        entry['max_cost'] = max(costs) if costs else None
        entry['avg_cost'] = (sum(costs) / len(costs)) if costs else None
        supplier_costs.append(entry)
    supplier_costs.sort(key=lambda e: (e['last_cost'] is None, e['last_cost'] or Decimal('0.00')))

    priced = [e for e in supplier_costs if e['last_cost'] is not None]
    cheapest_supplier_id = min(priced, key=lambda e: e['last_cost'])['supplier_id'] if len(priced) > 1 else None

    is_manager = has_manager_access(request.user)
    # The full reconstructed Stock Ledger lives on the dedicated /sales-history/
    # page (merged with sales detail); the product page just links there.
    # A body mist linked to its perfume shows the scent it reads from there.
    is_perfume = bool((product.category and 'perfum' in (product.category.name or '').lower())
                      or product.scent_source_id)

    from .services.store_stock import shop_split
    return render(request, 'stock/product_detail.html', {
        'product': product,
        'links': product_page_links(product),
        'shop_split': shop_split([product.id]).get(product.id, []),
        'purchases': purchases_recent,
        'purchases_older': purchases_older,
        'sales': sales,
        'sales_more': sales_more,
        'weekly': by_week(product.sale_set.filter(is_sample=False), timezone.localdate()),
        'lasts': days_left(product.id),
        'full_sales_url': full_sales_url,
        'total_stock': total_stock,
        'in_transit': in_transit,
        'sold_total': sold_total,
        'sold_30d': sold_30d,
        'fifo_price': fifo_price,
        'supplier_costs': supplier_costs,
        'cheapest_supplier_id': cheapest_supplier_id,
        'show_sensitive': is_manager,
        # The perfume rows (volume, notes, family) mean nothing for other
        # goods; shown there they would all read "-".
        'is_perfume': is_perfume,
        'show_sales_sensitive': has_sales_sensitive_access(request.user),
    })


@login_required
def product_sales_history_view(request):
    """Dedicated, deep sales page for one product: search by name, then show the
    complete sales detail (store / date-time / order / customer / qty / price /
    payment / profit*) plus the full stock ledger and per-store / per-month rollups."""
    if not has_manager_access(request.user):
        return redirect('sales_records')

    q = request.GET.get('q', '').strip()
    product_id = request.GET.get('product', '').strip()
    start_str = request.GET.get('start_date', '').strip()
    end_str = request.GET.get('end_date', '').strip()
    store_id = request.GET.get('store', '').strip()
    show_profit = bool(getattr(request.user, 'is_superuser', False))
    payment_labels = dict(Sale.PAYMENT_METHOD_CHOICES)

    context = {
        'q': q,
        'show_profit': show_profit,
        'stores': Store.objects.order_by('name'),
        'selected_store_id': store_id,
        'start_date': start_str,
        'end_date': end_str,
    }

    product = None
    if product_id.isdigit():
        product = (
            Product.objects.filter(pk=int(product_id))
            .select_related('category', 'brand_master').prefetch_related('images').first()
        )

    if not product:
        matches = []
        if q:
            matches = list(
                Product.objects.filter(product_search_q(q)).annotate(sold=Coalesce(Sum('sale__quantity'), 0)).order_by('brand', 'name')[:50]
            )
        context['matches'] = matches
        return render(request, 'stock/product_sales_history.html', context)

    context['product'] = product
    ledger = build_stock_ledger(product)
    context['stock_ledger'] = ledger
    context['ledger_detailed'] = True  # merged Sales Detail + Stock Ledger view
    context['on_hand'] = sum(p.remaining for p in product.purchase_set.all())

    # Profit for the whole ledger (every sale, unfiltered) computed once and reused
    # both for the merged ledger rows and the filtered KPI totals below.
    ledger_sale_ids = [e['id'] for e in ledger['events'] if e['kind'] == 'sale']
    profit_map = sale_profit_map_for_sale_ids(ledger_sale_ids) if show_profit else {}
    if show_profit:
        for e in ledger['events']:
            if e['kind'] == 'sale':
                e['profit'] = profit_map.get(e['id'], {}).get('profit')

    sales_qs = (
        Sale.objects.filter(product=product)
        .annotate(business_at=Coalesce('order__created_at', 'date'))
        .select_related('order', 'order__store', 'order__customer', 'customer', 'store')
        .order_by('-business_at', '-id')
    )

    def _parse(s):
        try:
            return datetime.strptime(s, '%Y-%m-%d').date()
        except Exception:
            return None

    sd, ed = _parse(start_str), _parse(end_str)
    if sd:
        sales_qs = sales_qs.filter(business_at__date__gte=sd)
    if ed:
        sales_qs = sales_qs.filter(business_at__date__lte=ed)
    if store_id.isdigit():
        sid = int(store_id)
        sales_qs = sales_qs.filter(Q(order__store_id=sid) | Q(order__isnull=True, store_id=sid))

    sales = list(sales_qs)

    rows, store_agg, month_agg, order_ids = [], {}, {}, set()
    total_qty, total_rev, total_profit = 0, Decimal('0.00'), Decimal('0.00')
    for s in sales:
        order = s.order
        line_total = (s.unit_price or Decimal('0.00')) * s.quantity
        store = order.store if (order and order.store_id) else s.store
        store_name = store.name if store else '—'
        cust = order.customer if (order and order.customer_id) else s.customer
        at = timezone.localtime(s.business_at) if s.business_at else None
        profit = profit_map.get(s.id, {}).get('profit', Decimal('0.00')) if show_profit else Decimal('0.00')
        rows.append({
            'at': at,
            'store': store_name,
            'order_id': order.id if order else None,
            'detail_url': reverse('sale_order_detail', args=[order.id]) if order else None,
            'customer': cust.name if cust else 'Walk-in / No customer',
            'customer_url': reverse('customer_detail', args=[cust.id]) if cust else None,
            'qty': s.quantity,
            'unit_price': s.unit_price,
            'line_total': line_total,
            'payment': payment_labels.get(s.payment_method, (s.payment_method or 'Other').title()),
            'profit': profit,
            'affects_stock': order.affects_stock if order else True,
        })
        total_qty += s.quantity
        total_rev += line_total
        total_profit += profit
        order_ids.add(order.id if order else f'legacy-{s.id}')
        st = store_agg.setdefault(store_name, {'qty': 0, 'rev': Decimal('0.00')})
        st['qty'] += s.quantity
        st['rev'] += line_total
        if at:
            mm = month_agg.setdefault(at.strftime('%Y-%m'), {'qty': 0, 'rev': Decimal('0.00')})
            mm['qty'] += s.quantity
            mm['rev'] += line_total

    context.update({
        'rows': rows,
        'total_qty': total_qty,
        'total_rev': total_rev,
        'total_profit': total_profit,
        'order_count': len(order_ids),
        'avg_unit': (total_rev / total_qty) if total_qty else Decimal('0.00'),
        'store_breakdown': sorted(
            ({'store': k, **v} for k, v in store_agg.items()), key=lambda r: -r['rev']),
        'month_breakdown': sorted(
            ({'month': k, **v} for k, v in month_agg.items()), key=lambda r: r['month'], reverse=True),
        'first_sale': rows[-1]['at'] if rows else None,
        'last_sale': rows[0]['at'] if rows else None,
    })
    return render(request, 'stock/product_sales_history.html', context)


@login_required
@manager_required
def edit_product_view(request, pk):
    product = get_object_or_404(
        Product.objects.select_related('category', 'brand_master', 'series_master'),
        pk=pk
    )

    if request.method == 'POST':
        form = ProductForm(request.POST, request.FILES, instance=product,
                           can_edit_prices=has_manager_access(request.user))
        if form.is_valid():
            form.save()

            # ✅ 同时兼容 images / images[] 两种 name
            new_files = []
            new_files.extend(request.FILES.getlist('images'))
            new_files.extend(request.FILES.getlist('images[]'))

            saved_count = 0
            for f in new_files:
                if not f or not getattr(f, 'size', 0):
                    continue
                ProductImage.objects.create(product=product, image=f)
                saved_count += 1

            if saved_count:
                messages.success(request, f"Product saved. {saved_count} image(s) uploaded.")
            else:
                # 如果用户确实选择了文件，但后端没接到，多半是前端 name/表单问题
                if request.POST.get('had_image_selected') == '1':
                    messages.warning(
                        request,
                        "Product saved, but no images were received. Please re-select the files and try again."
                    )
                else:
                    messages.success(request, "Product saved.")

            # ✅ 保留当前 URL 上的查询串（包含 page、q、category 等）
            qs = request.META.get('QUERY_STRING', '')
            detail_url = reverse('product_detail', args=[pk])
            if qs:
                detail_url = f"{detail_url}?{qs}"
            return redirect(detail_url)
        else:
            messages.error(request, "Please fix the highlighted fields.")
    else:
        form = ProductForm(instance=product, can_edit_prices=has_manager_access(request.user))

    images = product.images.all()
    purchases = product.purchase_set.select_related('store', 'supplier').order_by('-date')
    purchase_count = product.purchase_set.count()
    from .services.store_stock import active_stores, merge_batches, shop_split
    shops = active_stores()
    shop_moves = [{'value': f'{a.id}-{b.id}', 'label': f'{a.name} → {b.name}'}
                  for a in shops for b in shops if a.id != b.id]
    # Stock batches: a purchase per row, each shop's batches side by side; rows
    # still holding stock (and the three newest) show, sold-out older ones fold.
    columns = shops if len(shops) > 1 else []
    batch_lines = merge_batches(purchases, by='store')
    for n, line in enumerate(batch_lines):
        if columns:
            line.cells = [{'shop': s, 'batches': [b for b in line.parts if b.store_id == s.id]} for s in columns]
        else:
            line.cells = [{'shop': None, 'batches': line.parts}]
        for cell in line.cells:
            cell['left'] = sum(b.remaining for b in cell['batches'])
            cell['had'] = sum(b.quantity for b in cell['batches'])
            cell['ids'] = ','.join(str(b.id) for b in cell['batches'])
            cell['shop_id'] = cell['shop'].id if cell['shop'] else ""
        line.shown = line.remaining > 0 or n < 3
    batch_shown = [line for line in batch_lines if line.shown]
    batch_folded = [line for line in batch_lines if not line.shown]
    sale_count = product.sale_set.count()
    # total available stock (sum of remaining from all batches)
    total_stock = purchases.aggregate(s=Coalesce(Sum('remaining'), Value(0), output_field=IntegerField()))['s'] or 0

    return render(request, 'stock/edit_product.html', {
        'form': form,
        'category_kind_json': json.dumps(build_category_kind_map()),
        'product': product,
        'images': images,
        'purchases': purchases,
        'shop_moves': shop_moves,
        'batch_columns': columns,
        'adjust_reasons': StockAdjustmentLog.REASON_CHOICES,
        'batch_shown': batch_shown,
        'batch_folded': batch_folded,
        'shop_split': shop_split([product.id]).get(product.id, []),
        'total_stock': total_stock,
        'purchase_count': purchase_count,
        'sale_count': sale_count,
        'brand_series_map_json': json.dumps(build_brand_series_map()),
        'brand_catalog_json': json.dumps(build_brand_catalog()),
        'type_rules': build_type_rules(),
    })


@require_POST
@login_required
@manager_required
def toggle_restock(request, pk):
    """Switch a product's restock bell. Off keeps it out of low stock only."""
    from .services import low_stock
    product = get_object_or_404(Product, pk=pk)
    product.restock = not product.restock
    product.save(update_fields=['restock'])
    low_stock.forget()
    return JsonResponse({'id': product.id, 'restock': product.restock})


@require_POST
@login_required
@manager_required
def delete_product_view(request, pk):
    """Delete a product from the catalogue without destroying the books.

    A hard delete used to cascade the product away, taking its purchase and
    sales rows (and any order left empty) with it — so past revenue and profit
    changed retroactively. Instead the product is archived: it disappears from
    every catalogue view, search, scan and Shopify sync, while its sales stay
    exactly as they were, so history and profit are untouched. Photos are
    removed since nothing displays them any more."""
    product = get_object_or_404(Product.all_objects, pk=pk)
    sale_count = product.sale_set.count()

    with transaction.atomic():
        for image in list(product.images.all()):
            if image.image:
                image.image.delete(save=False)
        product.images.all().delete()
        product.archived_at = timezone.now()
        product.save(update_fields=['archived_at'])

    note = (f' Its {sale_count} sales record{"s" if sale_count != 1 else ""} '
            f'and their profit are kept.') if sale_count else ''
    messages.success(request, f'Deleted "{product.display_name}".{note}')
    return _back_to(request, 'product_list', avoid=(reverse('product_detail', args=[pk]),))


@login_required
@manager_required
def product_prices_view(request):
    """Products -> Edit prices: many prices in one go, the changed rows saved
    together. A changed row is locked against auto pricing unless unticked."""
    from django.core.paginator import Paginator
    from .services.product_search import product_search_q
    errors = []
    if request.method == 'POST':
        changes = {}
        ids = {int(key.split('-')[-1]) for key in request.POST if key.startswith('was-wholesale-')}
        for pk in ids:
            row = {}
            for field, name in (('wholesale_price', 'wholesale'), ('default_price', 'retail')):
                if request.POST.get(f'{name}-{pk}') is None:
                    continue
                new, ok = _price(request.POST.get(f'{name}-{pk}'))
                was, _ = _price(request.POST.get(f'was-{name}-{pk}'))
                if not ok:
                    errors.append(f'Product #{pk}: "{request.POST.get(f"{name}-{pk}")}" is not a price.')
                elif new != was:
                    row[field] = new
            # The page sends the box; without it a changed price is locked.
            if f'was-lock-{pk}' in request.POST:
                lock = request.POST.get(f'lock-{pk}') == '1'
                if row or lock != (request.POST.get(f'was-lock-{pk}') == '1'):
                    row['price_locked'] = lock
            elif row:
                row['price_locked'] = True
            if row:
                changes[pk] = row
        if not errors:
            with transaction.atomic():
                for product in Product.objects.filter(pk__in=changes):
                    for field, value in changes[product.pk].items():
                        setattr(product, field, value)
                    # A save, as the edit page does: Shopify and the history follow it.
                    product.save(update_fields=list(changes[product.pk]))
            messages.success(request, f'Prices saved on {len(changes)} product{"" if len(changes) == 1 else "s"}.'
                             if changes else 'Nothing changed.')
            from django.utils.http import url_has_allowed_host_and_scheme
            nxt = request.POST.get('next') or ''
            if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
                return redirect(nxt)
            return redirect('product_prices')
    query = request.GET.get('q', '').strip()
    brand = request.GET.get('brand', '').strip()
    products = Product.objects.all()
    if query:
        products = products.filter(product_search_q(query))
    if brand:
        products = products.filter(brand__iexact=brand)
    products = products.select_related('concentration').order_by('brand', 'model', 'name', 'id')
    page_obj = Paginator(products, 50).get_page(request.GET.get('page'))
    costs = Product.fifo_cost_prices(p.id for p in page_obj)
    for product in page_obj:
        product.current_cost = costs[product.id]
    brands = sorted({b for b in Product.objects.values_list('brand', flat=True) if b}, key=str.lower)
    return render(request, 'stock/product_prices.html', {'page_obj': page_obj, 'query': query, 'brand': brand,
                                                         'brands': brands, 'errors': errors})


@require_POST
@login_required
@manager_required
def delete_product_image(request, image_id):
    image = get_object_or_404(ProductImage, id=image_id)
    product_id = image.product.id
    image.delete()

    # 若是 AJAX 请求，返回 JSON；否则跳转回编辑页
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True})
    return redirect('edit_product', pk=product_id)


@login_required
def products_autocomplete(request):
    from .pedido_views import pick_fields
    q = request.GET.get('q', '').strip()
    product_id = request.GET.get('product_id', '').strip()
    results = []
    matches = Product.objects.none()
    base_qs = _lookup_scope(
        request,
        Product.objects
        .select_related('brand_master', 'series_master')
        .prefetch_related('images'))

    if request.GET.get('exclude_mix') == '1':
        base_qs = base_qs.filter(is_mix=False)

    # Sold out means nothing to sell, so it is noise at the till - but only at
    # the till. Inbound asks the same endpoint for the whole catalogue
    # (?scope=stock), because receiving stock is exactly what you do for a
    # product you have none of.
    selling = request.GET.get('scope') != 'stock'

    # Annotated before the branch rather than inside the search, because every
    # caller now wants to know the stock: the till filters on it, and the quote
    # screen prints the same availability wording the catalogue uses.
    stock_left = (Purchase.objects
                  .filter(product=OuterRef('pk'))
                  .values('product')
                  .annotate(total=Sum('remaining'))
                  .values('total')[:1])
    base_qs = base_qs.annotate(
        stock_left=Coalesce(Subquery(stock_left, output_field=IntegerField()),
                            Value(0))
    )

    if product_id.isdigit():
        # Asked for by id, so the caller already knows which product it means -
        # reloading a till line, or opening an order correction whose products
        # may well have sold out since. Filtering here would make those lines
        # disappear, so the stock rule belongs on the search below, not here.
        matches = base_qs.filter(id=int(product_id))[:1]
    elif q:
        if selling:
            base_qs = base_qs.filter(stock_left__gt=0)
        text_match = product_search_q(q)
        # Best sellers first: whoever is at the till is usually reaching for
        # the thing that sells, and a dozen results ordered by brand buries it.
        # A subquery rather than a join, so the text filter above cannot
        # multiply rows and inflate the total.
        sold_total = (Sale.objects
                      .filter(product=OuterRef('pk'))
                      .values('product')
                      .annotate(total=Sum('quantity'))
                      .values('total')[:1])
        matches = (
            base_qs
            .filter(text_match)
            .distinct()
            .annotate(sold_total=Coalesce(Subquery(sold_total,
                                                   output_field=IntegerField()),
                                          Value(0)))
            .order_by('-sold_total', 'brand', 'model', 'name', 'spec', 'color')[:12]
        )

    matches = list(matches)
    # One query for the lot rather than one per row, and only when somebody is
    # actually going to read it.
    on_order_ids = product_ids_on_order() if matches else set()
    for p in matches:
        _label, state = get_catalog_availability_parts(
            int(getattr(p, 'stock_left', 0) or 0), on_order=p.id in on_order_ids)
        results.append({
            'id': p.id,
            'name': p.name,
            'stock_left': int(getattr(p, 'stock_left', 0) or 0),
            'availability': PT_AVAILABILITY.get(state, ''),
            'display_name': p.display_name,
            'scent_name': p.scent_name,
            'brand': p.brand or '',
            'model': p.model or '',
            'spec': p.spec or '',
            'color': p.color or '',
            'barcode': p.barcode,
            'retail_price': float(p.default_price) if p.default_price is not None else None,
            'wholesale_price': float(p.wholesale_price) if p.wholesale_price is not None else None,
            'discount_ok': discount_applies(p),
            'image_url': get_product_image_url(p),
            **pick_fields(p),
        })
    return JsonResponse({'results': results})
