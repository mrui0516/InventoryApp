"""The Finance section's figures: what was spent, owed, paid and earned."""
import calendar
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_date

from ..models import (ARInvoice, ARPayment, BusinessSettings, Expense, ExpenseTemplate, ExpenseTemplateSkip,
                      FinanceLog, InboundOrder, OwnerFunding, Purchase, Sale, SaleOrder, SaleOrderCharge,
                      SaleOrderPayment, Store, StoreSettlement, SupplierPayment)
from .dashboard import compute_period_headline
from ..models.expenses import PAID_METHODS, SHOP_METHODS

ZERO = Decimal('0.00')


def log(user, action, kind, ref_id, summary):
    FinanceLog.objects.create(user=user, action=action, kind=kind, ref_id=ref_id, summary=summary[:255])


def save_expense(*, store, category, amount, period, paid_on, method, payee, note, user, expense=None, template=None):
    """Add ``expense``, or change the one given. ``period`` lands on the 1st of
    its month; an unpaid expense has no method."""
    if store is None or category is None:
        raise ValidationError('Choose the shop and the category.')
    if amount is None or amount <= 0:
        raise ValidationError('Enter the amount.')
    if period is None:
        raise ValidationError('Choose the month.')
    if paid_on and method not in dict(PAID_METHODS):
        raise ValidationError('Choose how it was paid.')
    row = expense or Expense(created_by=user, template=template)
    before = None if expense is None else f'€{expense.amount}'
    row.store, row.category, row.amount = store, category, amount.quantize(Decimal('0.01'))
    row.period = period.replace(day=1)
    row.paid_on, row.method = paid_on, (method if paid_on else '')
    row.payee, row.note = (payee or '')[:120], (note or '')[:200]
    if row.template_id and Expense.objects.filter(template_id=row.template_id, period=row.period).exclude(pk=row.pk).exists():
        raise ValidationError('This monthly cost already has an expense for that month.')
    row.save()
    change = f'{before} -> ' if before else ''
    log(user, 'changed' if expense else 'added', 'expense', row.id,
        f'{row.store.name} · {row.category.name} · {row.period:%Y-%m} · {change}€{row.amount}')
    return row


# ------------------------------------------------------------ monthly costs
def due_templates(period, store=None):
    """The monthly costs of ``period`` not confirmed or skipped yet. Worked out
    when asked, so nothing has to run at the start of a month."""
    templates = ExpenseTemplate.objects.filter(is_active=True).select_related('store', 'category')
    if store is not None:
        templates = templates.filter(store=store)
    done = set(Expense.objects.filter(period=period, template__isnull=False).values_list('template_id', flat=True))
    done |= set(ExpenseTemplateSkip.objects.filter(period=period).values_list('template_id', flat=True))
    return [t for t in templates if t.id not in done]


def confirm_template(template, period, *, amount, paid_on, method, user):
    """The month's expense from ``template``; a second confirm finds the first."""
    found = Expense.objects.filter(template=template, period=period).first()
    if found is not None:
        return found
    try:
        with transaction.atomic():
            return save_expense(store=template.store, category=template.category, amount=amount, period=period,
                                paid_on=paid_on, method=method, payee=template.payee, note=template.note,
                                user=user, template=template)
    except IntegrityError:          # two taps at once: the other one saved it
        return Expense.objects.get(template=template, period=period)


def skip_template(template, period, user):
    ExpenseTemplateSkip.objects.get_or_create(template=template, period=period)
    log(user, 'skipped', 'template', template.id, f'{template} · {period:%Y-%m}')


# --------------------------------------------------------- paying suppliers
CENT = Decimal('0.01')
# Unit costs are rounded, so an order with IVA adds up a few cents from the
# supplier's own total: that is not a debt.
ROUNDING = Decimal('1.00')
# The shops' debts to each other are still being tried out (2026-11-07). Until
# this is switched on, Finance and Transfers do not read each other: a supplier
# payment makes no shop owe another, and a settlement is not Finance cash.
SHOPS_LINKED = False
TERM_DAYS = 30
MAX_INSTALMENTS = 36
PAY_MODES = ('paid', 'later', 'instalments')
EACH_SHOP = 'each'          # "Paid by": every shop its own part
FORECAST_MONTHS = 6


def _order_lines(order):
    """``[(shop_id, units, cost)]``: what was received, by the shop it was
    delivered to, and what is still on its way."""
    return [(b.received_store_id, b.quantity, (b.cost_price or ZERO) * b.quantity)
            for b in order.items.all()] + _coming_lines(order)


