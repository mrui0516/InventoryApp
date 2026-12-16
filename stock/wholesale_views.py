"""The wholesale catalogue, walked through as a customer would.

Staff only for now: a shop login stands in for a customer account until the
customer portal exists, and "Ver como" picks whose prices to see. The pages speak
Portuguese because that is who they are for.
"""
import json
from collections import Counter

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import OrderRequestForm
from .models import Brand, CartLine, Customer, OrderRequest, Product, ProductType, SaleOrder
from .permissions import manager_required
from .services import submissions
from .services.wholesale_cart import add_to_cart, cart_quote, set_quantity, submit_request
from .services.wholesale_catalog import PAGE_SIZE, brand_sort_key, catalog_rows
from .services import wholesale_collections as collections
from .services import portal
from .services.portal import catalog_access
from .services.wholesale_discount import last_discount
from .services.wholesale_orders import cancel_order, reopen_in_cart, shop_phone
from .services.wholesale_picks import perfume_choices, pick_brands

SESSION_KEY = 'wholesale_customer'
EDITING_KEY = 'wholesale_editing'


def _customer(request):
    """The customer: a logged-in customer's own, or the one a manager previews
    (Ver como). With the discount the rest of the shop would give them: set by
    hand or from their last sale, whichever is newer."""
    account = portal.account_of(request)
    if account is not None:
        customer = account.customer
    else:
        pk = request.session.get(SESSION_KEY)
        customer = Customer.objects.filter(pk=pk, kind=Customer.REVENDA).first() if pk else None
    if customer is not None:
        agreed = last_discount(customer.pk)
        customer.portal_discount = agreed['discount'] if agreed else customer.wholesale_discount
    return customer


SORTS = {'sold': 'Populares', 'new': 'Mais recentes', 'price_asc': 'Preço: mais baixo',
         'price_desc': 'Preço: mais alto', 'name': 'Nome A–Z'}


def _sorted(rows, sort):
    """The list in the order asked for. Without one it keeps the catalogue's own:
    by brand, each brand's best lines first (catalog_rows)."""
    if not sort:
        return rows
    if sort == 'name':
        return sorted(rows, key=lambda r: (r['title'].lower(), r['brand'].lower()))
    if sort in ('price_asc', 'price_desc'):
        priced = [r for r in rows if r['price']]
        priced.sort(key=lambda r: r['price'], reverse=sort == 'price_desc')
        return priced + [r for r in rows if not r['price']]
    if sort == 'new':
        added = dict(Product.objects.filter(pk__in=[r['pk'] for r in rows]).values_list('pk', 'created_at'))
        return sorted(rows, key=lambda r: added.get(r['pk']) or timezone.now().replace(year=2000), reverse=True)
    from .services.wholesale_catalog import units_sold
    sold = units_sold([r['pk'] for r in rows])
    return sorted(rows, key=lambda r: -sold.get(r['pk'], 0))


def brand_tabs(counts):
    names = sorted(counts, key=lambda name: brand_sort_key(name, counts[name]))
    logos = {b.name.lower(): b for b in Brand.objects.filter(name__in=names)}
    return [{'name': name, 'n': counts[name], 'brand': logos.get(name.lower())} for name in names]


def _number(value):
    text = (value or '').strip()
    return int(text) if text.lstrip('-').isdigit() else None


def _shared(request, customer):
    quote = cart_quote(request.user, customer, {})
    is_customer = portal.account_of(request) is not None
    return {
        'customer': customer,
        'customers': [] if is_customer else Customer.objects.filter(kind=Customer.REVENDA).order_by('name').only('id', 'name'),
        'bar': quote,
        # A customer sees the catalogue on its own page, without the shop's menu.
        'portal': is_customer,
        'base_template': 'stock/portal_base.html' if is_customer else 'stock/base.html',
        'portal_shop': portal.shop_name() if is_customer else '',
        'portal_customer': customer if is_customer else None,
    }


