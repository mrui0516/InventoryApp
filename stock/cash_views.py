"""The daily cash count (services/cash_count.py). Whoever closes the shop counts;
what should have been there shows only once the count is saved. Managers see
every day."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache

from .models import CashCount
from .permissions import has_manager_access
from .services import cash_count
from .stores import resolve_active_store

MAX = Decimal('1000000')


def _money(raw, label, *, blank=None):
    raw = (raw or '').strip().replace('€', '').replace(' ', '').replace(',', '.')
    if not raw:
        if blank is None:
            raise ValidationError(f'{label}: enter an amount.')
        return blank
    try:
        value = Decimal(raw).quantize(Decimal('0.01'))
    except InvalidOperation:
        raise ValidationError(f'{label}: must be a number.')
    if not value.is_finite() or abs(value) > MAX:
        raise ValidationError(f'{label}: must be a number.')
    return value


@login_required
@never_cache
def count_view(request):
    store, is_all = resolve_active_store(request)
    store = None if is_all else store
    manager = has_manager_access(request.user)
    today = timezone.localdate()
    last = cash_count.before(store, today) if store else None
    done = CashCount.objects.filter(store=store, day=today).select_related('user').first() if store else None
    error = ''

    if request.method == 'POST' and store is not None:
        post = request.POST
        try:
            count = cash_count.save(
                store, request.user, counted=_money(post.get('counted'), 'Counted'),
                left=_money(post.get('left'), 'Stays in the till'),
                paid_out=_money(post.get('paid_out'), 'Paid out', blank=Decimal('0.00')),
                paid_note=(post.get('paid_note') or '').strip(), note=(post.get('note') or '').strip(),
                opening=None if last else _money(post.get('opening'), 'In the till at the start'))
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        except OperationalError:
            error = 'The database was busy, so the count was NOT saved. Please try again.'
        else:
            gap = count.difference
            text = ('The till is right.' if not gap else f'€{abs(gap):.2f} {"missing" if gap < 0 else "too much"}.')
            (messages.success if not gap else messages.warning)(request, f'Cash count saved. {text}')
            return redirect('cash_count')

    values = request.POST if error else ({
        'counted': done.counted, 'left': done.left, 'paid_out': done.paid_out or '', 'paid_note': done.paid_note,
        'note': done.note, 'opening': done.opening} if done else {'left': last.left if last else ''})
    counts = CashCount.objects.select_related('store', 'user')
    if store is not None:
        counts = counts.filter(store=store)
    return render(request, 'stock/cash_count.html', {
        'store': store, 'done': done, 'last': last, 'error': error, 'values': values, 'today': today,
        'manager': manager, 'show_store': store is None,
        'editing': bool(error) or done is None or 'again' in request.GET,
        'page_obj': Paginator(counts, 31).get_page(request.GET.get('page')) if manager else None,
    })
