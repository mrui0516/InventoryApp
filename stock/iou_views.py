"""IOU: what customers owe, its payments and its lines."""
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .forms import ARInvoiceForm, ARPaymentForm
from .models import ARInvoice, ARItem, Customer
from .permissions import has_manager_access, manager_required
from .stores import resolve_active_store, scope_sales_by_store, store_for_new_sale


@login_required
@manager_required
def ar_new_view(request):
    # 读取 GET 里的预选客户
    pre_id = (request.GET.get('customer') or '').strip()
    pre_customer = None
    if pre_id.isdigit():
        pre_customer = Customer.objects.filter(id=int(pre_id)).only('id', 'name', 'nif').first()

    if request.method == 'POST':
        form = ARInvoiceForm(request.POST)
        if form.is_valid():
            invoice = form.save(commit=False)

            #  兜底：若表单未包含 customer 字段，则用隐藏域 customer 赋值
            if not getattr(invoice, 'customer_id', None):
                post_cust_id = (request.POST.get('customer') or '').strip()
                if post_cust_id.isdigit():
                    invoice.customer_id = int(post_cust_id)

            invoice.store = store_for_new_sale(request)
            invoice.total_amount = Decimal('0.00')
            invoice.save()

            total = Decimal('0.00')
            product_names = request.POST.getlist('product_name')
            quantities = request.POST.getlist('quantity')
            unit_prices = request.POST.getlist('unit_price')

            for name, qty, price in zip(product_names, quantities, unit_prices):
                try:
                    qty = int(qty)
                    price = Decimal(price)
                    ARItem.objects.create(
                        invoice=invoice,
                        product_name=name,
                        quantity=qty,
                        unit_price=price
                    )
                    total += qty * price
                except Exception:
                    continue

            invoice.total_amount = total
            paid = invoice.amount_paid or Decimal('0')
            invoice.status = 'paid' if paid >= total else ('partial' if paid > 0 else 'unpaid')
            invoice.save()

            messages.success(request, f"IOU #{invoice.id} created, total €{total:.2f}.")
            return redirect('ar_detail', invoice_id=invoice.id)
        else:
            messages.error(request, "Please fix the highlighted fields.")
    else:
        # GET 时把预选客户灌入初始值（如果表单包含 customer 字段会生效）
        init = {}
        if pre_customer:
            init['customer'] = pre_customer.id
        form = ARInvoiceForm(initial=init)

    return render(request, 'stock/ar_new.html', {
        'form': form,
        'pre_customer': pre_customer,  # 模板里用来预填隐藏域与搜索框
    })


@login_required
@manager_required
def ar_list_view(request):
    q = request.GET.get('q', '')
    status = request.GET.get('status', '')
    sort = request.GET.get('sort', '-id')
    show_sensitive = has_manager_access(request.user)

    active_store, store_is_all = resolve_active_store(request)
    invoices = scope_sales_by_store(ARInvoice.objects.all(), active_store, store_is_all)
    if q:
        invoices = invoices.filter(customer__name__icontains=q)
    if status:
        invoices = invoices.filter(status=status)

    invoices = invoices.order_by(sort)

    totals = invoices.aggregate(
        total_amount=Sum('total_amount') or 0,
        total_paid=Sum('amount_paid') or 0,
    )
    totals['balance'] = (totals['total_amount'] or 0) - (totals['total_paid'] or 0)

    context = {
        'q': q,
        'status': status,
        'sort': sort,
        'filters_on': sort == 'date',
        'invoices': invoices,
        'totals': totals,
        'show_sensitive': show_sensitive,
    }
    return render(request, 'stock/ar_list.html', context)


@login_required
@manager_required
def ar_detail_view(request, invoice_id):
    invoice = get_object_or_404(ARInvoice.objects.select_related('customer'), id=invoice_id)
    items = invoice.items.all().order_by('id')
    pay_form = ARPaymentForm()
    return render(request, 'stock/ar_detail.html', {
        'invoice': invoice,
        'items': items,
        'pay_form': pay_form,
        'show_sensitive': has_manager_access(request.user),
    })


@require_POST
@login_required
@manager_required
def ar_add_payment_view(request, invoice_id):
    invoice = get_object_or_404(ARInvoice, id=invoice_id)
    form = ARPaymentForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Invalid payment.")
        return redirect('ar_detail', invoice_id=invoice.id)

    payment = form.save(commit=False)
    payment.invoice = invoice
    payment.save()

    # 汇总已付并更新状态
    total_paid = invoice.payments.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    invoice.amount_paid = total_paid
    if total_paid >= invoice.total_amount:
        invoice.status = 'paid'
    elif total_paid > 0:
        invoice.status = 'partial'
    else:
        invoice.status = 'unpaid'
    invoice.save()

    messages.success(request, f"Payment €{payment.amount:.2f} recorded.")
    return redirect('ar_detail', invoice_id=invoice.id)


@require_POST
@login_required
@manager_required
def ar_add_items_view(request, invoice_id):
    invoice = get_object_or_404(ARInvoice, id=invoice_id)

    names = request.POST.getlist('product_name')
    quantities = request.POST.getlist('quantity')
    prices = request.POST.getlist('unit_price')

    total_added = Decimal('0.00')

    for name, qty, price in zip(names, quantities, prices):
        if not name.strip():
            continue
        try:
            qty = int(qty)
            price = Decimal(price)
        except:
            continue
        ARItem.objects.create(
            invoice=invoice,
            product_name=name.strip(),
            quantity=qty,
            unit_price=price
        )
        total_added += qty * price

    # 更新总金额
    invoice.total_amount += total_added
    paid = invoice.amount_paid or Decimal('0')
    invoice.status = 'paid' if paid >= invoice.total_amount else ('partial' if paid > 0 else 'unpaid')
    invoice.save()

    messages.success(request, f"{len(names)} item(s) added, +€{total_added:.2f}.")
    return redirect('ar_detail', invoice_id=invoice.id)