@catalog_access
def catalog_view(request):
    query = request.GET.get('q', '').strip()
    brand = request.GET.get('brand', '').strip()
    kind = request.GET.get('type', '').strip()
    gender = request.GET.get('gender', '').strip()
    # Browsing shows what is on sale; a search also finds what has sold out,
    # since that is how someone gets to ask for it.
    stock = request.GET.get('stock')
    show_all = stock == 'all' or (bool(query) and stock != 'in')
    customer = _customer(request)
    # The tabs count what the rest of the page allows, so each row of filters is
    # worked out from the list before it.
    everything = catalog_rows(query=query, gender=gender, show_all=show_all, viewer=request.user, customer=customer)
    # Novidades / Reposição: a collection above the types, counted on the whole list.
    arrived = collections.arrivals(row['pk'] for row in everything)
    for row in everything:
        row['arrival'], row['arrived_at'] = arrived.get(row['pk'], ('', None))
    by_collection = Counter(row['arrival'] for row in everything if row['arrival'])
    collection = request.GET.get('col', '').strip()
    collection = collection if collection in collections.LABELS else ''
    all_total = len(everything)
    if collection:
        everything = [row for row in everything if row['arrival'] == collection]
    by_type = Counter(row['type_code'] for row in everything)
    rows = [row for row in everything if not kind or row['type_code'] == kind]
    # Size and strength: offered from what the chosen type has, then applied.
    volumes = sorted({row['volume_ml'] for row in rows if row['volume_ml']})
    strengths = sorted({row['strength'] for row in rows if row['strength']})
    ml = _number(request.GET.get('ml'))
    strength = request.GET.get('strength', '').strip()
    if ml:
        rows = [row for row in rows if row['volume_ml'] == ml]
    if strength:
        rows = [row for row in rows if row['strength'] == strength]
    by_brand = Counter(row['brand'] for row in rows)
    if brand:
        rows = [row for row in rows if row['brand'].lower() == brand.lower()]
    sort = request.GET.get('sort', '')
    sort = sort if sort in SORTS else ''
    rows = _sorted(rows, sort)
    if collection and not sort:      # what came in last, first
        rows.sort(key=lambda row: row['arrived_at'], reverse=True)
    page_obj = Paginator(rows, PAGE_SIZE).get_page(request.GET.get('page'))
    return render(request, 'stock/catalog.html', {
        'tab': 'catalog',
        'page_obj': page_obj,
        'total': len(rows),
        'query': query,
        'brand': brand,
        'type': kind,
        'gender': gender,
        'show_all': show_all,
        'type_total': sum(by_type.values()),
        'type_tabs': [{'value': t.code, 'label': t.customer_label or t.name, 'n': by_type[t.code]}
                      for t in ProductType.all_cached() if by_type.get(t.code)],
        'brand_total': sum(by_brand.values()),
        'brand_tabs': brand_tabs(by_brand),
        'genders': [{'value': value, 'label': label} for value, label in Product.GENDER_SHOPIFY_TAGS.items()],
        'sort': sort, 'sorts': SORTS.items(), 'grouped': not sort and not collection,
        'collection': collection, 'all_total': all_total,
        'collection_tabs': [{'value': key, 'label': label, 'n': by_collection[key]}
                            for key, label in collections.LABELS.items() if by_collection.get(key)],
        'ml': ml, 'volumes': volumes, 'strength': strength, 'strengths': strengths,
        'keep': [(k, v) for k, v in request.GET.items() if k not in ('sort', 'ml', 'strength', 'page') and v],
        'pick_brands': pick_brands() if any(row.get('pick_mode') == 'perfume' for row in page_obj) else [],
        **_shared(request, customer),
    })


@login_required
@manager_required
@require_POST
def choose_customer(request):
    pk = _number(request.POST.get('customer'))
    if pk and Customer.objects.filter(pk=pk, kind=Customer.REVENDA).exists():
        request.session[SESSION_KEY] = pk
    else:
        request.session.pop(SESSION_KEY, None)
    from .view_helpers import _back_to
    return _back_to(request, 'catalog')


def _picks(text):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


@catalog_access
def pick_search(request):
    return JsonResponse({'results': perfume_choices(request.GET.get('q'), request.GET.get('brand'),
                                                    request.GET.get('gender'), request.GET.get('sort') or 'sold')})


def _wants_json(request):
    return request.headers.get('X-Requested-With') == 'fetch'


@catalog_access
@require_POST
def cart_add(request):
    product = get_object_or_404(Product, pk=_number(request.POST.get('product')) or 0)
    customer = _customer(request)
    try:
        add_to_cart(request.user, product, _number(request.POST.get('quantity')), customer,
                    picks=_picks(request.POST.get('picks')), replace=request.POST.get('replace') == '1')
    except ValueError as error:
        if _wants_json(request):
            return JsonResponse({'error': str(error)}, status=400)
        messages.error(request, str(error))
    else:
        if _wants_json(request):
            quote = cart_quote(request.user, customer, {})
            line = next((l for l in quote['lines'] if l['product_id'] == product.pk), None)
            return JsonResponse({'units': quote['units'], 'in_cart': line['quantity'] if line else 0,
                                 'subtotal': f"{quote['subtotal']:.2f}", 'message': quote['progress']['message'],
                                 'percent': quote['progress']['percent'], 'url': reverse('wholesale_cart')})
    from .view_helpers import _back_to
    return _back_to(request, 'catalog')


