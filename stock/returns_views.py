"""Returning goods of an order (services/returns.py), opened from the order."""
import logging
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache

from .models import Sale
from .services import returns, submissions
from .stores import resolve_active_store, store_for_new_sale

logger = logging.getLogger(__name__)


def _picks(post, lines):
    picks = []
    for line in lines:
        raw = (post.get(f'qty-{line.pk}') or '0').strip()
        price = (post.get(f'price-{line.pk}') or '').strip().replace(',', '.') or str(line.unit_price)
        try:
            units, price = int(raw), Decimal(price).quantize(Decimal('0.01'))
        except (ValueError, InvalidOperation):
            raise ValidationError(f'{line.product.display_name}: quantity and price must be numbers.')
        if units < 0:
            raise ValidationError(f'{line.product.display_name}: the quantity cannot be negative.')
        picks.append(returns.Pick(line.pk, units, price, post.get(f'damaged-{line.pk}') == '1'))
    return picks


@login_required
@never_cache
def return_view(request, order_id):
    from .view_helpers import _order_for_user
    from .services.product_display import build_product_label, get_product_image_url
    order = _order_for_user(request, order_id)
    detail = reverse('sale_order_detail', args=[order.pk])
    if order.is_return:
        return redirect(detail)
    store, store_is_all = resolve_active_store(request)
    store = (order.store or store_for_new_sale(request)) if store_is_all else (store or store_for_new_sale(request))
    error, post = '', request.POST
    lines = returns.returnable(order)

    if request.method == 'POST':
        if submissions.already_claimed(request):
            messages.info(request, 'That return was already recorded.')
            return redirect(detail)
        reason = post.get('reason') if post.get('reason') in returns.REASONS else ''
        note = ': '.join(part for part in (reason, (post.get('note') or '').strip()) if part)
        try:
            if not reason:
                raise ValidationError('Choose why it comes back.')
            with transaction.atomic():
                submissions.claim(request)
                back = returns.record(order, _picks(post, lines), method=post.get('method'), store=store,
                                      user=request.user, note=note)
        except submissions.AlreadySubmitted:
            messages.info(request, 'That return was already recorded.')
            return redirect(detail)
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        except OperationalError as exc:
            logger.warning('Return hit %s', exc, exc_info=exc)
            error = 'The database was busy, so the return was NOT recorded. Please try again.'
        else:
            refund = returns.refund_of(back)
            messages.success(request, f'Return #{back.pk} recorded. Give back €{refund:.2f}.' if 'exchange' not in post
                             else f'Return #{back.pk} recorded. Now add what the customer takes.')
            if 'exchange' in post and not store_is_all:
                return redirect(f"{reverse('outbound')}?exchange={back.pk}")
            return redirect('sale_order_detail', order_id=back.pk)

    for line in lines:
        line.label = build_product_label(line.product)
        line.image_url = get_product_image_url(line.product)
        line.units = post.get(f'qty-{line.pk}', '0')
        line.price = post.get(f'price-{line.pk}') or f'{line.unit_price:.2f}'
        line.is_damaged = post.get(f'damaged-{line.pk}') == '1'
    paid = order.payments.order_by('-amount').first()
    return render(request, 'stock/return_order.html', {
        'order': order, 'lines': lines, 'error': error, 'reasons': returns.REASONS, 'store': store,
        'all_back': all(line.left == 0 for line in lines),
        'methods': Sale.PAYMENT_METHOD_CHOICES, 'chosen_reason': post.get('reason', ''), 'note': post.get('note', ''),
        'method': post.get('method') or (paid.method if paid else 'cash'), 'can_exchange': not store_is_all,
    })
