"""Stocktakes (2026-12-16): services/stocktake.py."""
import json
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from stock.models import Category, Product, Purchase, StockAdjustmentLog, StockCount, StoreProfile
from stock.services import stocktake
from stock.services.stock_ledger import build_stock_ledger
from stock.services.stock_ops import consume_stock_fifo
from stock.services.store_stock import store_units
from stock.test_inbound_paid_state import PaidStateMixin


class StocktakeTests(PaidStateMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.order(units=5, cost="20")                               # Khan's
        self.count = StockCount.objects.create(store=self.khan, created_by=self.admin)

    def line(self, **data):
        data = {"product": self.product.pk, **data}
        return self.client.post(reverse("stocktake_line", args=[self.count.pk]), json.dumps(data),
                                content_type="application/json")

    def review(self, **data):
        return self.client.post(reverse("stocktake_review", args=[self.count.pk]), data, follow=True)

    def held(self):
        return store_units(self.product, self.khan)

    def test_scans_add_up_and_a_typed_number_replaces_them(self):
        self.assertEqual(self.line(add=1).json()["counted"], 1)
        self.assertEqual(self.line(product=None, barcode=self.product.barcode, add=1).json()["counted"], 2)
        self.assertEqual(self.line(units="7").json()["counted"], 7)
        self.assertEqual(self.line(add=-9).json()["counted"], 0)
        self.assertIsNone(self.line(units="").json()["counted"])
        self.assertFalse(self.count.lines.exists())
        self.assertEqual(self.line(units="x").status_code, 400)
        self.assertEqual(self.line(product=None, barcode="nothing", add=1).status_code, 404)
        self.assertEqual(self.held(), 5)                              # counting changes nothing

    def test_missing_units_leave_the_shop_at_cost(self):
        self.line(units="3")
        page = self.client.get(reverse("stocktake_review", args=[self.count.pk]))
        self.assertEqual((page.context["missing_units"], page.context["missing_cost"]), (2, D("40.00")))
        self.review()
        self.count.refresh_from_db()
        log = StockAdjustmentLog.objects.get()
        self.assertEqual((self.held(), self.count.status, self.count.missing_units, self.count.missing_cost),
                         (3, "applied", 2, D("40.00")))
        self.assertEqual((log.reason, log.note, log.store, log.old_value, log.new_value, log.cost, log.user),
                         ("count", f"Stocktake #{self.count.pk}", self.khan, 5, 3, D("40.00"), self.admin))
        self.assertFalse(build_stock_ledger(self.product)["has_discrepancy"])
        self.assertContains(self.client.get(reverse("stocktakes")), "2 missing")

    def test_found_units_fill_their_batch_first_then_make_one(self):
        consume_stock_fifo(self.product, 2, self.khan)                # gone from the books: 3 left
        StockAdjustmentLog.objects.create(product=self.product, adjustment_type="purchase_remaining", old_value=5,
                                          new_value=3)
        self.line(units="6")
        self.review()
        self.count.refresh_from_db()
        self.assertEqual((self.held(), self.count.extra_units, self.count.extra_cost), (6, 3, D("60.00")))
        self.assertEqual(sorted(Purchase.objects.values_list("quantity", "remaining", "cost_price")),
                         [(1, 1, D("20.00")), (5, 5, D("20.00"))])
        self.assertFalse(build_stock_ledger(self.product)["has_discrepancy"])

    def test_a_sale_after_the_count_is_not_counted_twice(self):
        self.line(units="4")                                          # one missing of 5
        consume_stock_fifo(self.product, 2, self.khan)                # then two are sold
        self.review()
        self.assertEqual(self.held(), 2)

    def test_it_is_applied_once_and_then_closed(self):
        self.line(units="3")
        self.review()
        self.assertContains(self.review(), "closed already")
        self.assertEqual((self.held(), self.line(units="9").status_code), (3, 400))
        self.assertRedirects(self.client.get(reverse("stocktake", args=[self.count.pk])),
                             reverse("stocktake_review", args=[self.count.pk]))

    def test_what_nobody_counted_changes_only_when_asked(self):
        other = Product.objects.create(name="Other", brand="Zara", barcode="5600000000017")
        Purchase.objects.create(product=other, quantity=4, remaining=4, cost_price=D("5"), store=self.khan)
        self.line(units="5")
        page = self.client.get(reverse("stocktake_review", args=[self.count.pk]))
        self.assertContains(page, "Set the 1 not counted to 0")
        self.review()
        self.assertEqual(store_units(other, self.khan), 4)
        self.count = StockCount.objects.create(store=self.khan)
        self.line(units="5")
        self.review(zero="1")
        self.assertEqual((store_units(other, self.khan), self.held()), (0, 5))

    def test_the_scope_is_a_category_and_a_brand_of_one_shop(self):
        bags = Category.objects.create(name="Bags")
        bag = Product.objects.create(name="Bag", brand="Zara", category=bags, barcode="5600000000024")
        Purchase.objects.create(product=bag, quantity=1, remaining=1, cost_price=D("5"), store=self.scentory)
        self.client.post(reverse("stocktakes"), {"store": self.scentory.pk, "category": bags.pk, "brand": "Zara"})
        self.count = StockCount.objects.latest("pk")
        self.assertEqual((self.count.store, self.count.scope), (self.scentory, "Bags, Zara"))
        self.assertEqual([row["product"] for row in stocktake.rows(self.count)], [bag])
        self.assertEqual(self.line(add=1).status_code, 404)           # not a Zara bag

    def test_cancelling_changes_nothing(self):
        self.line(units="1")
        self.review(cancel="1")
        self.count.refresh_from_db()
        self.assertEqual((self.count.status, self.held()), ("cancelled", 5))

    def test_staff_count_their_shop_and_never_see_what_is_expected(self):
        staff = User.objects.create_user("till", password="x")
        StoreProfile.objects.update_or_create(user=staff, defaults={"store": self.khan})
        self.client.force_login(staff)
        page = self.client.get(reverse("stocktake", args=[self.count.pk]))
        self.assertNotContains(page, "Review</a>")
        self.assertNotContains(page, 'value="5"')
        self.assertEqual(self.line(add=1).status_code, 200)
        self.assertEqual(self.client.get(reverse("stocktake_review", args=[self.count.pk])).status_code, 302)
        self.client.post(reverse("stocktakes"), {"store": self.khan.pk})
        self.assertEqual(StockCount.objects.count(), 1)
        StoreProfile.objects.filter(user=staff).update(store=self.scentory)
        self.assertEqual(self.client.get(reverse("stocktake", args=[self.count.pk])).status_code, 404)