def _coming_lines(order):
    """The part still on its way, by the split saved on each line (a line whose
    split is missing or does not add up gives no shop: it is saved as typed,
    and checked on receipt)."""
    lines = []
    for item in order.pending_items.all():
        split = {int(k): v for k, v in (item.allocation or {}).items() if str(k).isdigit() and v}
        if sum(split.values()) != item.quantity:
            lines.append((None, item.quantity, item.unit_cost * item.quantity))
            continue
        for shop_id, units in split.items():
            lines.append((shop_id, units, item.unit_cost * units))
    return lines


def order_due(order):
    return sum((cost for _shop, _units, cost in _order_lines(order)), ZERO)


def order_coming(order):
    """What the units still on their way cost."""
    return sum((cost for _shop, _units, cost in _coming_lines(order)), ZERO)


def order_paid(order):
    return sum((p.amount for p in order.payments.all()), ZERO)


def owing(due, paid):
    """Still owed; a few cents of rounding are not a debt."""
    return due - paid >= ROUNDING


def _shop_key(shop_id):
    """Shops in their own order, goods without a shop (None) last."""
    return shop_id is None, shop_id or 0


def _goods(order):
    """``{shop_id: {'units', 'due'}}``: each shop's goods on the order, at cost."""
    goods = {}
    for shop_id, units, cost in _order_lines(order):
        row = goods.setdefault(shop_id, {'units': 0, 'due': ZERO})
        row['units'] += units
        row['due'] += cost
    return goods


def _covers(order, goods):
    """``{payment_id: {shop_id: amount}}``: what each payment paid for. Every shop
    pays its own part (2026-12-16), so a payment goes to the paying shop's goods
    first. Only what is over covers another shop's part, and what is over even
    then stays with the shop that paid too much."""
    left = {shop_id: row['due'] for shop_id, row in goods.items()}
    payments = sorted(order.payments.all(), key=lambda p: (p.paid_on, p.pk))
    covers, over = {}, {}
    for payment in payments:
        own = min(payment.amount, left.get(payment.store_id, ZERO))
        if own:
            left[payment.store_id] -= own
        covers[payment.pk] = {payment.store_id: own} if own else {}
        over[payment.pk] = payment.amount - own
    for payment in payments:
        mine = covers[payment.pk]
        for shop_id in sorted(left, key=_shop_key):
            used = min(over[payment.pk], left[shop_id])
            if used > 0:
                mine[shop_id] = mine.get(shop_id, ZERO) + used
                left[shop_id] -= used
                over[payment.pk] -= used
        if over[payment.pk]:
            mine[payment.store_id] = mine.get(payment.store_id, ZERO) + over[payment.pk]
    return covers


def _shop_parts(order):
    """``{shop_id: {units, due, paid, payers}}``: each shop's part of the order and
    what was paid for it. ``payers``: the other shops that paid some of it."""
    goods = _goods(order)
    parts = {shop_id: {**row, 'paid': ZERO, 'payers': []} for shop_id, row in goods.items()}
    paid_by = {p.pk: p.store_id for p in order.payments.all()}
    if not paid_by:
        return parts
    for payment_id, shops in _covers(order, goods).items():
        for shop_id, amount in shops.items():
            part = parts.setdefault(shop_id, {'units': 0, 'due': ZERO, 'paid': ZERO, 'payers': []})
            part['paid'] += amount
            if paid_by[payment_id] not in (shop_id, *part['payers']):
                part['payers'].append(paid_by[payment_id])
    return parts


def owes(order, store=None):
    """Some shop, or ``store``, still owes its part."""
    return any(owing(part['due'], part['paid']) for shop_id, part in _shop_parts(order).items()
               if store is None or shop_id == store.id)


def _pay_state(order, due, paid, today):
    """What ``order_terms`` gives, and what a payment now would be (``ask``): the
    instalment due next, or all that is owed. A part that is paid has nothing
    left on any day: its odd cents are rounding."""
    terms, unpaid_now = order_terms(order, due, paid, today), owing(due, paid)
    if not unpaid_now:
        terms = {'schedule': [{**row, 'left': ZERO} for row in terms['schedule']], 'next_due': None,
                 'next_left': ZERO, 'overdue': False}
    ask = min(terms['next_left'], due - paid) if order.pay_instalments > 1 else due - paid
    return {'due': due, 'paid': paid, 'owed': due - paid, 'unpaid': unpaid_now,
            'ask': ask if unpaid_now else ZERO, **terms}


