"""Reorder (services/reorder.py): goods to move between the shops, then what to
buy from each supplier. Nothing is ordered here: the quantities open in Inbound,
where the order is checked, paid for and placed."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache

from .models import Product, Purchase, Supplier
from .permissions import manager_required
from .services import reorder
from .services.rules import rules

SESSION_KEY = 'reorder_to_inbound'


@login_required
@manager_required
@never_cache
def reorder_view(request):
    if request.method == 'POST':
        items = [[int(pid), min(int(qty), 1000)]
                 for pid, qty in zip(request.POST.getlist('product_id'), request.POST.getlist('quantity'))
                 if pid.isdigit() and qty.strip().isdigit() and int(qty) > 0]
        if not items:
            messages.error(request, 'Every quantity is 0: there is nothing to order.')
            return redirect('reorder')
        supplier = request.POST.get('supplier') or ''
        request.session[SESSION_KEY] = {'supplier': int(supplier) if supplier.isdigit() else None, 'items': items}
        return redirect(f"{reverse('inbound')}?reorder=1")
    from .services.cloudinary_urls import product_image_cdn_url
    from .services.low_stock import THUMB
    from .services.product_display import get_product_image_url
    data = reorder.suggestions()
    for group in [*data['moves'], *data['buys']]:
        for line in group['lines']:
            line['image_fallback'] = get_product_image_url(line['product'])
            line['image_url'] = product_image_cdn_url(line['product'], THUMB) or line['image_fallback']
    return render(request, 'stock/reorder.html', {
        **data, 'window': reorder.WINDOW, 'cover': rules().reorder_cover_days})


def inbound_prefill(request):
    """The lines Reorder sent to Inbound, as Quick import hands them over. Kept
    until an order is placed, so a reload does not lose them."""
    kept = request.session.get(SESSION_KEY)
    if not kept or request.GET.get('reorder') != '1':
        return None
    from .services.product_display import _last_net, get_product_image_url
    ids = [pid for pid, _qty in kept['items']]
    products = Product.objects.filter(id__in=ids).prefetch_related('images').in_bulk()
    last = {}
    for batch in Purchase.objects.filter(product_id__in=ids).order_by('-date', '-id'):
        last.setdefault(batch.product_id, batch)
    supplier = Supplier.objects.filter(pk=kept['supplier']).first() if kept['supplier'] else None
    return {
        'supplier': {'id': supplier.id, 'name': supplier.name, 'adds_iva': supplier.adds_iva} if supplier else None,
        'lines': [{'qty': qty, 'product': {
            'barcode': products[pid].barcode, 'title': products[pid].display_name,
            'lastNet': _last_net(last.get(pid)), 'image_url': get_product_image_url(products[pid]),
        }} for pid, qty in kept['items'] if pid in products],
    }