@catalog_access
@require_POST
def cart_update(request):
    quantity = _number(request.POST.get('quantity'))
    product_id = _number(request.POST.get('product'))
    try:
        if quantity is None or product_id is None:
            raise ValueError('Indique uma quantidade v\u00e1lida.')
        set_quantity(request.user, product_id, quantity)
    except ValueError as error:
        messages.error(request, str(error))
    return redirect('wholesale_cart')


def _destination(data):
    return {'delivery': data.get('delivery') or 'delivery', 'country': data.get('country') or 'PT',
            'postal_code': data.get('postal_code') or ''}


def _initial(customer):
    if customer is None:
        return {'delivery': 'delivery', 'country': 'PT'}
    return {'delivery': 'delivery', 'country': 'PT', 'contact_name': customer.name, 'phone': customer.phone or '',
            'email': customer.email or '', 'address': customer.address or ''}


def _editing(request):
    """The order this cart is changing. Once the shop has confirmed it the changes
    are dropped: left in the cart, they would go out as a second order."""
    public_id = request.session.get(EDITING_KEY)
    if not public_id:
        return None
    order = OrderRequest.objects.filter(public_id=public_id).first()
    if order is not None and order.customer_can_change:
        return order
    request.session.pop(EDITING_KEY, None)
    CartLine.objects.filter(user=request.user).delete()
    messages.error(request, 'Este pedido j\u00e1 foi confirmado e n\u00e3o pode ser alterado.')
    return None


def _cart_page(request, customer, form, status=200):
    data = form.data if form.is_bound else form.initial
    editing = _editing(request)     # first: it can empty the cart
    return render(request, 'stock/wholesale_cart.html', {
        'tab': 'cart', 'form': form, 'quote': cart_quote(request.user, customer, _destination(data)),
        'editing': editing,
        'pick_brands': pick_brands(),
        **_shared(request, customer),
    }, status=status)


@catalog_access
def cart_view(request):
    customer = _customer(request)
    return _cart_page(request, customer, OrderRequestForm(initial=_initial(customer)))


@catalog_access
def cart_summary(request):
    """The totals again for a new destination: the page shows what the server says."""
    quote = cart_quote(request.user, _customer(request), _destination(request.GET))
    return render(request, 'stock/_wholesale_summary.html', {'quote': quote})


@catalog_access
@require_POST
def cart_submit(request):
    customer = _customer(request)
    form = OrderRequestForm(request.POST)
    if not form.is_valid():
        return _cart_page(request, customer, form)
    data = {**form.cleaned_data, **_destination(form.cleaned_data)}
    try:
        with transaction.atomic():
            submissions.claim(request)
            order = submit_request(request.user, customer, data, request.POST.get('fingerprint') or '',
                                   editing=request.session.get(EDITING_KEY))
    except submissions.AlreadySubmitted:
        return redirect('wholesale_orders')
    except ValueError as error:
        messages.error(request, str(error))
        return _cart_page(request, customer, form)
    request.session.pop(EDITING_KEY, None)
    return redirect('wholesale_order', public_id=order.public_id)


def _visible_orders(request, customer):
    """A customer sees their own requests; with none chosen, the login's own."""
    rows = OrderRequest.objects.prefetch_related('lines')
    return rows.filter(customer=customer) if customer else rows.filter(submitted_by=request.user)


def _mine(request, public_id):
    customer = _customer(request)
    wanted = OrderRequest.objects.prefetch_related('lines').filter(
        Q(submitted_by=request.user) | Q(customer=customer) if customer else Q(submitted_by=request.user))
    return get_object_or_404(wanted, public_id=public_id)


@catalog_access
def orders_view(request):
    customer = _customer(request)
    sales = (SaleOrder.objects.filter(customer=customer).prefetch_related('items').order_by('-created_at')[:100]
             if customer else [])
    return render(request, 'stock/wholesale_orders.html', {
        'tab': 'orders', 'orders': _visible_orders(request, customer), 'sales': sales,
        **_shared(request, customer),
    })


