"""The till counted at the end of the day (2026-12-16).

What should be in it: what the last count left there, plus the cash taken since
(sales, refunds, IOU payments), minus what was paid out of it. Money taken to
the bank or the safe is the difference between what was counted and what is
left for the next day. Finance is not read here: an expense or a supplier paid
"in cash" need not have come out of a shop's till, so whoever counts says what
did."""
from datetime import datetime, time
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from ..models import ARPayment, CashCount, SaleOrderPayment

ZERO = Decimal('0.00')


def before(store, day):
    """The shop's last count on an earlier day, or None."""
    return CashCount.objects.filter(store=store, day__lt=day).order_by('-day').first()


def taken_since(store, start, end):
    """``{'sales', 'refunds', 'iou', 'total'}``: cash into the till in between."""
    tenders = dict(SaleOrderPayment.objects.filter(
        order__store=store, method='cash', order__created_at__gt=start, order__created_at__lte=end)
        .order_by().values_list('order__is_return').annotate(total=Sum('amount')))
    iou = (ARPayment.objects.filter(invoice__store=store, method='cash', created_at__gt=start, created_at__lte=end)
           .aggregate(s=Sum('amount'))['s'] or ZERO)
    sales, refunds = tenders.get(False) or ZERO, tenders.get(True) or ZERO
    return {'sales': sales, 'refunds': refunds, 'iou': iou, 'total': sales + refunds + iou}


@transaction.atomic
def save(store, user, *, counted, left, paid_out=ZERO, paid_note='', opening=None, note=''):
    """Count the till now. A second count the same day replaces the first one;
    what was counted first is kept beside it."""
    now = timezone.now()
    day = timezone.localdate(now)
    last = before(store, day)
    if last is not None:
        opening, start = last.left, last.counted_at
    elif opening is None:
        raise ValidationError('Enter what was in the till at the start of the day.')
    else:
        start = timezone.make_aware(datetime.combine(day, time.min))
    for value, name in ((counted, 'What you counted'), (left, 'What stays in the till'),
                        (paid_out, 'What was paid out'), (opening, 'What was in the till')):
        if value < 0:
            raise ValidationError(f'{name} cannot be negative.')
    if left > counted:
        raise ValidationError('More stays in the till than you counted.')
    if paid_out and not paid_note:
        raise ValidationError('Say what the money paid out was for.')
    money = taken_since(store, start, now)
    count, _created = CashCount.objects.get_or_create(store=store, day=day, defaults={
        'counted_at': now, 'opening': opening, 'counted': counted, 'first_counted': counted, 'left': left})
    count.counted_at, count.opening, count.counted, count.left = now, opening, counted, left
    count.sales, count.refunds, count.iou = money['sales'], money['refunds'], money['iou']
    count.paid_out, count.paid_note, count.note, count.user = paid_out, paid_note[:120], note[:200], user
    count.save()
    return count
