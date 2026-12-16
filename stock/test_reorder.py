"""Reorder (2026-12-16): services/reorder.py and what it hands to Transfers and Inbound."""
from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from stock.models import (BusinessSettings, InboundOrder, InboundPendingItem, Product, Purchase, Sale, SaleOrder,
                          StockTransfer)
from stock.models.core import forget_current
from stock.services import reorder
from stock.services.stock_ops import consume_stock_fifo
from stock.services.store_stock import store_units
from stock.test_inbound_paid_state import PaidStateMixin


class ReorderTests(PaidStateMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(forget_current)
        self.order(units=40, cost="20")                               # Khan's, on the shelf 60 days
        self.arrived(60)

    def arrived(self, days_ago):
        Purchase.objects.update(date=timezone.now() - timedelta(days=days_ago))

    def sell(self, units, store=None, days_ago=1, stock=True, **fields):
        store = store or self.khan
        if stock:
            consume_stock_fifo(self.product, units, self.khan)
        order = SaleOrder.objects.create(store=store)
        Sale.objects.create(order=order, product=self.product, store=store, quantity=units, unit_price=D("30"),
                            payment_method="cash", **fields)
        SaleOrder.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return order

    def buy(self):
        groups = reorder.suggestions()["buys"]
        return groups[0]["lines"][0] if groups else None

    def moves(self):
        return [(m["from"], m["to"], line["quantity"]) for m in reorder.suggestions()["moves"] for line in m["lines"]]

    def test_what_runs_out_before_a_delivery_is_topped_up(self):
        self.sell(30)                                                 # 10 left at 0.5 a day: 20 days
        self.assertIsNone(self.buy())
        self.sell(6)                                                  # 4 left at 0.6 a day: 6 days
        line = self.buy()
        # 7 days to deliver + 30 to sell = 23 units, 4 of them here
        self.assertEqual((line["available"], line["days_left"], line["quantity"], line["cost"]), (4, 6, 19, D("20.00")))
        BusinessSettings.objects.update_or_create(pk=BusinessSettings.get().pk, defaults={"reorder_cover_days": 60})
        forget_current()
        self.assertEqual(self.buy()["quantity"], 37)                  # ceil(0.6 x 67) - 4

    def test_units_on_the_way_count(self):
        self.sell(36)
        order = InboundOrder.objects.create(supplier=self.supplier, status="pending_receipt")
        item = InboundPendingItem.objects.create(inbound_order=order, product=self.product, quantity=3, cost_price=D("20"))
        self.assertEqual((self.buy()["coming"], self.buy()["quantity"]), (3, 16))
        item.quantity = 10
        item.save()
        self.assertIsNone(self.buy())

    def test_returns_samples_and_old_sales_are_not_demand(self):
        self.sell(30)
        self.sell(6, is_sample=True)
        self.sell(-10, stock=False)
        self.sell(200, days_ago=reorder.WINDOW + 5, stock=False)
        line = self.buy()                                             # 20 in 60 days: 13 for 37 days, 4 are here
        self.assertEqual((line["sold"], line["available"], line["quantity"]), (20, 4, 9))
        self.assertEqual(reorder.suggestions()["moves"], [])

    def test_an_empty_shelf_does_not_slow_the_pace(self):
        self.sell(40, days_ago=40)                                    # gone 20 days after it came in
        self.assertEqual(self.buy()["quantity"], 74)                  # 2 a day x 37, not 0.67 a day

    def test_the_bell_off_and_the_archive_stay_out(self):
        self.sell(40)
        for fields in ({"restock": False}, {"restock": True, "archived_at": timezone.now()}):
            Product.objects.filter(pk=self.product.pk).update(**fields)
            self.assertIsNone(self.buy())

    def test_a_measured_supplier_uses_its_own_days(self):
        InboundOrder.objects.update(placed_at=timezone.now() - timedelta(days=20), received_at=timezone.now())
        self.sell(30)                                                 # 20 days left, 20 to deliver
        group = reorder.suggestions()["buys"][0]
        self.assertEqual((group["lead"], group["measured"]), (20, True))
        # written down on arrival, or confirmed months late: no wait was measured
        for days in (0, 130):
            InboundOrder.objects.update(placed_at=timezone.now() - timedelta(days=days))
            self.assertIsNone(self.buy())

    def test_the_other_shop_gives_before_anything_is_bought(self):
        self.sell(6, store=self.scentory)                             # sold there, all the stock is Khan's
        self.assertEqual(self.moves(), [(self.khan, self.scentory, 4)])
        self.assertIsNone(self.buy())
        self.client.post(reverse("stock_transfers"), {
            "action": "move", "direction": f"{self.khan.pk}-{self.scentory.pk}", "next": reverse("reorder"),
            "product_id": self.product.pk, "quantity": 4})
        self.assertEqual(store_units(self.product, self.scentory), 4)
        self.assertEqual(StockTransfer.objects.count(), 1)

    def test_a_shop_keeps_what_it_needs_itself(self):
        self.sell(30)                                                 # Khan needs 19 of its 10
        self.sell(6, store=self.scentory, stock=False)
        self.assertEqual(self.moves(), [])

    def test_the_quantities_open_in_inbound_with_the_supplier(self):
        self.sell(36)
        page = self.client.get(reverse("reorder"))
        self.assertContains(page, "Open in Inbound")
        self.assertContains(page, "Delivery time not measured")
        sent = self.client.post(reverse("reorder"), {"supplier": self.supplier.pk, "product_id": self.product.pk,
                                                     "quantity": "12"}, follow=True)
        prefill = sent.context["prefill"]
        self.assertEqual((prefill["supplier"]["id"], prefill["lines"][0]["qty"], prefill["lines"][0]["product"]["lastNet"]),
                         (self.supplier.pk, 12, 20.0))
        self.assertContains(sent, 'id="reorderLines"')
        # its cost figures need the rate: without it no line could be confirmed (54abaaa)
        self.assertContains(sent, "const IVA = 23.00 / 100;")
        self.assertFalse(InboundOrder.objects.filter(status="pending_receipt").exists())
        self.assertIsNone(self.client.get(reverse("inbound")).context["prefill"])     # only when sent from Reorder
        none = self.client.post(reverse("reorder"), {"product_id": self.product.pk, "quantity": "0"}, follow=True)
        self.assertContains(none, "nothing to order")

    def test_managers_only_and_few_queries(self):
        self.sell(40)
        with self.assertNumQueries(len(self.queries(reverse("reorder")))):
            self.client.get(reverse("reorder"))
        self.client.force_login(User.objects.create_user("staff-reorder", password="x"))
        self.assertNotEqual(self.client.get(reverse("reorder")).status_code, 200)

    def queries(self, url):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection, ) as seen:
            self.client.get(url)
        self.assertLess(len(seen), 30)
        return seen
