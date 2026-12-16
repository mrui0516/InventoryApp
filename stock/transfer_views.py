"""Transfers between the shops (services/store_stock.py)."""
import json
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date

from .models import Product
from .permissions import manager_required
from .services.product_display import build_product_label


@login_required
@manager_required
def stock_transfers_view(request):
    """Goods between the shops: what they owe each other, settling it, moving
    stock by hand (or free, while the counts are put right), undoing a move,
    waiving a sale's debt, and the history of both."""
    from django.utils.http import url_has_allowed_host_and_scheme
    from .models import StockTransfer, StoreSettlement
    from .services import store_stock
    shops = store_stock.active_stores()
    by_id = {s.id: s for s in shops}
    if request.method == 'POST':
        action = request.POST.get('action')
        nxt = (request.POST.get('next') or '').strip()
        back = nxt if nxt and url_has_allowed_host_and_scheme(
            nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()) else None
        try:
            if action == 'move':
                try:
                    src_id, dst_id = (int(x) for x in (request.POST.get('direction') or '').split('-'))
                except (TypeError, ValueError):
                    raise ValueError('Choose which way the goods go.')
                src, dst = by_id.get(src_id), by_id.get(dst_id)
                if src is None or dst is None:
                    raise ValueError('Choose which way the goods go.')
                wanted = {}
                for raw_id, raw_qty in zip(request.POST.getlist('product_id'), request.POST.getlist('quantity')):
                    if raw_id.isdigit() and raw_qty.strip().isdigit() and int(raw_qty) > 0:
                        wanted[int(raw_id)] = wanted.get(int(raw_id), 0) + int(raw_qty)
                # One product by barcode: the product page's "Move between shops" sends this.
                barcode = (request.POST.get('barcode') or '').strip()
                if not wanted and 'barcode' in request.POST:
                    product = Product.objects.filter(barcode=barcode).first() if barcode else None
                    if product is None:
                        raise ValueError(f'No product with barcode {barcode or "(empty)"}.')
                    raw_qty = (request.POST.get('quantity') or '').strip()
                    if not raw_qty.isdigit() or int(raw_qty) < 1:
                        raise ValueError('Choose a quantity.')
                    wanted[product.id] = int(raw_qty)
                products = Product.objects.in_bulk(list(wanted))
                if not products:
                    raise ValueError('Add the products to move.')
                free = request.POST.get('free') == '1'
                transfer, owed = None, Decimal('0.00')
                # One transfer for the lot, and all or nothing: a shop short of
                # one product stops the whole move.
                with transaction.atomic():
                    for product_id, qty in wanted.items():
                        line = store_stock.move_units(
                            products[product_id], qty, src, dst, transfer=transfer, user=request.user,
                            note=(request.POST.get('note') or '').strip(),
                            reason=StockTransfer.COUNT if free else StockTransfer.MANUAL)
                        transfer = line.transfer
                        owed += line.amount
                request.session['transfer_direction'] = f'{src.id}-{dst.id}'
                units = sum(wanted.values())
                messages.success(request, f'Moved {units} unit(s) of {len(wanted)} product(s) to {dst.name} '
                                          + ('(no charge).' if free else f'(owed €{owed:.2f}).'))
            elif action == 'clear':
                payer, payee = by_id.get(int(request.POST.get('payer') or 0)), by_id.get(int(request.POST.get('payee') or 0))
                if payer is None or payee is None:
                    raise ValueError('Choose the two shops.')
                row = store_stock.clear_debt(payer, payee, user=request.user)
                messages.success(request, f'Cleared: {payer.name} owed {payee.name} €{row.amount:.2f}, now nothing.')
            elif action == 'undo':
                transfer = StockTransfer.objects.select_related('from_store', 'to_store').filter(
                    pk=request.POST.get('transfer') or 0).first()
                if transfer is None:
                    raise ValueError('That transfer is gone already.')
                label = f'#{transfer.id} {transfer.from_store.name} → {transfer.to_store.name}'
                store_stock.undo_transfer(transfer)
                messages.success(request, f'Transfer {label} undone: the goods are back in '
                                          f'{transfer.from_store.name}.')
            elif action == 'waive':
                transfer = StockTransfer.objects.filter(pk=request.POST.get('transfer') or 0).first()
                if transfer is None:
                    raise ValueError('That transfer is gone already.')
                store_stock.waive_transfer(transfer)
                messages.success(request, f'Transfer #{transfer.id} owes nothing now.')
            elif action == 'unsettle':
                settlement = StoreSettlement.objects.filter(pk=request.POST.get('settlement') or 0).first()
                if settlement is None:
                    raise ValueError('That settlement is gone already.')
                settlement.delete()
                messages.success(request, f'Settlement of €{settlement.amount:.2f} deleted.')
            elif action == 'settle':
                payer, payee = by_id.get(int(request.POST.get('payer') or 0)), by_id.get(int(request.POST.get('payee') or 0))
                if payer is None or payee is None:
                    raise ValueError('Choose the two shops.')
                try:
                    amount = Decimal((request.POST.get('amount') or '').replace(',', '.'))
                except InvalidOperation:
                    raise ValueError('Enter the amount paid.')
                settled_on = parse_date(request.POST.get('settled_on') or '') or timezone.localdate()
                store_stock.settle(payer, payee, amount.quantize(Decimal('0.01')), settled_on=settled_on,
                                   user=request.user, note=(request.POST.get('note') or '').strip())
                messages.success(request, f'{payer.name} paid {payee.name} €{amount:.2f}.')
        except ValidationError as e:
            messages.error(request, '; '.join(e.messages))
        except ValueError as e:
            messages.error(request, str(e))
        return redirect(back or 'stock_transfers')

    transfers = list(StockTransfer.objects.select_related('from_store', 'to_store', 'created_by')
                     .prefetch_related('lines__product')[:100])
    settlements = list(StoreSettlement.objects.select_related('payer', 'payee', 'created_by')[:60])
    return render(request, 'stock/stock_transfers.html', {
        'balances': store_stock.balances(),
        'markup': store_stock.transfer_markup(),
        'directions': [{'value': f'{a.id}-{b.id}', 'label': f'{a.name} → {b.name}'}
                       for a in shops for b in shops if a.id != b.id],
        'last_direction': request.session.get('transfer_direction', ''),
        'transfers': transfers,
        'settlements': settlements,
        'today': timezone.localdate(),
        'shops_json': json.dumps([{'id': str(s.id), 'label': s.name.split()[0]} for s in shops]),
    })


@login_required
@manager_required
def transfer_search(request):
    """Products some shop holds, for New transfer: name, EAN and each shop's units."""
    from .services import store_stock
    from .services.product_search import product_search_q
    query = (request.GET.get('q') or '').strip()
    if len(query) < 2:
        return JsonResponse({'results': []})
    products = list(Product.objects.filter(product_search_q(query)).order_by('brand', 'name')[:200])
    held = store_stock.stock_by_store([p.id for p in products])
    rows = []
    for product in products:
        stock = {str(shop_id): units for shop_id, units in held.get(product.id, {}).items() if shop_id and units}
        if stock:
            rows.append({'id': product.id, 'name': build_product_label(product), 'ean': product.barcode or '',
                         'stock': stock})
        if len(rows) == 15:
            break
    return JsonResponse({'results': rows})
