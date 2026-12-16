"""Small helpers several view modules share. No view lives here, and it imports none."""
from calendar import monthrange
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from urllib.parse import quote_plus

from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone

from .models import Category, SaleOrder
from .permissions import has_manager_access
from .stores import resolve_active_store, scope_products_by_store, scope_sales_by_store


def get_month_bounds(month_value=None):
    today = timezone.localdate()
    if month_value:
        try:
            year_str, month_str = month_value.split('-', 1)
            year = int(year_str)
            month = int(month_str)
            month_start = today.replace(year=year, month=month, day=1)
        except (TypeError, ValueError):
            month_start = today.replace(day=1)
    else:
        month_start = today.replace(day=1)

    last_day = monthrange(month_start.year, month_start.month)[1]
    month_end = month_start.replace(day=last_day)
    return month_start, month_end


def normalize_recorded_at(recorded_at):
    if timezone.is_naive(recorded_at):
        return timezone.make_aware(recorded_at, timezone.get_current_timezone())
    return timezone.localtime(recorded_at)


def comparable_recorded_at(recorded_at):
    if recorded_at is None:
        return None
    return normalize_recorded_at(recorded_at)


def group_purchases_by_recorded_second(purchases):
    grouped = defaultdict(list)
    for purchase in purchases:
        group_key = comparable_recorded_at(purchase.date).replace(microsecond=0)
        grouped[group_key].append(purchase)
    return grouped


def page_with_focus(request, queryset, per_page):
    """The page to show: the one holding ``?focus=<id>`` (Back from a record
    lands on its row), else ``?page``."""
    focus = (request.GET.get('focus') or '').strip()
    if focus.isdigit() and not request.GET.get('page'):
        ids = list(queryset.values_list('id', flat=True))
        if int(focus) in ids:
            return ids.index(int(focus)) // per_page + 1
    return request.GET.get('page')


def _back_to(request, default, *, avoid=()):
    """Redirect to the page the form came from - ``next``, filled in by the
    Back trail (base.html) with the exact list page, filters and search - or
    to ``default``. ``avoid``: paths that no longer exist after this request
    (the deleted record's own pages)."""
    from urllib.parse import urlsplit
    from django.utils.http import url_has_allowed_host_and_scheme
    nxt = (request.POST.get('next') or '').strip()
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                               require_https=request.is_secure()):
        path = urlsplit(nxt).path
        if not any(path.startswith(a) for a in avoid):
            return redirect(nxt)
    return redirect(default)


def _refreshes_low_stock(view):
    """Inbound orders decide what is "on the way", which keeps a product out of
    low stock - so any change to one drops the cached list."""
    from functools import wraps

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if request.method == 'POST':
            from .services.low_stock import forget
            forget()
        return response
    return wrapped


def category_with_descendants(category_id):
    """``category_id`` plus every category beneath it.

    The list page filters by the three top-level categories, so picking
    Accessories has to bring back the cases and the cables too, not an empty
    page. Walks the tree rather than assuming one level, and tolerates a
    cycle - Category.parent is a plain FK with nothing preventing one.
    """
    if not category_id or not str(category_id).isdigit():
        return []
    found, frontier = {int(category_id)}, [int(category_id)]
    while frontier:
        children = list(Category.objects
                        .filter(parent_id__in=frontier)
                        .exclude(id__in=found)
                        .values_list('id', flat=True))
        if not children:
            break
        found.update(children)
        frontier = children
    return sorted(found)


def _lookup_scope(request, queryset):
    """Narrow a product lookup to what the active store sells.

    Selling is store-specific, but stock is not: inbound receives for the
    whole company, so it asks for ``scope=stock`` and gets the full catalogue.
    Everything else is a till lookup and is scoped by default.
    """
    if request.GET.get('scope') == 'stock':
        return queryset
    active_store, _is_all = resolve_active_store(request)
    return scope_products_by_store(queryset, active_store)


def _order_for_user(request, order_id):
    """The order, if this user may see it: employees only their store's."""
    order_qs = SaleOrder.objects.select_related('customer', 'store')
    if not has_manager_access(request.user):
        active_store, store_is_all = resolve_active_store(request)
        order_qs = scope_sales_by_store(order_qs, active_store, store_is_all)
    return get_object_or_404(order_qs, id=order_id)


def _price(raw):
    """``(value, ok)``: blank is no price; a bad number is not ok."""
    raw = (raw or '').strip().replace(',', '.').replace('€', '')
    if raw == '':
        return None, True
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, False
    if not value.is_finite() or value < 0:
        return None, False
    return value.quantize(Decimal('0.01')), True


AVATAR_TINTS = 6


def customer_initials(name):
    """First and last initial - "Kapaika Perfumes" reads as KP.

    One word gives its first two letters, because a single initial in a circle
    is hard to tell apart in a list of forty.
    """
    parts = [part for part in (name or '').split() if part]
    if not parts:
        return '?'
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def customer_avatar_tint(name):
    """A colour index that never changes for a given name."""
    return sum(ord(char) for char in (name or '')) % AVATAR_TINTS


def _querystring(**params):
    """``a=1&b=2&`` - trailing separator included so a template can append.

    Blank values are dropped, so a link carries only the filters actually in
    force and the URL stays readable.
    """
    pairs = [f'{key}={quote_plus(str(value))}'
             for key, value in params.items() if value not in (None, '')]
    return ('&'.join(pairs) + '&') if pairs else ''