def bill(order, today=None, labels=None):
    """Everything about paying one order: ``{order, due, paid, owed, unpaid, ask,
    schedule, next_due, next_left, overdue, shops}``. ``shops`` has the same
    figures for each shop's part (``shop_id``, ``label``, ``units``, ``payers``):
    every shop pays its own, so the order is paid when every part is, and its
    days are the parts' days added up. ``labels``: ``{shop_id: name}`` when read."""
    today, labels = today or timezone.localdate(), shop_labels() if labels is None else labels
    parts, shops = _shop_parts(order), []
    for shop_id in sorted(parts, key=_shop_key):
        part = parts[shop_id]
        shops.append({'shop_id': shop_id, 'label': labels.get(shop_id, 'Not split'), 'units': part['units'],
                      'payers': [labels.get(payer, 'No shop') for payer in part['payers']],
                      **_pay_state(order, part['due'], part['paid'], today)})
    due, paid = order_due(order), order_paid(order)
    if not shops:
        return {'order': order, 'shops': [], **_pay_state(order, due, paid, today)}
    rows = [{'on': same_day[0]['on'], 'amount': sum((r['amount'] for r in same_day), ZERO),
             'left': sum((r['left'] for r in same_day), ZERO)} for same_day in zip(*(s['schedule'] for s in shops))]
    return {'order': order, 'shops': shops, 'due': due, 'paid': paid, 'owed': due - paid,
            'unpaid': any(s['unpaid'] for s in shops), 'ask': sum((s['ask'] for s in shops), ZERO),
            'schedule': rows, **_next(rows, today)}


def shop_bill(whole, store):
    """``bill`` cut to ``store``'s part, with the same keys; nothing to pay when
    the order has no goods for it."""
    part = next((s for s in whole['shops'] if s['shop_id'] == store.id), None)
    if part is None:
        return {'order': whole['order'], 'shops': [], 'due': ZERO, 'paid': ZERO, 'owed': ZERO, 'unpaid': False,
                'ask': ZERO, 'schedule': [], 'next_due': None, 'next_left': ZERO, 'overdue': False}
    return {'order': whole['order'], 'shops': [part], **part}


def pay_rows(whole, stores, payer_id=None, shop=None):
    """The lines of the payment form, one for each shop that has a part:
    ``[{..its part.., can_pay, ticked}]``. Goods not split between the shops yet
    can be paid by any of them: they are asked of ``payer_id``. A shop starts
    ticked when it is the only one to pay, or the one in view (``shop``)."""
    rows = [dict(part, can_pay=part['unpaid']) for part in whole['shops'] if part['shop_id'] is not None]
    loose = next((p for p in whole['shops'] if p['shop_id'] is None and p['unpaid']), None)
    if loose:
        listed = {row['shop_id'] for row in rows}
        rows += [{'shop_id': s.id, 'label': s.name.split()[0], 'units': 0, 'due': ZERO, 'paid': ZERO, 'owed': ZERO,
                  'ask': ZERO, 'payers': [], 'unpaid': False, 'next_due': None, 'overdue': False}
                 for s in stores if s.id not in listed]
        payer = next((row for row in rows if row['shop_id'] == payer_id), rows[0] if rows else None)
        for row in rows:
            row['can_pay'] = True
            if row is payer:
                row.update(ask=row['ask'] + loose['ask'], owed=max(row['owed'], ZERO) + loose['owed'])
    asked = [row['shop_id'] for row in rows if row['can_pay'] and row['ask'] > 0]
    for row in rows:
        row['ticked'] = row['shop_id'] in asked and (len(asked) == 1 or bool(shop and row['shop_id'] == shop.id))
    return rows


def tracks_payment(order):
    """Orders from before ``payables_from`` have no record of what was paid."""
    cut_off = BusinessSettings.get().payables_from
    return cut_off is not None and order.created_at.date() >= cut_off


def default_due(order):
    """30 days after the invoice; with no invoice date, after the goods came in
    or, while they are on the way, after the order was placed."""
    days = BusinessSettings.current().supplier_term_days
    if order.invoice_date:
        return order.invoice_date + timedelta(days=days)
    when = order.received_at or order.placed_at or order.created_at
    return timezone.localtime(when).date() + timedelta(days=days)


def first_due(order):
    return order.pay_first_due or default_due(order)


def _months_after(day, months):
    index = day.month - 1 + months
    year, month = day.year + index // 12, index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def schedule(order, due, paid):
    """``[{on, amount, left}]``: equal parts, one a month, the last taking the odd
    cents. What was paid covers the earliest first, so a part payment needs no
    link to any one instalment."""
    parts = max(order.pay_instalments, 1)
    each = (due / parts).quantize(CENT, rounding=ROUND_DOWN)
    start, covered, rows = first_due(order), max(paid, ZERO), []
    for number in range(parts):
        amount = due - each * (parts - 1) if number == parts - 1 else each
        used = min(amount, covered)
        covered -= used
        rows.append({'on': _months_after(start, number), 'amount': amount, 'left': amount - used})
    return rows


def _next(rows, today):
    upcoming = next((row for row in rows if row['left'] > 0), None)
    return {'next_due': upcoming['on'] if upcoming else None,
            'next_left': upcoming['left'] if upcoming else ZERO,
            'overdue': bool(upcoming and upcoming['on'] < today)}


