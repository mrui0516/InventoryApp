"""One sale order: its page and its receipt."""
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from .models import PrintProfile
from .permissions import (
    has_admin_access, has_manager_access, has_order_reconciliation_access, has_sales_sensitive_access,
)
from .services.dashboard import order_tender_amounts, payment_rows
from .services.product_display import build_product_label, get_product_image_url
from .view_helpers import _order_for_user


@login_required
def sale_order_receipt_pdf(request, order_id):
    """The A4 receipt, as a PDF in the quote's look, opened in the browser to
    print or share. Payments come from the order's own split, as on Today."""
    from .services import receipt_pdf
    order = _order_for_user(request, order_id)
    items = list(order.items.select_related('product').order_by('id'))
    for item in items:
        item.line_total = (item.unit_price or Decimal('0.00')) * item.quantity
    total = sum((item.line_total for item in items), Decimal('0.00'))
    pay = order_tender_amounts(order, total, items)
    payments = [(method, amount) for method, amount in
                sorted(pay.items(), key=lambda kv: (-kv[1], kv[0] or '')) if method and amount]
    charges = list(order.charges.all())

    customer = order.customer
    profile = PrintProfile.get_for_store(order.store)
    pdf = receipt_pdf.build_receipt_pdf(
        profile=profile,
        order_id=order.id,
        created_label=timezone.localtime(order.created_at).strftime('%d/%m/%Y %H:%M'),
        store_name=order.store.name if order.store_id else '',
        customer_name=customer.name if customer else '',
        customer_phone=(customer.phone or '') if customer else '',
        customer_nif=(customer.nif or '') if customer else '',
        # "Tester": the shop's opened bottle, sold and marked (2026-11-26).
        lines=[{'title': build_product_label(item.product) + (' (Tester)' if item.is_sample else ''),
                'barcode': item.product.barcode if item.product else '',
                'quantity': item.quantity, 'unit_price': item.unit_price or Decimal('0.00'),
                'line_total': item.line_total} for item in items],
        total=total + sum((c.amount for c in charges), Decimal('0.00')),
        payments=payments,
        footer_note=profile.footer_note,
        charges=[(c.label, c.amount) for c in charges],
        is_return=order.is_return, return_of=order.return_of_id,
    )
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{"devolucao" if order.is_return else "recibo"}-{order.id}.pdf"'
    return response


@login_required
def sale_order_detail_view(request, order_id):
    order = _order_for_user(request, order_id)
    # The A4 print is a PDF now; old "?print=1&layout=a4" links land on it.
    if request.GET.get('print') == '1' and request.GET.get('layout') != 'pos':
        return redirect('sale_order_receipt_pdf', order_id=order.id)
    items = list(
        order.items
        .select_related('product', 'product__brand_master', 'product__series_master')
        .order_by('id')
    )

    show_sensitive = has_manager_access(request.user)
    show_sales_sensitive = has_sales_sensitive_access(request.user)
    show_order_financials = has_order_reconciliation_access(request.user)
    can_print_receipt = request.user.is_authenticated
    print_mode = request.GET.get('print') == '1'
    print_layout = 'pos' if request.GET.get('layout') == 'pos' else 'a4'
    show_receipt_amounts = show_order_financials

    total_qty = sum(i.quantity for i in items)
    total_amount = sum((i.unit_price * i.quantity for i in items), Decimal('0.00'))

    for i in items:
        i.display_name = build_product_label(i.product)
        i.line_total = (i.unit_price or Decimal('0.00')) * i.quantity
        i.image_url = get_product_image_url(i.product)
    # The order's own payment split (as Today and the receipt read it), which
    # covers shipping and fees too; it used to add up each line's method.
    pay_break = {m: a for m, a in sorted(order_tender_amounts(order, total_amount, items).items(),
                                         key=lambda kv: (-kv[1], kv[0] or '')) if m and a}
    charges = list(order.charges.all())
    charges_total = sum((c.amount for c in charges), Decimal('0.00'))

    shop_profile = PrintProfile.get_for_store(order.store)
    back_url = request.GET.get('next', '').strip() or reverse('sale_order_detail', args=[order.id])

    context = {
        'order': order,
        'items': items,
        'total_qty': total_qty,
        'total_amount': total_amount,
        'charges': charges,
        'grand_total': total_amount + charges_total,
        'pay_break': dict(pay_break),
        'payment_rows': payment_rows(pay_break),
        'returns': list(order.returns.all()),
        'can_admin_correct': has_admin_access(request.user),
        'can_print_receipt': can_print_receipt,
        'print_mode': print_mode,
        'print_layout': print_layout,
        'show_receipt_amounts': show_receipt_amounts,
        'show_sensitive': show_sensitive,
        'show_sales_sensitive': show_sales_sensitive,
        'show_order_financials': show_order_financials,
        'print_a4_url': reverse('sale_order_receipt_pdf', args=[order.id]),
        'print_pos_url': f"{reverse('sale_order_detail', args=[order.id])}?print=1&layout=pos",
        'edit_print_profile_url': f"{reverse('print_profile_edit')}?{urlencode({'next': back_url})}",
        'shop': {
            'name': shop_profile.name,
            'nif': shop_profile.nif,
            'phone': shop_profile.phone,
            'address': shop_profile.address,
            'email': shop_profile.email,
            'footer_note': shop_profile.footer_note,
        },
    }
    return render(request, 'stock/sale_order_detail.html', context)