@catalog_access
def sale_view(request, pk):
    """One of the customer's past orders: what they bought, nothing of the shop's."""
    customer = _customer(request)
    if customer is None:
        raise Http404
    order = get_object_or_404(SaleOrder.objects.prefetch_related('items__product'), pk=pk, customer=customer)
    lines = [{'product': item.product, 'quantity': item.quantity, 'unit_price': item.unit_price,
              'amount': item.quantity * item.unit_price, 'is_sample': item.is_sample} for item in order.items.all()]
    return render(request, 'stock/wholesale_sale.html', {'tab': 'orders', 'order': order, 'lines': lines,
                                                         **_shared(request, customer)})


@catalog_access
def order_view(request, public_id):
    return render(request, 'stock/wholesale_order.html', {'tab': 'orders', 'order': _mine(request, public_id),
                                                          'shop_phone': shop_phone(),
                                                          **_shared(request, _customer(request))})


@catalog_access
@require_POST
def order_edit(request, public_id):
    order = _mine(request, public_id)
    if not order.customer_can_change:
        messages.error(request, 'Este pedido j\u00e1 foi confirmado e n\u00e3o pode ser alterado.')
        return redirect('wholesale_order', public_id=order.public_id)
    reopen_in_cart(order, request.user)
    request.session[EDITING_KEY] = str(order.public_id)
    return redirect('wholesale_cart')


@catalog_access
@require_POST
def order_edit_stop(request):
    """Leave the order as it was sent, and the cart empty."""
    if request.session.pop(EDITING_KEY, None):
        CartLine.objects.filter(user=request.user).delete()
    return redirect('wholesale_orders')


@catalog_access
@require_POST
def order_cancel(request, public_id):
    order = _mine(request, public_id)
    if cancel_order(order, request.user, OrderRequest.CUSTOMER_CAN_CANCEL):
        request.session.pop(EDITING_KEY, None)
        messages.success(request, 'Pedido cancelado.')
    return redirect('wholesale_order', public_id=order.public_id)


@login_required
@manager_required
def order_requests(request):
    """What customers asked for: the shop's side."""
    if request.method == 'POST':
        order = OrderRequest.objects.filter(pk=_number(request.POST.get('id')) or 0).first()
        if order is None:
            messages.error(request, 'That request no longer exists.')
        elif request.POST.get('action') == 'cancel' and cancel_order(order, request.user, OrderRequest.SHOP_CAN_CANCEL):
            messages.success(request, f'Request #{order.id} cancelled.')
        return redirect('order_requests')
    from django.utils import timezone
    from datetime import timedelta
    from .models import PedidoDraft
    show = request.GET.get('show', '')
    orders = OrderRequest.objects.select_related('customer', 'submitted_by', 'pedido').prefetch_related('lines')
    # Quotes made in the shop, not online: open ones, and the ones sold lately.
    drafts = PedidoDraft.objects.filter(order_request__isnull=True).select_related('store', 'customer')
    open_drafts = drafts.filter(status=PedidoDraft.OPEN)
    sold_drafts = drafts.filter(status=PedidoDraft.SOLD, updated_at__gte=timezone.now() - timedelta(days=90))
    counts = {'to_confirm': orders.filter(status=OrderRequest.SUBMITTED).count(),
              'confirmed': orders.filter(status=OrderRequest.CONFIRMED).count(),
              'drafts': open_drafts.count(),
              'sold': orders.filter(status=OrderRequest.COMPLETED).count() + sold_drafts.count(),
              'cancelled': orders.filter(status=OrderRequest.CANCELLED).count()}
    by_status = {'to_confirm': OrderRequest.SUBMITTED, 'confirmed': OrderRequest.CONFIRMED,
                 'sold': OrderRequest.COMPLETED, 'cancelled': OrderRequest.CANCELLED}
    if show == 'drafts':
        orders, shown_drafts = orders.none(), open_drafts
    elif show in by_status:
        orders = orders.filter(status=by_status[show])
        shown_drafts = sold_drafts if show == 'sold' else PedidoDraft.objects.none()
    elif show == 'all':
        shown_drafts = open_drafts
    else:
        # What still needs the shop: requests to confirm or confirmed, and open drafts.
        show = ''
        orders = orders.filter(status__in=OrderRequest.SHOP_CAN_CANCEL)
        shown_drafts = open_drafts
    src = request.GET.get('src', '')
    if src == 'b2b':
        shown_drafts = PedidoDraft.objects.none()
    elif src == 'app':
        orders = orders.none()
    else:
        src = ''
    counts['open'] = counts['to_confirm'] + counts['confirmed'] + counts['drafts']
    counts['all'] = OrderRequest.objects.count() + open_drafts.count()
    return render(request, 'stock/order_requests.html', {'orders': orders, 'drafts': shown_drafts, 'show': show,
                                                         'counts': counts, 'src': src})