def order_terms(order, due, paid, today):
    rows = schedule(order, due, paid)
    return {'schedule': rows, **_next(rows, today)}


def shop_labels():
    return {s.id: s.name.split()[0] for s in Store.objects.all()}


def received_by_shop(start, end, store=None):
    """``[{label, units, cost}]``: goods delivered to each shop in the range. A
    transfer keeps both the day and the shop, so moving goods changes nothing."""
    from .store_stock import active_stores
    shops = [store] if store is not None else active_stores()
    rows = {shop.id: {'label': shop.name.split()[0], 'units': 0, 'cost': ZERO} for shop in shops}
    batches = Purchase.objects.filter(date__date__gte=start, date__date__lte=end, received_store__in=rows)
    for batch in batches.only('quantity', 'cost_price', 'received_store_id'):
        row = rows[batch.received_store_id]
        row['units'] += batch.quantity
        row['cost'] += (batch.cost_price or ZERO) * batch.quantity
    return list(rows.values())


def supplier_forecast(today, groups=None):
    """``[{label, amount, late}]``: what suppliers still expect, overdue first, then
    by month. This is what the cash flow has to find; nothing here is a payment."""
    months = [_months_after(today.replace(day=1), n) for n in range(FORECAST_MONTHS)]
    late, later, by_month = ZERO, ZERO, {month: ZERO for month in months}
    for group in payables() if groups is None else groups:
        for row in group['orders']:
            for part in row['schedule']:
                if part['left'] <= 0:
                    continue
                month = part['on'].replace(day=1)
                if part['on'] < today:
                    late += part['left']
                elif month in by_month:
                    by_month[month] += part['left']
                else:
                    later += part['left']
    rows = [{'label': 'Overdue', 'amount': late, 'late': True}] if late else []
    rows += [{'label': month.strftime('%b %Y'), 'amount': by_month[month], 'late': False}
             for month in months if by_month[month]]
    if later:
        rows.append({'label': 'Later', 'amount': later, 'late': False})
    return rows


def read_terms(post, shops):
    """What the Receive dialog chose, checked before anything is saved."""
    mode = post.get('pay_mode')
    if mode not in PAY_MODES:
        raise ValidationError('Choose how the order is paid.')
    terms = {'mode': mode, 'first_due': parse_date(post.get('pay_first_due') or ''), 'instalments': 1}
    if mode == 'instalments':
        raw = (post.get('pay_instalments') or '').strip()
        terms['instalments'] = int(raw) if raw.isdigit() else 0
        if not 2 <= terms['instalments'] <= MAX_INSTALMENTS:
            raise ValidationError(f'Instalments: from 2 to {MAX_INSTALMENTS} months.')
    if mode == 'paid':
        raw = (post.get('pay_store') or '').strip()
        terms.update(store=shops.get(int(raw)) if raw.isdigit() else None, method=post.get('pay_method'),
                     paid_on=parse_date(post.get('pay_on') or ''))
        if terms['store'] is None and raw != EACH_SHOP:
            raise ValidationError('Choose the shop paying.')
        if terms['method'] not in dict(PAID_METHODS):
            raise ValidationError('Choose how it was paid.')
        if terms['paid_on'] is None:
            raise ValidationError('Choose the day it was paid.')
    return terms


def save_terms(order, first_due_on, instalments):
    """The usual 30 days stay automatic, so correcting the invoice date moves them."""
    order.pay_instalments = instalments
    order.pay_first_due = None if first_due_on in (None, default_due(order)) else first_due_on
    order.save(update_fields=['pay_instalments', 'pay_first_due'])


def apply_terms(order, terms, user):
    """Saved with the order. 'Paid' pays what is still owed, so saving twice pays
    once: one payment for each shop's part, or all of it by the shop chosen."""
    order = InboundOrder.objects.get(pk=order.pk)
    save_terms(order, None if terms['mode'] == 'paid' else terms['first_due'], terms['instalments'])
    if terms['mode'] != 'paid':
        return
    whole = bill(order)
    if not whole['unpaid']:
        return
    if terms['store'] is not None:
        owed = [(terms['store'], whole['owed'])]
    else:
        by_id = Store.objects.in_bulk()
        owed = [(by_id[row['shop_id']], row['owed'])
                for row in pay_rows(whole, active_shops(), BusinessSettings.get().purchasing_store_id)
                if row['can_pay'] and row['owed'] > 0]
    with transaction.atomic():
        for store, amount in owed:
            add_payment(order, store=store, amount=amount, paid_on=terms['paid_on'], method=terms['method'],
                        note='', user=user)


def active_shops():
    from .store_stock import active_stores
    return active_stores()


