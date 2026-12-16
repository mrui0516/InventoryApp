"""Who did it and why (2026-12-16): the seller on a sale, the person on every
inbound step, and the reason and cost of a stock change made by hand."""
import json
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from stock.models import InboundLog, InboundOrder, Purchase, SaleOrder, StockAdjustmentLog
from stock.services import store_stock
from stock.test_inbound_paid_state import PaidStateMixin, choose


class WhoAndWhyTests(PaidStateMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.batch = self.order(units=5, cost="20").items.get()         # Khan's

    def adjust(self, name="api_adjust_batch_group", **data):
        return self.client.post(reverse(name), json.dumps(data), content_type="application/json").json()

    def pending(self, **split):
        order = InboundOrder.objects.create(supplier=self.supplier, status="pending_receipt")
        self.line = order.pending_items.create(product=self.product, quantity=3, cost_price=D("10"))
        return order

    def actions(self, order_id):
        return list(InboundLog.objects.filter(order_ref=order_id).order_by("id").values_list("action", "user__username"))

    def test_a_sale_keeps_who_rang_it_up(self):
        choose(self.client, self.khan)
        self.client.post(reverse("outbound"), {
            "items_json": json.dumps([{"barcode": self.product.barcode, "qty": 1, "price": "50", "payment": "cash"}]),
            "payments_json": json.dumps([{"method": "cash", "amount": "50"}])})
        order = SaleOrder.objects.get()
        self.assertEqual(order.created_by, self.admin)
        self.assertContains(self.client.get(reverse("sale_order_detail", args=[order.pk])), "Sold by <b>fin_admin</b>")
        self.assertContains(self.client.get(reverse("sales_records")), "Sold by fin_admin")

    def test_a_change_by_hand_needs_a_reason_and_keeps_its_cost(self):
        data = {"purchase_ids": [self.batch.pk], "new_remaining": 3}
        self.assertEqual(self.adjust(**data)["error"], "Choose why the stock changes.")
        self.assertEqual(Purchase.objects.get(pk=self.batch.pk).remaining, 5)
        self.assertTrue(self.adjust(**data, reason="damaged", note="Box fell")["success"])
        log = StockAdjustmentLog.objects.get()
        self.assertEqual((log.reason, log.note, log.store, log.cost), ("damaged", "Box fell", self.khan, D("40.00")))
        page = self.client.get(reverse("audit_stock"))
        self.assertEqual(page.context["totals"], [{"label": "Damaged", "units": -2, "cost": D("-40.00")}])
        self.assertContains(page, "Box fell")

    def test_units_found_are_not_free(self):
        self.assertTrue(self.adjust("api_adjust_total_stock", product_id=self.product.pk, store_id=self.khan.pk,
                                    new_total_stock=7, reason="count")["success"])
        self.assertEqual(Purchase.objects.latest("id").cost_price, D("20.00"))
        self.assertEqual(StockAdjustmentLog.objects.get().cost, D("40.00"))

    def test_every_step_of_an_order_has_its_author(self):
        order = self.pending()
        receive = reverse("inbound_receive", args=[order.pk])
        self.client.post(receive, {"action": "arrive", f"now-{self.line.pk}-{self.khan.pk}": "2"})
        self.client.post(receive, {"action": "close"})
        self.client.post(reverse("inbound_order_rollback", args=[order.pk]))
        self.assertEqual(self.actions(order.pk), [(a, "fin_admin") for a in ("received", "closed", "rolled_back")])

    def test_a_cancelled_order_still_leaves_a_trace(self):
        order = self.pending()
        self.client.post(reverse("inbound_receive", args=[order.pk]), {"action": "cancel"})
        self.assertFalse(InboundOrder.objects.filter(pk=order.pk).exists())
        self.assertEqual(self.actions(order.pk), [("cancelled", "fin_admin")])
        page = self.client.get(reverse("audit_inbound"), {"q": f"#{order.pk}"})
        self.assertContains(page, "Beauty Trend, 3 units")
