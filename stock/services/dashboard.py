from calendar import month_abbr
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Max, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .days import on_days
from ..models import ARInvoice, ARPayment, Purchase, Sale, SalesTarget
from .profit import sale_profit_map_for_sale_ids
from .sell_through import sell_through
from .store_stock import transfer_margin, transfer_margins

# Stock that arrived less than this many days ago is not a slow mover yet.
SLOW_MOVER_GRACE_DAYS = 30

_LINE_TOTAL_EXPR = ExpressionWrapper(
    F("unit_price") * F("quantity"),
    output_field=DecimalField(max_digits=14, decimal_places=2),
)


def _apply_store(queryset, store):
    """Scope a Sale/SaleOrder/ARInvoice queryset to a store (``None`` = all stores)."""
    return queryset.filter(store=store) if store is not None else queryset


# Retail vs Revenda, by the customer's type. A sale with no customer (walk-in)
# is retail. The order's customer wins over the line's own.
CHANNELS = ("retail", "revenda")


def normalise_channel(value):
    """``'retail'`` / ``'revenda'``, or ``''`` for both."""
    value = (value or "").strip().lower()
    return value if value in CHANNELS else ""


def _revenda_sales_q():
    return (Q(order__customer__kind="revenda")
            | Q(order__customer__isnull=True, customer__kind="revenda"))


def _apply_channel(sales_qs, channel):
    """Scope a Sale queryset to one channel (``''`` = both)."""
    if channel == "revenda":
        return sales_qs.filter(_revenda_sales_q())
    if channel == "retail":
        return sales_qs.exclude(_revenda_sales_q())
    return sales_qs


def _apply_customer_channel(queryset, channel, field="customer"):
    """Scope an ARInvoice / ARPayment queryset by the customer's type."""
    if channel == "revenda":
        return queryset.filter(**{f"{field}__kind": "revenda"})
    if channel == "retail":
        return queryset.exclude(**{f"{field}__kind": "revenda"})
    return queryset


def sales_in_channel(sales_qs, channel):
    """Sale lines of one channel (``''`` = both), for other pages (Today)."""
    return _apply_channel(sales_qs, channel)


def orders_in_channel(orders_qs, channel):
    """SaleOrders of one channel (``''`` = both): a walk-in order is retail."""
    return _apply_customer_channel(orders_qs, channel)


def payment_rows(totals):
    """``{method: amount}`` as ``[{code, label, amount, pct}]``, the largest first;
    ``pct`` is the share of the money moved."""
    labels = dict(Sale.PAYMENT_METHOD_CHOICES)
    whole = sum(abs(amount) for method, amount in totals.items() if method)
    return [{'code': method, 'label': labels.get(method, method.title()), 'amount': amount,
             'pct': round(float(abs(amount)) / float(whole) * 100, 1) if whole else 0}
            for method, amount in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0] or '')) if method and amount]


def order_tender_amounts(order, subtotal, items):
    """Per-payment-method amounts for one order: the money taken for ``subtotal``.

    Reads the authoritative order-level ``SaleOrderPayment`` split so in-line
    split tenders (e.g. card + cash) show up in payment statistics — not just
    the line's primary ``Sale.payment_method``. When a category filter narrows
    the order, the split is scaled to the filtered ``subtotal``. Falls back to
    each line's own method for legacy orders with no recorded tender.

    Shipping and fees (``SaleOrderCharge``) are paid with the goods, so when
    the whole order is in view the full payments come back - goods plus
    charges - and the money collected matches the till. A category filter
    scales them to the filtered goods only: a fee belongs to no category.

    ``order.payments`` (and ``order.charges``) should be prefetched by the
    caller to avoid an N+1.
    """
    result = defaultdict(Decimal)
    payments = list(order.payments.all())
    order_total = sum((payment.amount for payment in payments), Decimal('0.00'))
    charges = sum((c.amount for c in order.charges.all()), Decimal('0.00')) if order.pk else Decimal('0.00')
    if payments and order_total:
        if abs(subtotal + charges - order_total) <= Decimal('0.01'):
            for payment in payments:
                result[payment.method] += payment.amount
        else:
            for payment in payments:
                result[payment.method] += (payment.amount / order_total) * subtotal
        return result
    for item in items:
        line_total = getattr(item, 'line_total', None)
        if line_total is None:
            line_total = (item.unit_price or Decimal('0.00')) * item.quantity
        result[item.payment_method] += line_total
    return result


def _month_start(day):
    return day.replace(day=1)


def _next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def _build_product_label(product):
    if not product:
        return "Unknown product"
    return product.display_name


def _get_product_image_url(product):
    if not product:
        return ""

    for image in product.images.all():
        image_file = getattr(image, "image", None)
        if not image_file:
            continue
        try:
            return image_file.url
        except ValueError:
            continue
    return ""