def taking_payments():
    """An order made today is tracked once Finance has a start date."""
    cut_off = BusinessSettings.get().payables_from
    return cut_off is not None and timezone.localdate() >= cut_off


def new_order_terms(today=None):
    """How the payment fields open on a new order: nothing chosen yet."""
    due = (today or timezone.localdate()) + timedelta(days=BusinessSettings.current().supplier_term_days)
    return {'mode': None, 'first_due': due, 'default_due': due, 'instalments': 3}


def terms_form(order):
    """How the Receive dialog opens; None for an order Finance does not track."""
    if not tracks_payment(order):
        return None
    settled = order_due(order) > 0 and not owes(order)
    mode = 'paid' if settled else 'instalments' if order.pay_instalments > 1 else 'later'
    return {'mode': mode, 'first_due': first_due(order), 'default_due': default_due(order),
            'instalments': order.pay_instalments if order.pay_instalments > 1 else 3}


def payables(store=None):
    """``[{supplier, orders: [bill], owed}]``, the most owed first, and in each the
    soonest due; with ``store``, that shop's part of each (``shop_bill``). Orders
    from before ``payables_from`` are left out: nothing says what was paid for
    them. Paying too much shows as a negative."""
    cut_off = BusinessSettings.get().payables_from
    if cut_off is None:
        return []
    orders = (InboundOrder.objects.filter(created_at__date__gte=cut_off)
              .select_related('supplier').prefetch_related('items', 'pending_items', 'payments__store'))
    groups, labels, today = {}, shop_labels(), timezone.localdate()
    for order in orders:
        row = bill(order, today, labels)
        if store is not None:
            row = shop_bill(row, store)
        if not row['unpaid'] and -row['owed'] < ROUNDING:
            continue
        name = order.supplier.name if order.supplier_id else 'No supplier'
        group = groups.setdefault(name, {'supplier': name, 'orders': [], 'owed': ZERO})
        group['orders'].append(row)
        group['owed'] += row['owed']
    for group in groups.values():
        group['orders'].sort(key=lambda row: row['next_due'] or date.max)
    return sorted(groups.values(), key=lambda g: (-g['owed'], g['supplier']))


def owed_by_shop(groups):
    """``[{label, owed}]``: the shops' parts of ``payables()``."""
    owed = {}
    for part in (part for group in groups for row in group['orders'] for part in row['shops']):
        entry = owed.setdefault(part['shop_id'], {'label': part['label'], 'owed': ZERO})
        entry['owed'] += part['owed']
    return [owed[shop_id] for shop_id in sorted(owed, key=_shop_key)]


def add_payment(order, *, store, amount, paid_on, method, note, user):
    """A payment to the supplier for ``order``. It keeps the share markup in
    force today, so changing the setting later rewrites no debt."""
    if store is None:
        raise ValidationError('Choose the shop paying.')
    if amount is None or amount <= 0:
        raise ValidationError('Enter the amount paid.')
    if paid_on is None:
        raise ValidationError('Choose the day it was paid.')
    if method not in dict(PAID_METHODS):
        raise ValidationError('Choose how it was paid.')
    payment = SupplierPayment.objects.create(
        inbound_order=order, store=store, amount=amount.quantize(CENT), paid_on=paid_on, method=method,
        share_markup=BusinessSettings.get().purchase_share_markup, note=(note or '')[:200], created_by=user)
    log(user, 'added', 'supplier payment', payment.id, f'Inbound #{order.id} · {store.name} · €{payment.amount}')
    return payment


def purchase_shares(payment):
    """``{shop_id: {'cost', 'units'}}``: whose goods ``payment`` paid for
    (``_covers``). The costs add up to the payment exactly. Empty until the
    order has a split and a cost. Worked out each time, so receiving, editing or
    rolling back an order moves it."""
    goods = _goods(payment.inbound_order)
    if None in goods or sum((row['due'] for row in goods.values()), ZERO) <= 0:
        return {}
    shares = {}
    for shop_id, cost in _covers(payment.inbound_order, goods).get(payment.pk, {}).items():
        row = goods.get(shop_id)
        shares[shop_id] = {'cost': cost, 'units': row['units'] * cost / row['due'] if row and row['due'] else 0}
    return shares


def split_payment(payment, user):
    """A payment recorded under one shop that also paid for other shops' goods
    becomes one payment for each shop, each with its own part: same day, same
    way of paying. Returns ``[(store, amount)]``."""
    others = {shop_id: share['cost'] for shop_id, share in purchase_shares(payment).items()
              if shop_id != payment.store_id}
    if not others:
        raise ValidationError('This payment covers one shop only.')
    stores, order, payer = Store.objects.in_bulk(), payment.inbound_order, payment.store
    own = payment.amount - sum(others.values(), ZERO)
    with transaction.atomic():
        log(user, 'split', 'supplier payment', payment.pk,
            f'Inbound #{order.id} · {payer.name} · €{payment.amount} -> €{own}')
        if own:
            payment.amount = own
            payment.save(update_fields=['amount'])
        else:
            payment.delete()
        for shop_id, amount in others.items():
            add_payment(order, store=stores[shop_id], amount=amount, paid_on=payment.paid_on, method=payment.method,
                        note=payment.note, user=user)
    return ([(payer, own)] if own else []) + [(stores[k], v) for k, v in others.items()]


