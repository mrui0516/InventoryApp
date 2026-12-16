"""Stocktakes (services/stocktake.py). Everyone counts; managers start, review
and apply, as only they see stock figures at cost."""
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError
from django.db.models import Count, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .models import Category, Product, StockCount, Store
from .permissions import has_manager_access, manager_required
from .services import stocktake
from .stores import resolve_active_store, scope_sales_by_store


def _counts(request):
    store, is_all = resolve_active_store(request)
    return scope_sales_by_store(StockCount.objects.select_related('store', 'category', 'created_by', 'closed_by'),
                                store, is_all)


def _number(value):
    return int(value) if str(value or '').isdigit() else None


@login_required
def list_view(request):
    manager = has_manager_access(request.user)
    store, is_all = resolve_active_store(request)
    store = None if is_all else store
    shops = list(Store.objects.filter(is_active=True))
    if request.method == 'POST' and manager:
        shop = store or next((s for s in shops if s.pk == _number(request.POST.get('store'))), None)
        if shop is None:
            messages.error(request, 'Choose the shop to count.')
            return redirect('stocktakes')
        category = Category.objects.filter(pk=_number(request.POST.get('category'))).first()
        count = StockCount.objects.create(store=shop, category=category, created_by=request.user,
                                          brand=(request.POST.get('brand') or '').strip()[:100])
        return redirect('stocktake', pk=count.pk)
    counts = _counts(request).annotate(products=Count('lines'), units=Sum('lines__counted'))
    page = Paginator(counts.exclude(status=StockCount.OPEN), 30).get_page(request.GET.get('page'))
    return render(request, 'stock/stocktakes.html', {
        'open_counts': counts.filter(status=StockCount.OPEN), 'page_obj': page, 'manager': manager,
        'shops': [store] if store else shops, 'store': store, 'categories': Category.objects.order_by('name'),
        'brands': sorted({b for b in Product.objects.values_list('brand', flat=True) if b}, key=str.lower),
    })


@login_required
@never_cache
def count_view(request, pk):
    from .services.product_display import build_product_label, get_product_image_url
    count = get_object_or_404(_counts(request), pk=pk)
    if count.status != StockCount.OPEN:
        return redirect('stocktake_review', pk=pk) if has_manager_access(request.user) else redirect('stocktakes')
    rows = stocktake.rows(count)
    for row in rows:
        row['label'] = build_product_label(row['product'])
        row['image_url'] = get_product_image_url(row['product'])
    return render(request, 'stock/stocktake.html', {
        'count': count, 'rows': rows, 'manager': has_manager_access(request.user)})


@login_required
@require_POST
def line_api(request, pk):
    """``{product | barcode, add | units}`` -> ``{product, name, counted}``."""
    count = get_object_or_404(_counts(request), pk=pk)
    try:
        data = json.loads(request.body)
        products = stocktake.in_scope(count)
        barcode = str(data.get('barcode') or '').strip()
        product = (products.filter(pk=int(data['product'])) if data.get('product')
                   else products.filter(barcode=barcode or None)).first()
        if product is None:
            return JsonResponse({'error': f"{barcode or 'That product'} is not part of this stocktake."}, status=404)
        add, units = data.get('add'), data.get('units')
        total = stocktake.save_line(count, product, request.user, add=None if add is None else int(add),
                                    units=None if units in (None, '') else int(units))
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({'error': 'The quantity must be a whole number.'}, status=400)
    except OperationalError:
        return JsonResponse({'error': 'The database was busy. Not saved, please try again.'}, status=503)
    return JsonResponse({'product': product.pk, 'name': product.display_name, 'counted': total})


@login_required
@manager_required
@never_cache
def review_view(request, pk):
    from .services.product_display import build_product_label, get_product_image_url
    count = get_object_or_404(_counts(request), pk=pk)
    if request.method == 'POST':
        if 'cancel' in request.POST:
            if StockCount.objects.filter(pk=pk, status=StockCount.OPEN).update(
                    status=StockCount.CANCELLED, closed_by=request.user, closed_at=timezone.now()):
                messages.success(request, f'Stocktake #{pk} cancelled. Stock did not change.')
            return redirect('stocktakes')
        try:
            count = stocktake.apply(count, request.user, zero_uncounted=request.POST.get('zero') == '1')
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        except OperationalError:
            messages.error(request, 'The database was busy, so nothing was changed. Please try again.')
        else:
            messages.success(request, f'Stocktake #{pk} applied: {count.missing_units} missing, '
                                      f'{count.extra_units} extra.')
        return redirect('stocktake_review', pk=pk)
    is_open = count.status == StockCount.OPEN
    result = stocktake.review(count)
    for line in result['diffs']:
        line.label, line.image_url = build_product_label(line.product), get_product_image_url(line.product)
    for product in result['uncounted']:
        product.label = build_product_label(product)
    if not is_open:                     # what was really applied, at the cost of that day
        result.update({name: getattr(count, name) for name in
                       ('missing_units', 'missing_cost', 'extra_units', 'extra_cost')}, uncounted=[])
    return render(request, 'stock/stocktake_review.html', {'count': count, 'is_open': is_open, **result})