def resolve_dashboard_month(month_value, today):
    current_month_start = _month_start(today)

    if month_value:
        try:
            selected = datetime.strptime(month_value, "%Y-%m").date()
        except ValueError:
            selected = current_month_start
    else:
        selected = current_month_start

    selected = _month_start(selected)
    if selected > current_month_start:
        selected = current_month_start

    month_end = _next_month(selected) - timedelta(days=1)
    is_current_month = selected == current_month_start
    period_end = today if is_current_month else month_end

    return {
        "month_start": selected,
        "month_end": month_end,
        "period_end": period_end,
        "month_value": selected.strftime("%Y-%m"),
        "month_label": selected.strftime("%B %Y"),
        "scope_label": "Month to date" if is_current_month else "Full month",
        "is_current_month": is_current_month,
        "prev_month_value": (selected - timedelta(days=1)).strftime("%Y-%m"),
        "next_month_value": _next_month(selected).strftime("%Y-%m") if not is_current_month else None,
    }


def compute_period_headline(month_start, period_end, selected_category_ids=None, show_profit=False, store=None,
                            channel=""):
    """Lightweight headline totals for a period (no inventory / AR / supplier work).

    Used for the month-over-month comparison so the prior period does not pay
    for the full snapshot. Profit still requires a FIFO replay and is only
    computed when ``show_profit`` is set.
    """
    selected_category_ids = selected_category_ids or []
    sales_qs = (
        Sale.objects
        .annotate(business_at=Coalesce("order__created_at", "date"))
        .filter(**on_days('business_at', month_start, period_end))
    )
    sales_qs = _apply_channel(_apply_store(sales_qs, store), channel)
    if selected_category_ids:
        sales_qs = sales_qs.filter(product__category_id__in=selected_category_ids)

    agg = sales_qs.aggregate(amount=Sum(_LINE_TOTAL_EXPR), qty=Sum("quantity"))
    sales_amount = agg["amount"] or Decimal("0.00")
    sales_qty = int(agg["qty"] or 0)

    # a return lowers the sales, it is not an order
    non_null_orders = sales_qs.filter(order__isnull=False, order__is_return=False).values("order_id").distinct().count()
    null_order_sales = sales_qs.filter(order__isnull=True).count()
    order_count = non_null_orders + null_order_sales
    avg_ticket = (sales_amount / order_count) if order_count else Decimal("0.00")

    profit = Decimal("0.00")
    if show_profit:
        sale_ids = list(sales_qs.values_list("id", flat=True))
        profit_map = sale_profit_map_for_sale_ids(sale_ids) if sale_ids else {}
        profit = sum(
            (profit_map.get(sale_id, {}).get("profit", Decimal("0.00")) for sale_id in sale_ids),
            Decimal("0.00"),
        )
        # one shop: plus / minus the markup on stock moved between the shops
        profit += transfer_margin(store, month_start, period_end, category_ids=selected_category_ids,
                                  channel=channel)

    return {
        "sales_amount": sales_amount,
        "sales_qty": sales_qty,
        "order_count": order_count,
        "avg_ticket": avg_ticket,
        "profit": profit,
    }


def _pct_delta(current, previous):
    """Signed percent change of ``current`` vs ``previous``; None if no baseline."""
    previous = Decimal(previous or 0)
    if previous == 0:
        return None
    return float((Decimal(current or 0) - previous) / previous * Decimal("100"))


def build_period_comparison(month_context, current_headline, selected_category_ids=None, show_profit=False, store=None,
                            channel=""):
    """Compare the current period against the same-length window of the prior month."""
    month_start = month_context["month_start"]
    period_end = month_context["period_end"]
    days_elapsed = (period_end - month_start).days + 1

    prev_month_last_day = month_start - timedelta(days=1)
    prev_month_start = _month_start(prev_month_last_day)
    prev_period_end = min(prev_month_start + timedelta(days=days_elapsed - 1), prev_month_last_day)

    prior = compute_period_headline(prev_month_start, prev_period_end, selected_category_ids, show_profit, store,
                                    channel)

    return {
        "prev_month_label": prev_month_start.strftime("%B %Y"),
        "window_days": days_elapsed,
        "prev_sales_amount": prior["sales_amount"],
        "prev_profit": prior["profit"],
        "prev_order_count": prior["order_count"],
        "prev_avg_ticket": prior["avg_ticket"],
        "sales_amount_delta_pct": _pct_delta(current_headline["sales_amount"], prior["sales_amount"]),
        "profit_delta_pct": _pct_delta(current_headline["profit"], prior["profit"]) if show_profit else None,
        "order_count_delta_pct": _pct_delta(current_headline["order_count"], prior["order_count"]),
        "avg_ticket_delta_pct": _pct_delta(current_headline["avg_ticket"], prior["avg_ticket"]),
    }