_ORDER_PARTS = ('inbound_order__items', 'inbound_order__pending_items', 'inbound_order__payments')


def _shares(payments=None):
    """``[(payment, shop_id, cost, markup)]`` for the shops other than the one
    that paid: what each owes it."""
    rows = SupplierPayment.objects.select_related('inbound_order').prefetch_related(
        *_ORDER_PARTS) if payments is None else payments
    out = []
    for payment in rows:
        for shop_id, share in purchase_shares(payment).items():
            if shop_id != payment.store_id:
                markup = (payment.share_markup * share['units']).quantize(CENT)
                out.append((payment, shop_id, share['cost'], markup))
    return out


def share_debts():
    """``[(debtor_id, creditor_id, amount)]``: added to what the shops owe each
    other (``store_stock.balances``)."""
    return [(shop_id, payment.store_id, cost + markup) for payment, shop_id, cost, markup in _shares()]


def share_margins(start, end):
    """The markup on purchase shares, as ``[(store_id, day, amount)]``: like a
    transfer's, plus for the shop that paid and minus for the other."""
    payments = (SupplierPayment.objects.filter(paid_on__gte=start, paid_on__lte=end, share_markup__gt=0)
                .select_related('inbound_order').prefetch_related(*_ORDER_PARTS))
    out = []
    for payment, shop_id, _cost, markup in _shares(payments):
        if markup:
            out.append((payment.store_id, payment.paid_on, markup))
            out.append((shop_id, payment.paid_on, -markup))
    return out


def recent_payments(limit=30, store=None):
    """The last payments, or those ``store`` made (see ``with_parts``)."""
    return with_parts(list(_in_shop(SupplierPayment.objects, store)
                           .select_related('store', 'inbound_order__supplier')
                           .prefetch_related(*_ORDER_PARTS)[:limit]))


def with_parts(payments):
    """``payment.parts`` (``[{label, cost}]``): whose goods it paid for, only where
    that is more than the paying shop's own; else empty."""
    labels = shop_labels()
    for payment in payments:
        shares = purchase_shares(payment)
        payment.parts = ([{'label': labels.get(k, 'No shop'), 'cost': v['cost']} for k, v in shares.items()]
                         if set(shares) - {payment.store_id} else [])
    return payments


# ------------------------------------------------------------ the month
def _in_shop(queryset, store, field='store'):
    return queryset if store is None else queryset.filter(**{field: store})


def _sum(queryset, field='amount'):
    return queryset.aggregate(total=Sum(field))['total'] or ZERO


def previous_month(start):
    return (start - timedelta(days=1)).replace(day=1)


def _spent_by_category(period_start, period_end, store):
    rows = (_in_shop(Expense.objects.filter(period__gte=period_start, period__lte=period_end), store)
            .values('category_id', 'category__name', 'category__sort_order').annotate(total=Sum('amount')))
    return {row['category__name']: (row['total'], row['category__sort_order'], row['category_id']) for row in rows}


def month_profit(start, end, store=None):
    """``{gross, charges, by_category: [{category, amount, previous}], expenses, net}``.

    Gross counts every category and channel, net of card fees and, for one
    shop, with the transfer markup. Shipping and fees taken from customers are
    not sales, so they are added here: the carrier's bill is an expense.
    Expenses count by the month they belong to, paid or not. Supplier payments
    never appear: the goods reach gross profit as cost of sale.
    """
    gross = compute_period_headline(start, end, [], True, store)['profit']
    charges = _sum(_in_shop(SaleOrderCharge.objects.filter(order__created_at__date__gte=start,
                                                           order__created_at__date__lte=end), store, 'order__store'))
    now = _spent_by_category(start, end, store)
    prior_start = previous_month(start)
    before = _spent_by_category(prior_start, start - timedelta(days=1), store)
    names = sorted(set(now) | set(before), key=lambda n: ((now.get(n) or before[n])[1], n))
    rows = [{'category': name, 'category_id': (now.get(name) or before[name])[2],
             'amount': now.get(name, (ZERO,))[0], 'previous': before.get(name, (ZERO,))[0]} for name in names]
    expenses = sum((row['amount'] for row in rows), ZERO)
    return {'gross': gross, 'charges': charges, 'by_category': rows, 'expenses': expenses,
            'net': gross + charges - expenses}


