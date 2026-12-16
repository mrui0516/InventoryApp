"""Stock put right by hand from the product page."""
import json
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from .models import Product, Purchase, StockAdjustmentLog, Store
from .permissions import has_manager_access
from .services.inventory import build_inventory_snapshot
from .services.stock_ops import consume_stock_fifo, last_cost
from .stores import resolve_active_store


def _adjust_reason(data):
    """``{reason, note}`` of a stock change made by hand; a reason is required."""
    reason = str(data.get('reason') or '').strip()
    if reason not in dict(StockAdjustmentLog.REASON_CHOICES):
        raise ValueError('Choose why the stock changes.')
    return {'reason': reason, 'note': str(data.get('note') or '').strip()[:200]}


# API: 调整单个购买批次的 remaining
@login_required
@require_POST
def api_adjust_purchase_stock(request):
    """
    POST JSON:
    {
      "purchase_id": 456,
      "new_remaining": 50
    }
    """
    if not has_manager_access(request.user):
        return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)

    try:
        data = json.loads(request.body.decode('utf-8') if isinstance(request.body, bytes) else request.body)
        purchase_id = int(data.get('purchase_id', 0))
        new_remaining = int(data.get('new_remaining', 0))

        if new_remaining < 0:
            return JsonResponse({'success': False, 'error': 'Stock cannot be negative'})

        purchase = get_object_or_404(Purchase.objects.select_related('product'), pk=purchase_id)
        if new_remaining > purchase.quantity:
            return JsonResponse({'success': False, 'error': 'Remaining stock cannot exceed original quantity'})
        why = _adjust_reason(data)

        with transaction.atomic():
            old_remaining = purchase.remaining
            # 条件更新：仅当 remaining 未被并发修改时才写入（SQLite 上 select_for_update 是 no-op）
            updated = Purchase.objects.filter(pk=purchase.pk, remaining=old_remaining).update(
                remaining=new_remaining
            )
            if not updated:
                return JsonResponse({'success': False, 'error': 'Stock changed concurrently, please retry.'})

            StockAdjustmentLog.objects.create(
                user=request.user,
                product=purchase.product,
                purchase=purchase,
                adjustment_type='purchase_remaining',
                old_value=old_remaining,
                new_value=new_remaining,
                store=purchase.store,
                cost=(purchase.cost_price or Decimal('0')) * abs(new_remaining - old_remaining),
                **why,
            )
            inventory_snapshot = build_inventory_snapshot(purchase.product)

            from .services.pricing import sync_perfume_price
            sync_perfume_price(purchase.product)

        return JsonResponse({
            'success': True,
            'message': f'Updated remaining from {old_remaining} to {new_remaining}',
            'old_remaining': old_remaining,
            'new_remaining': new_remaining,
            'inventory_snapshot': inventory_snapshot,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


# API: one shop's part of a purchase (one or more batches) corrected as one number
@login_required
@require_POST
def api_adjust_batch_group(request):
    """POST JSON ``{"purchase_ids": [1, 2], "new_remaining": 3}``.

    The batches are one shop's part of one purchase (the edit page shows them
    as one cell). Fewer units come off the oldest batches first, as selling
    takes them; more go back into the newest that have room. Each changed
    batch is logged like a single correction."""
    if not has_manager_access(request.user):
        return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)
    try:
        data = json.loads(request.body.decode('utf-8') if isinstance(request.body, bytes) else request.body)
        ids = [int(x) for x in data.get('purchase_ids') or []]
        target = int(data.get('new_remaining', 0))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Enter a whole number.'})
    try:
        why = _adjust_reason(data)
    except ValueError as e:
        return JsonResponse({'success': False, 'error': str(e)})
    batches = list(Purchase.objects.select_related('product').filter(pk__in=ids).order_by('date', 'id'))
    if not batches or len(batches) != len(set(ids)):
        return JsonResponse({'success': False, 'error': 'Those batches are gone. Reload the page.'})
    if len({(b.product_id, b.store_id) for b in batches}) != 1:
        return JsonResponse({'success': False, 'error': 'Those batches are not one shop\'s part of one product.'})
    capacity = sum(b.quantity for b in batches)
    if target < 0:
        return JsonResponse({'success': False, 'error': 'Stock cannot be negative'})
    if target > capacity:
        return JsonResponse({'success': False, 'error': f'At most {capacity}: that is how many came in.'})
    current = sum(b.remaining for b in batches)
    product = batches[0].product
    with transaction.atomic():
        change = target - current
        order = batches if change < 0 else list(reversed(batches))
        for batch in order:
            if change == 0:
                break
            new = (max(batch.remaining + change, 0) if change < 0
                   else min(batch.remaining + change, batch.quantity))
            if new == batch.remaining:
                continue
            updated = Purchase.objects.filter(pk=batch.pk, remaining=batch.remaining).update(remaining=new)
            if not updated:
                transaction.set_rollback(True)
                return JsonResponse({'success': False, 'error': 'Stock changed concurrently, please retry.'})
            StockAdjustmentLog.objects.create(
                user=request.user, product=product, purchase=batch, adjustment_type='purchase_remaining',
                old_value=batch.remaining, new_value=new, store=batch.store,
                cost=(batch.cost_price or Decimal('0')) * abs(new - batch.remaining), **why)
            change -= new - batch.remaining
        inventory_snapshot = build_inventory_snapshot(product)
        from .services.pricing import sync_perfume_price
        sync_perfume_price(product)
    return JsonResponse({'success': True, 'old_remaining': current, 'new_remaining': target,
                         'inventory_snapshot': inventory_snapshot})


# API: 调整产品总库存（按 FIFO 创建/移除批次）
@login_required
@require_POST
def api_adjust_total_stock(request):
    """
    POST JSON:
    {
      "product_id": 271,
      "new_total_stock": 100,
      "store_id": 2          (optional: the active store, else the default)
    }

    The total is the store's: stock is counted per shop.
    """
    if not has_manager_access(request.user):
        return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)

    try:
        data = json.loads(request.body.decode('utf-8') if isinstance(request.body, bytes) else request.body)
        product_id = int(data.get('product_id', 0))
        new_total = int(data.get('new_total_stock', 0))

        if new_total < 0:
            return JsonResponse({'success': False, 'error': 'Stock cannot be negative'})

        product = get_object_or_404(Product, pk=product_id)
        store = Store.objects.filter(pk=data.get('store_id')).first() if data.get('store_id') else None
        if store is None:
            active, _is_all = resolve_active_store(request)
            store = active or Store.get_default()

        from .services.store_stock import store_units
        with transaction.atomic():
            current_total = store_units(product, store) if store is not None else product.total_stock()
            difference = new_total - current_total

            if difference == 0:
                return JsonResponse({
                    'success': True,
                    'message': 'No change needed',
                    'inventory_snapshot': build_inventory_snapshot(product),
                })

            why = _adjust_reason(data)
            if difference > 0:
                # At what the product last cost: at 0 the units would sell as pure profit.
                unit_cost = last_cost(product)
                cost = unit_cost * difference
                Purchase.objects.create(
                    product=product,
                    supplier=None,
                    quantity=difference,
                    cost_price=unit_cost,
                    remaining=difference,
                    inbound_order=None,
                    store=store,
                )
                message = f'Increased stock by {difference}'
            else:
                # 复用 FIFO 原子条件扣减：SQLite 上 select_for_update 是 no-op，
                # consume_stock_fifo 用条件 UPDATE 保证并发安全
                cost = consume_stock_fifo(product, abs(difference), store, own_only=True)
                message = f'Decreased stock by {abs(difference)}'

            from .services.pricing import sync_perfume_price
            sync_perfume_price(product)

            StockAdjustmentLog.objects.create(
                user=request.user,
                product=product,
                purchase=None,
                adjustment_type='total_stock',
                old_value=current_total,
                new_value=new_total,
                store=store,
                cost=cost,
                **why,
            )
            inventory_snapshot = build_inventory_snapshot(product)

        return JsonResponse({
            'success': True,
            'message': message,
            'inventory_snapshot': inventory_snapshot,
        })
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': '; '.join(e.messages)})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})