def build_target_progress(month_context, current_sales_amount, selected_category_ids=None, store=None):
    """Monthly revenue-target progress + run-rate projection for the current month.

    Sums the :class:`SalesTarget` rows matching the dashboard's category filter
    (all defined targets when no filter is active) - the picked shop's, or every
    shop's when ``store`` is None. Returns ``None`` when no positive target applies.
    """
    targets = SalesTarget.objects.all()
    if store is not None:
        targets = targets.filter(store=store)
    if selected_category_ids:
        targets = targets.filter(category_id__in=selected_category_ids)
    target_amount = targets.aggregate(total=Sum("monthly_amount"))["total"] or Decimal("0.00")
    if target_amount <= 0:
        return None

    current_sales_amount = current_sales_amount or Decimal("0.00")
    month_start = month_context["month_start"]
    period_end = month_context["period_end"]
    days_in_month = (_next_month(month_start) - month_start).days
    days_elapsed = (period_end - month_start).days + 1
    is_current_month = month_context.get("is_current_month", False)

    progress_pct = float(current_sales_amount / target_amount * Decimal("100"))
    projected_amount = None
    projected_pct = None
    if is_current_month and days_elapsed > 0:
        projected_amount = current_sales_amount / Decimal(days_elapsed) * Decimal(days_in_month)
        projected_pct = float(projected_amount / target_amount * Decimal("100"))

    return {
        "target_amount": target_amount,
        "current_amount": current_sales_amount,
        "progress_pct": progress_pct,
        "projected_amount": projected_amount,
        "projected_pct": projected_pct,
        "is_current_month": is_current_month,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
    }


def resolve_year(year_value, today):
    """Clamp a requested year to [first sale year .. current year]."""
    current_year = today.year
    try:
        year = int(year_value)
    except (TypeError, ValueError):
        year = current_year
    if year > current_year:
        year = current_year
    return year


def build_yearly_sales_overview(year, today, selected_category_ids=None, show_profit=False, store=None):
    """Full-year sales overview: 12-month chart + per-month breakdown + payment mix.

    Returns monthly rows (sales / qty / orders / profit), year totals, a payment
    breakdown, and chart series for the 12 calendar months. Profit requires a
    single FIFO replay over the year's sales and is only computed when
    ``show_profit`` is set.
    """
    selected_category_ids = selected_category_ids or []
    payment_labels = dict(Sale.PAYMENT_METHOD_CHOICES)

    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)
    period_end = min(year_end, today) if year >= today.year else year_end

    sales = list(
        _apply_store(
            Sale.objects
            .annotate(business_at=Coalesce("order__created_at", "date"))
            .filter(**on_days('business_at', year_start, period_end)),
            store,
        )
        .filter(**({"product__category_id__in": selected_category_ids} if selected_category_ids else {}))
        .values("id", "unit_price", "quantity", "payment_method", "order_id", "business_at")
    )

    sale_ids = [row["id"] for row in sales]
    profit_map = sale_profit_map_for_sale_ids(sale_ids) if show_profit and sale_ids else {}

    months = {
        m: {"amount": Decimal("0.00"), "qty": 0, "profit": Decimal("0.00"), "order_keys": set()}
        for m in range(1, 13)
    }
    payment_totals = defaultdict(Decimal)
    year_amount = Decimal("0.00")
    year_qty = 0
    year_profit = Decimal("0.00")
    year_order_keys = set()

    for row in sales:
        month = timezone.localtime(row["business_at"]).month
        line_total = (row["unit_price"] or Decimal("0.00")) * row["quantity"]
        line_profit = profit_map.get(row["id"], {}).get("profit", Decimal("0.00"))
        order_key = f"order-{row['order_id']}" if row["order_id"] else f"sale-{row['id']}"

        bucket = months[month]
        bucket["amount"] += line_total
        bucket["qty"] += row["quantity"]
        bucket["profit"] += line_profit
        if row["quantity"] > 0:             # a return is not an order
            bucket["order_keys"].add(order_key)
            year_order_keys.add(order_key)

        payment_totals[row["payment_method"] or "other"] += line_total
        year_amount += line_total
        year_qty += row["quantity"]
        year_profit += line_profit

    if show_profit and store is not None:
        for store_id, day, markup in transfer_margins(year_start, period_end,
                                                      category_ids=selected_category_ids):
            if store_id == store.pk:
                months[day.month]["profit"] += markup
                year_profit += markup

    peak = max((b["amount"] for b in months.values()), default=Decimal("0.00"))
    monthly_rows = []
    for m in range(1, 13):
        bucket = months[m]
        order_count = len(bucket["order_keys"])
        monthly_rows.append({
            "month": m,
            "label": month_abbr[m],
            "amount": bucket["amount"],
            "qty": bucket["qty"],
            "profit": bucket["profit"],
            "order_count": order_count,
            "avg_ticket": (bucket["amount"] / order_count) if order_count else Decimal("0.00"),
            "height_pct": float((bucket["amount"] / peak * Decimal("100")) if peak else 0),
        })

    payment_breakdown = []
    for code, amount in sorted(payment_totals.items(), key=lambda kv: (-kv[1], kv[0] or "")):
        payment_breakdown.append({
            "code": code,
            "label": payment_labels.get(code, (code or "other").title()),
            "amount": amount,
            "share_pct": (amount / year_amount * Decimal("100")) if year_amount else Decimal("0.00"),
        })

    year_order_count = len(year_order_keys)
    return {
        "year": year,
        "is_current_year": year == today.year,
        "prev_year": year - 1,
        "next_year": (year + 1) if year < today.year else None,
        "monthly_rows": monthly_rows,
        "payment_breakdown": payment_breakdown,
        "year_sales_amount": year_amount,
        "year_sales_qty": year_qty,
        "year_sales_profit": year_profit,
        "year_order_count": year_order_count,
        "year_avg_ticket": (year_amount / year_order_count) if year_order_count else Decimal("0.00"),
        "best_month": max(monthly_rows, key=lambda r: r["amount"]) if year_amount else None,
    }