def month_cash(start, end, store=None):
    """The money that moved in the month, by when it moved.

    ``{cash: {in, out, net}, bank: {...}, net, owner_paid, lines: [{label, cash, bank}]}``.
    Cash tenders are Cash; card, MB WAY and IOU payments other than cash are
    Bank. A settlement between the shops is Cash and shows for one shop only:
    over all of them it cancels. What the owner paid personally left neither.
    """
    lines = []

    def line(label, cash=ZERO, bank=ZERO):
        lines.append({'label': label, 'cash': cash, 'bank': bank})

    tenders = (_in_shop(SaleOrderPayment.objects.filter(order__created_at__date__gte=start,
                                                        order__created_at__date__lte=end), store, 'order__store')
               .values('method', 'order__is_return').annotate(total=Sum('amount')))
    sales = {'cash': ZERO, 'bank': ZERO}
    refunds = {'cash': ZERO, 'bank': ZERO}
    for row in tenders:
        (refunds if row['order__is_return'] else sales)['cash' if row['method'] == 'cash' else 'bank'] += row['total']
    # orders from before payments were recorded, and sales with no order
    legacy = (_in_shop(Sale.objects.filter(order__payments__isnull=True), store)
              .annotate(at=Coalesce('order__created_at', 'date'))
              .filter(at__date__gte=start, at__date__lte=end))
    for sale in legacy.only('unit_price', 'quantity', 'payment_method'):
        sales['cash' if sale.payment_method == 'cash' else 'bank'] += sale.unit_price * sale.quantity
    line('Sales', sales['cash'], sales['bank'])
    if any(refunds.values()):
        line('Refunds', refunds['cash'], refunds['bank'])

    collected = {'cash': ZERO, 'bank': ZERO}
    payments = _in_shop(ARPayment.objects.filter(created_at__date__gte=start, created_at__date__lte=end),
                        store, 'invoice__store')
    for row in payments.values('method').annotate(total=Sum('amount')):
        collected['cash' if row['method'] == 'cash' else 'bank'] += row['total']
    if any(collected.values()):
        line('IOU collected', collected['cash'], collected['bank'])

    fees = _sum(_in_shop(SaleOrder.objects.filter(created_at__date__gte=start, created_at__date__lte=end), store),
                'card_fee')
    if fees:
        line('Card fees', ZERO, -fees)

    owner_paid = ZERO

    def spent(label, queryset):
        nonlocal owner_paid
        paid = {row['method']: row['total'] for row in queryset.values('method').annotate(total=Sum('amount'))}
        owner_paid += paid.get('owner', ZERO)
        if paid.get('cash') or paid.get('bank'):
            line(label, -paid.get('cash', ZERO), -paid.get('bank', ZERO))

    funding = _in_shop(OwnerFunding.objects.filter(date__gte=start, date__lte=end), store)
    for kind, label, sign in ((OwnerFunding.IN, 'Owner put in', 1), (OwnerFunding.OUT, 'Owner took out', -1)):
        moved = {row['method']: row['total'] for row in
                 funding.filter(kind=kind).values('method').annotate(total=Sum('amount'))}
        if moved:
            line(label, sign * moved.get('cash', ZERO), sign * moved.get('bank', ZERO))

    spent('Expenses', _in_shop(Expense.objects.filter(paid_on__gte=start, paid_on__lte=end), store))
    spent('Supplier payments', _in_shop(SupplierPayment.objects.filter(paid_on__gte=start, paid_on__lte=end), store))

    if store is not None and SHOPS_LINKED:
        settled = StoreSettlement.objects.filter(settled_on__gte=start, settled_on__lte=end, cleared=False)
        got, gave = _sum(settled.filter(payee=store)), _sum(settled.filter(payer=store))
        if got or gave:
            line('Between shops', got - gave)

    def totals(key):
        came = sum((row[key] for row in lines if row[key] > 0), ZERO)
        went = -sum((row[key] for row in lines if row[key] < 0), ZERO)
        return {'in': came, 'out': went, 'net': came - went}

    cash, bank = totals('cash'), totals('bank')
    return {'cash': cash, 'bank': bank, 'net': cash['net'] + bank['net'], 'owner_paid': owner_paid, 'lines': lines}


def unpaid(store=None, groups=None):
    """``{expenses, suppliers, total}``, all shops or ``store``'s own part.
    ``groups``: payables(store), when already read."""
    expenses = _sum(_in_shop(Expense.objects.filter(paid_on__isnull=True), store))
    suppliers = sum((g['owed'] for g in (payables(store) if groups is None else groups)), ZERO)
    return {'expenses': expenses, 'suppliers': suppliers, 'total': expenses + suppliers}


