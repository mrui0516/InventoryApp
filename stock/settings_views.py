"""Settings: business rules, shop settings, print header and the stores."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .forms import PrintProfileForm, StoreForm
from .models import Category, PrintProfile, Store
from .permissions import admin_required
from .services.brand_logo import clean_logo
from .stores import ACTIVE_STORE_SESSION_KEY, ALL_STORES, can_switch_store, resolve_active_store


@login_required
@admin_required
def business_rules_view(request):
    """Settings -> Rules: the numbers the business runs on."""
    from .services import rules
    values, errors = {}, []
    if request.method == 'POST':
        values, errors = rules.clean(request.POST)
        if not errors:
            rules.save(values)
            messages.success(request, 'Rules saved.')
            return redirect('business_rules')
    current = rules.rules()
    sections = [{'title': title, 'rows': [
        {'name': name, 'label': label, 'unit': unit,
         'value': request.POST.get(name, '') if errors else getattr(current, name)}
        for name, label, unit, _kind, _low, _high in rows]} for title, rows in rules.SECTIONS]
    return render(request, 'stock/business_rules.html', {'sections': sections, 'errors': errors})


@login_required
@admin_required
def business_settings_view(request):
    """Shop settings: each shop's card fee and monthly sales targets, and the
    markup one shop charges the other per unit moved."""
    from .models import BusinessSettings, SalesTarget
    from .services.store_stock import active_stores
    settings_row = BusinessSettings.get()
    shops = active_stores()
    categories = list(Category.objects.order_by('name'))
    targets = {(t.store_id, t.category_id): t for t in SalesTarget.objects.filter(store__in=shops)}
    errors = []

    def number(raw, low, high):
        raw = (raw or '').strip().replace(',', '.').replace('€', '')
        if raw == '':
            return None
        value = Decimal(raw)
        if value < low or value > high:
            raise InvalidOperation
        return value.quantize(Decimal('0.01'))

    if request.method == 'POST':
        fees, new_targets, markup = {}, {}, None
        for shop in shops:
            try:
                fees[shop.id] = number(request.POST.get(f'card_fee_{shop.id}'), 0, 10)
            except (InvalidOperation, ValueError):
                errors.append(f'{shop.name}: enter the card fee as a percentage between 0 and 10, e.g. 1 or 1.5.')
            for cat in categories:
                try:
                    new_targets[(shop.id, cat.id)] = number(
                        request.POST.get(f'target_{shop.id}_{cat.id}'), 0, Decimal('9999999'))
                except (InvalidOperation, ValueError):
                    errors.append(f'{shop.name} · {cat.name}: enter the monthly target in euro.')
        try:
            markup = number(request.POST.get('transfer_markup'), 0, 1000)
        except (InvalidOperation, ValueError):
            errors.append('Enter the transfer markup in euro, e.g. 3.')
        share_markup = None
        try:
            share_markup = number(request.POST.get('purchase_share_markup'), 0, 1000)
        except (InvalidOperation, ValueError):
            errors.append('Enter the purchase share markup in euro, e.g. 0.')
        name = ' '.join((request.POST.get('company_name') or '').split())[:60]
        logo = None
        if request.FILES.get('company_logo'):
            try:
                logo = clean_logo(request.FILES['company_logo'])
            except ValueError as e:
                errors.append(str(e))
        if not errors:
            with transaction.atomic():
                if name:
                    settings_row.company_name = name
                old_logo = settings_row.company_logo.name
                if logo is not None:
                    settings_row.company_logo.save('logo.png', logo, save=False)
                elif request.POST.get('remove_logo') == '1':
                    settings_row.company_logo = ''
                for shop in shops:
                    if fees.get(shop.id) is not None and fees[shop.id] != shop.card_fee_pct:
                        shop.card_fee_pct = fees[shop.id]
                        shop.save(update_fields=['card_fee_pct'])
                if markup is not None:
                    settings_row.transfer_markup = markup
                if share_markup is not None:
                    settings_row.purchase_share_markup = share_markup
                payer = next((s for s in shops if str(s.id) == request.POST.get('purchasing_store')), None)
                if payer is not None:
                    settings_row.purchasing_store = payer
                if 'portal_name' in request.POST:
                    settings_row.portal_name = request.POST['portal_name'].strip()[:60]
                if 'wholesale_store' in request.POST:
                    settings_row.wholesale_store = next(
                        (s for s in shops if str(s.id) == request.POST.get('wholesale_store')), None)
                settings_row.save(update_fields=['company_name', 'company_logo', 'transfer_markup', 'purchase_share_markup', 'purchasing_store',
                                                 'wholesale_store', 'portal_name', 'updated_at'])
                for (store_id, cat_id), amount in new_targets.items():
                    row = targets.get((store_id, cat_id))
                    if not amount:
                        if row is not None:
                            row.delete()
                    elif row is None:
                        SalesTarget.objects.create(store_id=store_id, category_id=cat_id, monthly_amount=amount)
                    elif row.monthly_amount != amount:
                        row.monthly_amount = amount
                        row.save(update_fields=['monthly_amount', 'updated_at'])
            if old_logo and old_logo != settings_row.company_logo.name:
                settings_row.company_logo.storage.delete(old_logo)
            messages.success(request, 'Shop settings saved.')
            return redirect('business_settings')

    rows = [{'category': cat,
             'cells': [{'shop': shop, 'name': f'target_{shop.id}_{cat.id}',
                        'value': (request.POST.get(f'target_{shop.id}_{cat.id}', '') if errors else
                                  (targets[(shop.id, cat.id)].monthly_amount
                                   if (shop.id, cat.id) in targets else ''))}
                       for shop in shops]}
            for cat in categories]
    return render(request, 'stock/business_settings.html', {
        'settings_row': settings_row,
        'shops': [{'shop': s, 'name': f'card_fee_{s.id}',
                   'value': request.POST.get(f'card_fee_{s.id}', '') if errors else s.card_fee_pct}
                  for s in shops],
        'target_rows': rows,
        'errors': errors,
    })


@login_required
@admin_required
def print_profile_edit_view(request):
    active_store, store_is_all = resolve_active_store(request)
    # A link from Shop settings names the shop, whichever one is being viewed.
    asked = request.GET.get('store', '')
    if asked.isdigit() and can_switch_store(request.user):
        active_store = Store.objects.filter(pk=asked).first() or active_store
    target_store = active_store or Store.get_default()
    profile = PrintProfile.get_for_store(target_store)
    next_url = request.GET.get('next', '').strip() or request.POST.get('next', '').strip() or reverse('dashboard')

    if request.method == 'POST':
        form = PrintProfileForm(request.POST, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, f'Print header updated for {target_store.name if target_store else "the shop"}.')
            return redirect(next_url)
        messages.error(request, 'Please fix the highlighted fields.')
    else:
        form = PrintProfileForm(instance=profile)

    return render(request, 'stock/print_profile_form.html', {
        'form': form,
        'next_url': next_url,
        'target_store': target_store,
        'store_is_all': store_is_all,
    })


@login_required
def set_active_store(request):
    """Managers/admins switch the active store (or 'All stores'). Employees are
    locked to their home store and this is a no-op for them."""
    if request.method == 'POST' and can_switch_store(request.user):
        value = (request.POST.get('store') or '').strip()
        if value == ALL_STORES:
            request.session[ACTIVE_STORE_SESSION_KEY] = ALL_STORES
        elif value.isdigit() and Store.objects.filter(id=int(value), is_active=True).exists():
            request.session[ACTIVE_STORE_SESSION_KEY] = int(value)
    return redirect(request.META.get('HTTP_REFERER') or 'dashboard')


@login_required
@admin_required
def store_list_view(request):
    stores = (
        Store.objects
        .annotate(
            staff_count=Count('staff', distinct=True),
            order_count=Count('sale_orders', distinct=True),
        )
        .order_by('-is_default', 'name')
    )
    return render(request, 'stock/store_list.html', {
        'stores': stores,
        'store_count': stores.count(),
    })


def _store_form_view(request, store):
    if request.method == 'POST':
        form = StoreForm(request.POST, instance=store)
        if form.is_valid():
            saved = form.save()
            # Keep exactly one default store at all times.
            if saved.is_default:
                Store.objects.exclude(pk=saved.pk).update(is_default=False)
            if not Store.objects.filter(is_default=True).exists():
                Store.objects.filter(pk=saved.pk).update(is_default=True)
            messages.success(request, f'Store "{saved.name}" saved.')
            return redirect('store_list')
    else:
        form = StoreForm(instance=store)

    return render(request, 'stock/store_form.html', {
        'form': form,
        'store': store,
        'is_create': store is None,
    })


@login_required
@admin_required
def store_create_view(request):
    return _store_form_view(request, None)


@login_required
@admin_required
def store_edit_view(request, store_id):
    store = get_object_or_404(Store, id=store_id)
    return _store_form_view(request, store)


@login_required
@admin_required
@require_POST
def store_delete_view(request, store_id):
    store = get_object_or_404(Store, id=store_id)
    if store.is_default:
        messages.error(request, 'The default store cannot be deleted. Set another store as default first.')
    elif store.sale_orders.exists() or store.sales.exists() or store.staff.exists() or store.ar_invoices.exists():
        messages.error(request, 'This store has sales, invoices or staff. Deactivate it instead of deleting.')
    else:
        name = store.name
        store.delete()
        messages.success(request, f'Store "{name}" deleted.')
    return redirect('store_list')
