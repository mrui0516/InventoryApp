"""Returns and exchanges (2026-12-16): services/returns.py."""
import json

from decimal import Decimal as D

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from stock.models import (Customer, DailySalesSummary, Purchase, Sale, SaleOrder, SaleOrderChangeLog,
                          StockAdjustmentLog, StoreProfile)
from stock.services import finance, returns
from stock.services.dashboard import build_monthly_dashboard_snapshot, compute_period_headline
from stock.services.order_charges import last_prices
from stock.services.order_corrections import delete_sale_order_correction, save_sale_order_correction
from stock.services.profit import sale_profit_map_for_sale_ids
from stock.services.stock_ledger import build_stock_ledger
from stock.services.summaries import recalc_summary_for_date
from stock.test_inbound_paid_state import PaidStateMixin, choose


class ReturnsMixin(PaidStateMixin):
    def setUp(self):
        super().setUp()
        self.order(units=5, cost="20")                      # Khan's shelf: 5 at 20
        self.buyer = Customer.objects.create(name="Ana Costa", phone="911222333")
        choose(self.client, self.khan)
        self.sale = self.sell(qty=2, price="50")

    def sell(self, qty=1, price="50", method="cash", **extra):
        before = set(SaleOrder.objects.values_list("pk", flat=True))
        self.client.post(reverse("outbound"), {
            "items_json": json.dumps([{"barcode": self.product.barcode, "qty": qty, "price": price, "payment": method}]),
            "payments_json": json.dumps([{"method": method, "amount": str(D(price) * qty)}]),
            "customer_id": self.buyer.pk, **extra})
        return SaleOrder.objects.exclude(pk__in=before).get()

    def bring_back(self, qty=1, follow=False, sale=None, **extra):
        line = (sale or self.sale).items.get()
        return self.client.post(reverse("sale_order_return", args=[(sale or self.sale).pk]), {
            f"qty-{line.pk}": str(qty), f"price-{line.pk}": "50.00", "reason": "Faulty", "method": "cash", **extra},
            follow=follow)

    def back(self):
        return SaleOrder.objects.filter(is_return=True).latest("pk")

    def shelf(self):
        return sum(Purchase.objects.filter(product=self.product, store=self.khan).values_list("remaining", flat=True))