def build_monthly_dashboard_snapshot(month_start, period_end, selected_category_ids=None, show_profit=False, store=None,
                                     channel=""):
    """The month on the dashboard. With ``channel`` set, every sales and IOU
    figure is that channel's alone; stock, purchases and sell-through are shared
    by both channels and stay whole. ``channel_split`` always shows both."""
    selected_category_ids = selected_category_ids or []
    channel = normalise_channel(channel)
    payment_labels = dict(Sale.PAYMENT_METHOD_CHOICES)

    sales_qs = (
        Sale.objects
        .annotate(business_at=Coalesce("order__created_at", "date"))
        .filter(**on_days('business_at', month_start, period_end))
        .select_related("order__customer", "customer", "product", "store")
        .prefetch_related("product__images")
        .order_by("business_at", "id")
    )
    sales_qs = _apply_store(sales_qs, store)
    if selected_category_ids:
        sales_qs = sales_qs.filter(product__category_id__in=selected_category_ids)

    sales = list(sales_qs)
    sale_ids = [sale.id for sale in sales]
    sale_profit_map = sale_profit_map_for_sale_ids(sale_ids) if show_profit and sale_ids else {}

    total_sales_amount = Decimal("0.00")
    total_sales_qty = 0
    total_sales_profit = Decimal("0.00")
    payment_totals = defaultdict(Decimal)
    daily_totals = defaultdict(Decimal)
    daily_qty_totals = defaultdict(int)
    order_keys = set()
    customer_buckets = {}
    product_buckets = {}
    walk_in_amount = Decimal("0.00")
    walk_in_qty = 0
    walk_in_order_keys = set()
    store_buckets = {}
    # Retail vs Revenda, by the customer's type; a sale with no customer
    # (walk-in) is retail. Counted before the channel filter, so the split
    # always shows both and adds up to the unfiltered month.
    channel_buckets = {
        kind: {"kind": kind, "amount": Decimal("0.00"), "qty": 0,
               "profit": Decimal("0.00"), "order_keys": set(), "customer_ids": set()}
        for kind in ("retail", "revenda")
    }

    for sale in sales:
        line_total = (sale.unit_price or Decimal("0.00")) * sale.quantity
        line_profit = sale_profit_map.get(sale.id, {}).get("profit", Decimal("0.00"))
        order = sale.order
        order_key = f"order-{order.id}" if order else f"sale-{sale.id}"
        counted = {order_key} if sale.quantity > 0 else set()      # a return is not an order
        customer = order.customer if order and order.customer_id else sale.customer
        product = sale.product
        kind = "revenda" if (customer and customer.kind == "revenda") else "retail"

        channel_bucket = channel_buckets[kind]
        channel_bucket["amount"] += line_total
        channel_bucket["qty"] += sale.quantity
        channel_bucket["profit"] += line_profit
        channel_bucket["order_keys"].update(counted)
        if customer:
            channel_bucket["customer_ids"].add(customer.id)
        if channel and kind != channel:
            continue

        total_sales_amount += line_total
        total_sales_qty += sale.quantity
        total_sales_profit += line_profit
        payment_totals[sale.payment_method or "other"] += line_total
        business_at = sale.business_at or sale.date
        business_day = timezone.localtime(business_at).date()
        daily_totals[business_day] += line_total
        daily_qty_totals[business_day] += sale.quantity
        order_keys.update(counted)

        store_obj = sale.store
        store_bucket = store_buckets.setdefault(
            sale.store_id or 0,
            {
                "store_id": sale.store_id,
                "name": store_obj.name if store_obj else "Unassigned",
                "amount": Decimal("0.00"),
                "qty": 0,
                "profit": Decimal("0.00"),
                "order_keys": set(),
            },
        )
        store_bucket["amount"] += line_total
        store_bucket["qty"] += sale.quantity
        store_bucket["profit"] += line_profit
        store_bucket["order_keys"].update(counted)

        if customer:
            customer_bucket = customer_buckets.setdefault(
                customer.id,
                {
                    "customer_id": customer.id,
                    "name": customer.name,
                    "amount": Decimal("0.00"),
                    "qty": 0,
                    "profit": Decimal("0.00"),
                    "order_keys": set(),
                },
            )
            customer_bucket["amount"] += line_total
            customer_bucket["qty"] += sale.quantity
            customer_bucket["profit"] += line_profit
            customer_bucket["order_keys"].update(counted)
        else:
            walk_in_amount += line_total
            walk_in_qty += sale.quantity
            walk_in_order_keys.update(counted)

        product_bucket = product_buckets.setdefault(
            product.id,
            {
                "product_id": product.id,
                "display_name": _build_product_label(product),
                "image_url": _get_product_image_url(product),
                "amount": Decimal("0.00"),
                "qty": 0,
                "profit": Decimal("0.00"),
                "order_keys": set(),
                "sale_days": set(),
                "first_sold_at": business_at,
                "last_sold_at": business_at,
            },
        )
        product_bucket["amount"] += line_total
        product_bucket["qty"] += sale.quantity
        product_bucket["profit"] += line_profit
        product_bucket["order_keys"].update(counted)
        if sale.quantity < 0:
            continue                        # neither a day it sold nor its last sale
        product_bucket["sale_days"].add(business_day)
        if business_at < product_bucket["first_sold_at"]:
            product_bucket["first_sold_at"] = business_at
        if business_at > product_bucket["last_sold_at"]:
            product_bucket["last_sold_at"] = business_at

    # Each shop's profit counts the markup on stock moved between the shops:
    # plus for the shop that let it go, minus for the one that took it. All
    # shops together it cancels out.
    month_transfer_margin = Decimal("0.00")
    if show_profit:
        def margins_by_store(rows):
            out = defaultdict(Decimal)
            for store_id, _day, markup in rows:
                out[store_id] += markup
            return out

        picked = margins_by_store(transfer_margins(month_start, period_end, category_ids=selected_category_ids,
                                                   channel=channel))
        for store_id, bucket in store_buckets.items():
            bucket["profit"] += picked.get(store_id, Decimal("0.00"))
        if store is not None:
            month_transfer_margin = picked.get(store.pk, Decimal("0.00"))
            total_sales_profit += month_transfer_margin
            for kind, bucket in channel_buckets.items():
                bucket["profit"] += margins_by_store(transfer_margins(
                    month_start, period_end, category_ids=selected_category_ids, channel=kind,
                )).get(store.pk, Decimal("0.00"))

    total_order_count = len(order_keys)
    avg_ticket = (total_sales_amount / total_order_count) if total_order_count else Decimal("0.00")
    active_customer_count = len(customer_buckets)
    sold_product_count = len(product_buckets)
    gross_margin_pct = (
        (total_sales_profit / total_sales_amount) * Decimal("100.00")
        if total_sales_amount else Decimal("0.00")
    )

    payment_breakdown = []
    for code, amount in sorted(payment_totals.items(), key=lambda item: (-item[1], item[0] or "")):
        payment_breakdown.append({
            "code": code,
            "label": payment_labels.get(code, (code or "other").title()),
            "amount": amount,
            "share_pct": (amount / total_sales_amount * Decimal("100.00")) if total_sales_amount else Decimal("0.00"),
        })

    top_customers = []
    for bucket in customer_buckets.values():
        order_count = len(bucket.pop("order_keys"))
        bucket["order_count"] = order_count
        bucket["share_pct"] = (
            (bucket["amount"] / total_sales_amount) * Decimal("100.00")
            if total_sales_amount else Decimal("0.00")
        )
        top_customers.append(bucket)
    top_customers.sort(key=lambda item: (-item["amount"], -item["order_count"], item["name"].lower()))
    top_customers = top_customers[:6]

    top_products = []
    fast_movers = []
    for bucket in product_buckets.values():
        order_count = len(bucket["order_keys"])
        sale_day_count = len(bucket["sale_days"])
        share_pct = (
            (bucket["amount"] / total_sales_amount) * Decimal("100.00")
            if total_sales_amount else Decimal("0.00")
        )
        avg_qty_per_day = (
            Decimal(bucket["qty"]) / Decimal(sale_day_count)
            if sale_day_count else Decimal("0.00")
        )
        top_products.append({
            "product_id": bucket["product_id"],
            "display_name": bucket["display_name"],
            "image_url": bucket["image_url"],
            "amount": bucket["amount"],
            "qty": bucket["qty"],
            "profit": bucket["profit"],
            "order_count": order_count,
            "share_pct": share_pct,
        })
        fast_movers.append({
            "product_id": bucket["product_id"],
            "display_name": bucket["display_name"],
            "image_url": bucket["image_url"],
            "amount": bucket["amount"],
            "qty": bucket["qty"],
            "profit": bucket["profit"],
            "order_count": order_count,
            "sale_day_count": sale_day_count,
            "avg_qty_per_day": avg_qty_per_day,
            "first_sold_at": bucket["first_sold_at"],
            "last_sold_at": bucket["last_sold_at"],
        })
    top_products.sort(key=lambda item: (-item["amount"], -item["qty"], item["display_name"].lower()))
    top_products = top_products[:6]
    fast_movers.sort(
        key=lambda item: (
            -item["qty"],
            item["sale_day_count"] or 9999,
            -item["avg_qty_per_day"],
            item["display_name"].lower(),
        )
    )
    fast_movers = fast_movers[:6]

    store_peak = max((bucket["amount"] for bucket in store_buckets.values()), default=Decimal("0.00"))
    store_breakdown = []
    for bucket in store_buckets.values():
        order_count = len(bucket["order_keys"])
        store_breakdown.append({
            "store_id": bucket["store_id"],
            "name": bucket["name"],
            "amount": bucket["amount"],
            "qty": bucket["qty"],
            "profit": bucket["profit"],
            "order_count": order_count,
            "avg_ticket": (bucket["amount"] / order_count) if order_count else Decimal("0.00"),
            "share_pct": (bucket["amount"] / total_sales_amount * Decimal("100.00")) if total_sales_amount else Decimal("0.00"),
            "height_pct": float((bucket["amount"] / store_peak * Decimal("100.00")) if store_peak else 0),
        })
    store_breakdown.sort(key=lambda item: (-item["amount"], item["name"].lower()))

    walk_in_summary = None
    if walk_in_order_keys:
        walk_in_summary = {
            "amount": walk_in_amount,
            "qty": walk_in_qty,
            "order_count": len(walk_in_order_keys),
        }

    purchases_qs = (
        Purchase.objects
        .filter(**on_days('date', month_start, period_end))
        .select_related("supplier")
        .order_by("date", "id")
    )
    if selected_category_ids:
        purchases_qs = purchases_qs.filter(product__category_id__in=selected_category_ids)
    if store is not None:
        # A shop's spend is what was delivered to it. A transfer keeps the shop
        # and the day of delivery, so moving goods neither adds nor removes spend.
        purchases_qs = purchases_qs.filter(Q(received_store=store) | Q(received_store__isnull=True, store=store))

    purchases = list(purchases_qs)
    month_purchase_amount = Decimal("0.00")
    month_purchase_qty = 0
    purchase_group_keys = set()
    supplier_buckets = {}

    for purchase in purchases:
        line_total = (purchase.cost_price or Decimal("0.00")) * purchase.quantity
        supplier_name = purchase.supplier.name if purchase.supplier else "No supplier linked"
        supplier_key = purchase.supplier_id or "missing"

        month_purchase_amount += line_total
        month_purchase_qty += purchase.quantity
        purchase_group_keys.add(purchase.inbound_order_id or f"purchase-{purchase.id}")

        bucket = supplier_buckets.setdefault(
            supplier_key,
            {
                "supplier_id": purchase.supplier_id,
                "name": supplier_name,
                "amount": Decimal("0.00"),
                "qty": 0,
                "lines": 0,
            },
        )
        bucket["amount"] += line_total
        bucket["qty"] += purchase.quantity
        bucket["lines"] += 1

    top_suppliers = list(supplier_buckets.values())
    top_suppliers.sort(key=lambda item: (-item["amount"], item["name"].lower()))
    top_suppliers = top_suppliers[:5]

    invoices = _apply_customer_channel(_apply_store(ARInvoice.objects.all(), store), channel)
    payments = _apply_customer_channel(
        ARPayment.objects.filter(**on_days('created_at', month_start, period_end)),
        channel, field="invoice__customer")
    if store is not None:
        payments = payments.filter(invoice__store=store)
    month_receivables_added = (
        invoices.filter(date__gte=month_start, date__lte=period_end)
        .aggregate(total=Sum("total_amount"))["total"] or Decimal("0.00")
    )
    month_receipts_collected = payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

    open_agg = (
        invoices.filter(total_amount__gt=F("amount_paid"))
        .aggregate(
            balance=Sum(
                F("total_amount") - F("amount_paid"),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            count=Count("id"),
        )
    )
    open_receivable_balance = open_agg["balance"] or Decimal("0.00")
    open_invoice_count = open_agg["count"] or 0

    overdue_invoice_count = invoices.filter(
        due_date__lt=period_end,
        total_amount__gt=F("amount_paid"),
    ).count()
    receivable_collection_ratio_pct = (
        (month_receipts_collected / month_receivables_added) * Decimal("100.00")
        if month_receivables_added else Decimal("0.00")
    )

    inventory_qs = (
        Purchase.objects
        # Deleted (archived) products leave no trace but their sales - their
        # leftover batches were showing up as slow movers and stock value.
        .filter(remaining__gt=0, product__archived_at__isnull=True)
        .select_related("product__category")
        .prefetch_related("product__images")
    )
    if selected_category_ids:
        inventory_qs = inventory_qs.filter(product__category_id__in=selected_category_ids)
    if store is not None:
        inventory_qs = inventory_qs.filter(store=store)      # one shop picked: its own stock
    inventory_rows = list(inventory_qs)
    current_stock_units = sum((row.remaining or 0) for row in inventory_rows)
    current_stock_cost = sum(
        ((row.cost_price or Decimal("0.00")) * Decimal(row.remaining or 0))
        for row in inventory_rows
    )
    current_stock_sku_count = len({row.product_id for row in inventory_rows})

    inventory_product_buckets = {}
    for row in inventory_rows:
        bucket = inventory_product_buckets.setdefault(
            row.product_id,
            {
                "product_id": row.product_id,
                "display_name": _build_product_label(row.product),
                "image_url": _get_product_image_url(row.product),
                "stock_qty": 0,
                "stock_cost": Decimal("0.00"),
                "batch_count": 0,
                "in_stock_since": row.date,
            },
        )
        if row.date and (bucket["in_stock_since"] is None or row.date < bucket["in_stock_since"]):
            bucket["in_stock_since"] = row.date        # the oldest batch still on the shelf
        bucket["stock_qty"] += row.remaining or 0
        bucket["stock_cost"] += (row.cost_price or Decimal("0.00")) * Decimal(row.remaining or 0)
        bucket["batch_count"] += 1

    inventory_product_ids = list(inventory_product_buckets.keys())
    last_sale_dates = {}
    rolling_sales = {}
    period_qty_by_product = {product_id: bucket["qty"] for product_id, bucket in product_buckets.items()}
    if inventory_product_ids:
        # One shop picked: its own shelf, so its own last sale.
        last_sale_dates = {
            row["product_id"]: row["last_sold_at"]
            for row in (
                _apply_store(Sale.objects, store)
                .annotate(business_at=Coalesce("order__created_at", "date"))
                .filter(product_id__in=inventory_product_ids, quantity__gt=0)
                .values("product_id")
                .annotate(last_sold_at=Max("business_at"))
            )
        }

        rolling_window_start = period_end - timedelta(days=44)
        rolling_sales = {
            row["product_id"]: row["qty"]
            for row in (
                _apply_store(Sale.objects, store)
                .annotate(business_at=Coalesce("order__created_at", "date"))
                .filter(
                    product_id__in=inventory_product_ids,
                    **on_days('business_at', rolling_window_start, period_end),
                )
                .values("product_id")
                .annotate(qty=Sum("quantity"))
            )
        }

    capital_locked_products = []
    slow_movers = []
    for bucket in inventory_product_buckets.values():
        last_sold_at = last_sale_dates.get(bucket["product_id"])
        days_since_last_sale = (
            (period_end - timezone.localtime(last_sold_at).date()).days
            if last_sold_at else None
        )
        rolling_qty = int(rolling_sales.get(bucket["product_id"]) or 0)
        period_qty = int(period_qty_by_product.get(bucket["product_id"]) or 0)
        stock_share_pct = (
            (bucket["stock_cost"] / current_stock_cost) * Decimal("100.00")
            if current_stock_cost else Decimal("0.00")
        )

        # Idle: days since the later of the last sale and the arrival of the
        # oldest batch still on the shelf. Old stock that stopped selling
        # comes first; stock that only just arrived has not had its chance.
        since = bucket["in_stock_since"]
        since_date = timezone.localtime(since).date() if since else None
        sold_date = timezone.localtime(last_sold_at).date() if last_sold_at else None
        idle_from = max(d for d in (since_date, sold_date) if d) if (since_date or sold_date) else None
        idle_days = (period_end - idle_from).days if idle_from else None
        row = {
            **bucket,
            "period_sales_qty": period_qty,
            "rolling_45d_qty": rolling_qty,
            "last_sold_at": last_sold_at,
            "days_since_last_sale": days_since_last_sale,
            "stock_share_pct": stock_share_pct,
            "idle_days": idle_days,
            "in_stock_days": (period_end - since_date).days if since_date else None,
        }
        capital_locked_products.append(row)
        if since_date and (period_end - since_date).days >= SLOW_MOVER_GRACE_DAYS and idle_days is not None:
            slow_movers.append(row)

    capital_locked_products.sort(
        key=lambda item: (-item["stock_cost"], item["rolling_45d_qty"], item["display_name"].lower())
    )
    capital_locked_products = capital_locked_products[:6]

    slow_movers.sort(key=lambda item: (-item["idle_days"], -item["stock_cost"], item["display_name"].lower()))
    slow_movers = slow_movers[:8]

    perfume_inventory_rows = list(
        _apply_store(Purchase.objects
                     .filter(remaining__gt=0, product__category__name__iexact="Perfumes",
                             product__archived_at__isnull=True), store)
        .select_related("product")
    )
    perfume_stock_units = sum((row.remaining or 0) for row in perfume_inventory_rows)
    perfume_stock_cost = sum(
        ((row.cost_price or Decimal("0.00")) * Decimal(row.remaining or 0))
        for row in perfume_inventory_rows
    )
    perfume_stock_sku_count = len({row.product_id for row in perfume_inventory_rows})

    best_sales_day = None
    if daily_totals:
        best_day, best_day_amount = max(daily_totals.items(), key=lambda item: (item[1], daily_qty_totals[item[0]], item[0]))
        best_sales_day = {
            "date": best_day,
            "amount": best_day_amount,
            "qty": daily_qty_totals.get(best_day, 0),
        }

    purchase_to_sales_pct = (
        (month_purchase_amount / total_sales_amount) * Decimal("100.00")
        if total_sales_amount else Decimal("0.00")
    )

    chart_data = []
    chart_peak = max(daily_totals.values(), default=Decimal("0.00"))
    cursor = month_start
    while cursor <= period_end:
        amount = daily_totals.get(cursor, Decimal("0.00"))
        chart_data.append({
            "date": cursor,
            "sales": amount,
            "height_pct": float((amount / chart_peak * Decimal("100.00")) if chart_peak else 0),
        })
        cursor += timedelta(days=1)

    channel_split = []
    both_channels_amount = sum((b["amount"] for b in channel_buckets.values()), Decimal("0.00"))
    for label, kind in (("Retail", "retail"), ("Revenda", "revenda")):
        bucket = channel_buckets[kind]
        orders = len(bucket["order_keys"])
        channel_split.append({
            "kind": kind,
            "label": label,
            "amount": bucket["amount"],
            "qty": bucket["qty"],
            "profit": bucket["profit"],
            "orders": orders,
            "customers": len(bucket["customer_ids"]),
            "avg_ticket": (bucket["amount"] / orders) if orders else Decimal("0.00"),
            "margin_pct": ((bucket["profit"] / bucket["amount"]) * Decimal("100.00")
                           if bucket["amount"] else Decimal("0.00")),
            "share_pct": ((bucket["amount"] / both_channels_amount) * Decimal("100.00")
                          if both_channels_amount else Decimal("0.00")),
            "active": kind == channel,
        })

    return {
        "channel": channel,
        "channel_split": channel_split,
        "both_channels_amount": both_channels_amount,
        "month_sales_amount": total_sales_amount,
        "month_sales_qty": total_sales_qty,
        "month_sales_profit": total_sales_profit,
        "month_transfer_margin": month_transfer_margin,
        "month_sales_cost": total_sales_amount - total_sales_profit,
        "month_order_count": total_order_count,
        "month_avg_ticket": avg_ticket,
        "month_active_customer_count": active_customer_count,
        "month_sold_product_count": sold_product_count,
        "month_gross_margin_pct": gross_margin_pct,
        "month_payment_breakdown": payment_breakdown,
        "month_top_customers": top_customers,
        "month_top_products": top_products,
        "month_store_breakdown": store_breakdown,
        "month_walk_in_summary": walk_in_summary,
        "month_purchase_amount": month_purchase_amount,
        "month_purchase_qty": month_purchase_qty,
        "month_purchase_group_count": len(purchase_group_keys),
        "month_purchase_to_sales_pct": purchase_to_sales_pct,
        "month_top_suppliers": top_suppliers,
        "month_receivables_added": month_receivables_added,
        "month_receipts_collected": month_receipts_collected,
        "open_receivable_balance": open_receivable_balance,
        "open_invoice_count": open_invoice_count,
        "overdue_invoice_count": overdue_invoice_count,
        "receivable_collection_ratio_pct": receivable_collection_ratio_pct,
        "current_stock_units": current_stock_units,
        "current_stock_cost": current_stock_cost,
        "current_stock_sku_count": current_stock_sku_count,
        "perfume_stock_units": perfume_stock_units,
        "perfume_stock_cost": perfume_stock_cost,
        "perfume_stock_sku_count": perfume_stock_sku_count,
        "capital_locked_products": capital_locked_products,
        "slow_movers": slow_movers,
        "month_fast_movers": fast_movers,
        "sell_through": sell_through(period_end, selected_category_ids or (), store=store),
        "best_sales_day": best_sales_day,
        "chart_data": chart_data,
    }