def profit_rows(profit, columns):
    """The profit table: ``[{label, total, shops, kind}]``, with a figure for
    each of ``columns`` (``{shop, profit}``) where All stores shows them."""
    def rows_of(key):
        return [c['profit'][key] for c in columns]

    def spent_in(column, name):
        return next((r['amount'] for r in column['profit']['by_category'] if r['category'] == name), ZERO)

    rows = [{'label': 'Gross profit', 'total': profit['gross'], 'shops': rows_of('gross'), 'kind': ''}]
    if profit['charges'] or any(rows_of('charges')):
        rows.append({'label': 'Shipping and fees charged', 'total': profit['charges'],
                     'shops': rows_of('charges'), 'kind': ''})
    for row in profit['by_category']:
        if row['amount']:
            rows.append({'label': row['category'], 'total': -row['amount'],
                         'shops': [-spent_in(c, row['category']) for c in columns], 'kind': ''})
    rows.append({'label': 'Net profit', 'total': profit['net'], 'shops': rows_of('net'), 'kind': 'total'})
    return rows


# ------------------------------------------------------- the owner's money
def save_funding(*, store, kind, amount, date, method, note, user, row=None):
    if store is None:
        raise ValidationError('Choose the shop.')
    if kind not in (OwnerFunding.IN, OwnerFunding.OUT):
        raise ValidationError('Choose put in or taken out.')
    if amount is None or amount <= 0:
        raise ValidationError('Enter the amount.')
    if date is None:
        raise ValidationError('Choose the day.')
    if method not in dict(SHOP_METHODS):
        raise ValidationError('Choose cash or bank.')
    changed = row is not None
    row = row or OwnerFunding(created_by=user)
    row.store, row.kind, row.amount, row.date = store, kind, amount.quantize(CENT), date
    row.method, row.note = method, (note or '')[:200]
    row.save()
    log(user, 'changed' if changed else 'added', 'owner money', row.id,
        f'{row.get_kind_display()} · {store.name} · €{row.amount} · {date}')
    return row


def owner_summary(until, store=None):
    """``{in, out, paid_by_owner, invested, net}`` up to ``until``. What the
    owner paid straight from their pocket counts as money put in."""
    funding = _in_shop(OwnerFunding.objects.filter(date__lte=until), store)
    put_in, taken = _sum(funding.filter(kind=OwnerFunding.IN)), _sum(funding.filter(kind=OwnerFunding.OUT))
    paid = (_sum(_in_shop(Expense.objects.filter(method='owner', paid_on__lte=until), store))
            + _sum(_in_shop(SupplierPayment.objects.filter(method='owner', paid_on__lte=until), store)))
    invested = put_in + paid
    return {'in': put_in, 'out': taken, 'paid_by_owner': paid, 'invested': invested, 'net': invested - taken}


def business_value(owed=None):
    """What the business holds and owes now, for all shops:
    ``{stock, on_the_way, receivable, owed_suppliers, unpaid_expenses, value}``.
    Stock is at cost. Goods on the way count, at cost: what is owed for them is
    counted against, and what was paid ahead would otherwise vanish. Cash in hand
    and in the bank are not recorded, so they are left out."""
    line_cost = ExpressionWrapper(F('remaining') * F('cost_price'),
                                  output_field=DecimalField(max_digits=14, decimal_places=2))
    stock = (Purchase.objects.filter(remaining__gt=0, product__archived_at__isnull=True)
             .aggregate(total=Sum(line_cost))['total'] or ZERO)
    pending = InboundOrder.objects.filter(status='pending_receipt').prefetch_related('pending_items')
    on_the_way = sum((order_coming(order) for order in pending), ZERO)
    receivable = sum((i.total_amount - i.amount_paid for i in ARInvoice.objects.exclude(status='paid')), ZERO)
    owed = unpaid() if owed is None else owed
    value = stock + on_the_way + receivable - owed['suppliers'] - owed['expenses']
    return {'stock': stock, 'on_the_way': on_the_way, 'receivable': receivable, 'owed_suppliers': owed['suppliers'],
            'unpaid_expenses': owed['expenses'], 'value': value}


def profit_to_date(until, store=None):
    """Net profit from the month Finance started (``payables_from``), the first
    one expenses exist for, to ``until``: its first month is that month's net."""
    start = BusinessSettings.get().payables_from
    if start is None or until < start.replace(day=1):
        return ZERO
    start = start.replace(day=1)
    gross = compute_period_headline(start, until, [], True, store)['profit']
    charges = _sum(_in_shop(SaleOrderCharge.objects.filter(order__created_at__date__gte=start,
                                                           order__created_at__date__lte=until), store, 'order__store'))
    spent = _sum(_in_shop(Expense.objects.filter(period__gte=start, period__lte=until), store))
    return gross + charges - spent