class ReturnTests(ReturnsMixin, TestCase):
    def test_the_goods_and_the_money_come_back(self):
        self.assertEqual(self.shelf(), 3)
        page = self.bring_back(note="cap broken", follow=True)
        back = self.back()
        line = back.items.get()
        self.assertContains(page, f"Return #{back.pk} recorded. Give back €50.00.")
        self.assertEqual((back.return_of, back.customer, back.store, back.created_by, back.note),
                         (self.sale, self.buyer, self.khan, self.admin, "Faulty: cap broken"))
        self.assertEqual((line.quantity, line.unit_price, line.cost_basis), (-1, D("50.00"), D("-20.00")))
        self.assertEqual(back.payments.get().amount, D("-50.00"))
        self.assertEqual(self.shelf(), 4)
        self.assertEqual(SaleOrderChangeLog.objects.get(order=back).reason, f"Return of order #{self.sale.pk}")

    def test_every_figure_nets_and_counts_one_order(self):
        self.bring_back()
        today = timezone.localdate()
        head = compute_period_headline(today, today, show_profit=True)
        self.assertEqual((head["sales_amount"], head["sales_qty"], head["order_count"], head["avg_ticket"], head["profit"]),
                         (D("50.00"), 1, 1, D("50.00"), D("30.00")))
        month = build_monthly_dashboard_snapshot(today.replace(day=1), today, show_profit=True)
        self.assertEqual((month["month_order_count"], month["month_top_customers"][0]["order_count"]), (1, 1))
        flow = {row["label"]: row["cash"] for row in finance.month_cash(today, today)["lines"]}
        self.assertEqual((flow["Sales"], flow["Refunds"]), (D("100.00"), D("-50.00")))
        summary = recalc_summary_for_date(today)
        self.assertEqual((summary.total_sales, summary.total_profit, summary.total_items_sold), (D("50.00"), D("30.00"), 1))
        day = self.client.get(reverse("daily_summary"))
        self.assertEqual((day.context["order_count"], day.context["total_amount"], day.context["total_profit"]),
                         (1, D("50.00"), D("30.00")))
        self.assertContains(self.client.get(reverse("sales_records")), "ch-tag ret")
        self.assertContains(self.client.get(reverse("customer_detail", args=[self.buyer.pk])), "50.00")

    def test_a_day_that_nets_to_nothing_keeps_its_summary(self):
        self.bring_back(qty=2)
        recalc_summary_for_date(timezone.localdate())
        self.assertEqual(DailySalesSummary.objects.get().total_sales, D("0.00"))

    def test_a_damaged_unit_is_a_loss_and_not_stock(self):
        line = self.sale.items.get()
        self.bring_back(**{f"damaged-{line.pk}": "1"})
        back = self.back().items.get()
        self.assertEqual((self.shelf(), back.cost_basis, back.damaged), (3, D("0.00"), True))
        self.assertEqual(sale_profit_map_for_sale_ids([back.pk])[back.pk]["profit"], D("-50.00"))
        log = StockAdjustmentLog.objects.get()
        self.assertEqual((log.reason, log.cost, log.store), ("damaged", D("20.00"), self.khan))
        self.assertFalse(build_stock_ledger(self.product)["has_discrepancy"])

    def test_the_stock_ledger_still_adds_up(self):
        self.bring_back()
        ledger = build_stock_ledger(self.product)
        self.assertFalse(ledger["has_discrepancy"])
        self.assertEqual((ledger["events"][0]["label"], ledger["events"][0]["in_qty"]), (f"Return #{self.back().pk}", 1))

    def test_no_more_than_was_sold_or_paid(self):
        self.bring_back()
        self.assertContains(self.bring_back(qty=2), "only 1 can still be returned")
        line = self.sale.items.get()
        self.assertContains(self.bring_back(**{f"price-{line.pk}": "51"}), "give back between €0 and €50.00")
        self.assertContains(self.bring_back(reason=""), "Choose why it comes back.")
        self.assertContains(self.bring_back(qty=0), "Choose at least one product")
        self.assertEqual(SaleOrder.objects.filter(is_return=True).count(), 1)
        with self.assertRaises(ValidationError):
            returns.record(self.back(), [], method="cash", store=self.khan, user=self.admin)

    def test_the_same_form_twice_is_one_return(self):
        for _ in range(2):
            self.bring_back(submit_token="a" * 32)
        self.assertEqual(SaleOrder.objects.filter(is_return=True).count(), 1)

    def test_old_sales_without_a_recorded_cost_take_the_fifo_cost_back(self):
        Sale.objects.update(cost_basis=None)
        self.bring_back()
        self.assertEqual(self.back().items.get().cost_basis, D("-20.00"))

    def test_the_last_price_paid_ignores_the_return(self):
        line = self.sale.items.get()
        self.bring_back(**{f"price-{line.pk}": "40"})
        self.assertEqual(last_prices(self.buyer.pk)[self.product.pk]["price"], D("50.00"))

    def test_an_order_with_a_return_is_locked_and_a_deleted_return_undoes_itself(self):
        line = self.sale.items.get()
        for extra in ({}, {f"damaged-{line.pk}": "1"}):
            self.bring_back(**extra)
            back = self.back()
            for call in (lambda: delete_sale_order_correction(order=self.sale, changed_by=self.admin, reason="x"),
                         lambda: save_sale_order_correction(
                             order=back, customer=None, note="", order_datetime=timezone.now(), changed_by=self.admin,
                             line_items=[{"product": self.product, "quantity": 1, "unit_price": D("1"),
                                          "payment_method": "cash"}], payment_totals={}, reason="x")):
                with self.assertRaises(ValidationError):
                    call()
            delete_sale_order_correction(order=back, changed_by=self.admin, reason="mistake")
            self.assertEqual(self.shelf(), 3)
            self.assertFalse(build_stock_ledger(self.product)["has_discrepancy"])
        delete_sale_order_correction(order=self.sale, changed_by=self.admin, reason="x")
        self.assertEqual(self.shelf(), 5)

    def test_staff_take_back_their_shops_orders_only(self):
        staff = User.objects.create_user("till", password="x")
        StoreProfile.objects.update_or_create(user=staff, defaults={"store": self.scentory})
        self.client.force_login(staff)
        url = reverse("sale_order_return", args=[self.sale.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        StoreProfile.objects.filter(user=staff).update(store=self.khan)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.bring_back().status_code, 302)
        self.assertEqual(self.back().created_by, staff)

    def test_the_papers_say_devolucao(self):
        self.bring_back()
        for name in ("sale_order_detail", "sale_order_receipt_pdf"):
            self.assertEqual(self.client.get(reverse(name, args=[self.back().pk])).status_code, 200)
        self.assertContains(self.client.get(reverse("sale_order_detail", args=[self.back().pk]) + "?print=1&layout=pos"),
                            "Devolução da venda")
        self.assertContains(self.client.get(reverse("sale_order_detail", args=[self.sale.pk])), f"return #{self.back().pk}")


class ExchangeTests(ReturnsMixin, TestCase):
    def exchange(self, price, method):
        response = self.bring_back(exchange="1")
        back = self.back()
        self.assertRedirects(response, reverse("outbound") + f"?exchange={back.pk}")
        self.assertContains(self.client.get(response.url), f"Exchange for return #{back.pk}")
        return back, self.sell(price=price, method=method, exchange_id=back.pk)

    def money(self):
        totals = {}
        for order in SaleOrder.objects.exclude(pk=self.sale.pk):
            for row in order.payments.all():
                totals[row.method] = totals.get(row.method, 0) + row.amount
        return totals

    def test_dearer_goods_the_customer_pays_the_rest_by_card(self):
        self.khan.card_fee_pct = D("1")
        self.khan.save()
        back, sale = self.exchange("60", "card")
        self.assertEqual(self.money(), {"card": D("10.00")})
        sale.refresh_from_db()
        self.assertEqual((sale.exchange_return, sale.card_fee), (back, D("0.10")))

    def test_cheaper_goods_the_rest_goes_back_in_cash(self):
        self.exchange("30", "card")
        self.assertEqual(self.money(), {"card": D("0.00"), "cash": D("-20.00")})

    def test_a_refund_is_used_once(self):
        back, _sale = self.exchange("60", "card")
        before = SaleOrder.objects.count()
        page = self.client.post(reverse("outbound"), {
            "items_json": json.dumps([{"barcode": self.product.barcode, "qty": 1, "price": "60", "payment": "card"}]),
            "payments_json": json.dumps([{"method": "card", "amount": "60"}]), "exchange_id": back.pk})
        self.assertContains(page, "already exchanged")
        self.assertEqual(SaleOrder.objects.count(), before)
        self.assertNotContains(self.client.get(reverse("outbound") + f"?exchange={back.pk}"), "Exchange for return")
