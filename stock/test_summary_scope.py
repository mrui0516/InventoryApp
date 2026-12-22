"""The daily summary replays FIFO only for the products sold that day: same
figures as replaying the whole history, without reading every purchase and
sale ever on each sale (2026-12-22: ~5 s per sale on the live site)."""
from datetime import timedelta
from decimal import Decimal as D

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from stock.models import Category, Product, Purchase, Sale
from stock.services.summaries import recalc_summary_for_date


class SummaryScopeTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name="Perfume")
        self.sold = Product.objects.create(name="Rose", barcode="1000000000001", brand="Maison",
                                           category=category, default_price=D("50.00"))
        self.other = Product.objects.create(name="Oud", barcode="1000000000002", brand="Maison",
                                            category=category, default_price=D("80.00"))
        self.now = timezone.now()

    def buy(self, product, quantity, cost, days_ago):
        row = Purchase.objects.create(product=product, quantity=quantity, cost_price=D(cost), remaining=quantity)
        Purchase.objects.filter(pk=row.pk).update(date=self.now - timedelta(days=days_ago))

    def sell(self, product, quantity, price, days_ago):
        row = Sale.objects.create(product=product, quantity=quantity, unit_price=D(price))
        Sale.objects.filter(pk=row.pk).update(date=self.now - timedelta(days=days_ago))

    def test_fifo_figures_of_the_day(self):
        self.buy(self.sold, 2, "10.00", days_ago=3)
        self.buy(self.sold, 5, "20.00", days_ago=2)
        self.sell(self.sold, 1, "50.00", days_ago=1)       # takes one at 10
        self.sell(self.sold, 2, "50.00", days_ago=0)       # one at 10, one at 20
        self.buy(self.other, 4, "30.00", days_ago=3)
        self.sell(self.other, 1, "80.00", days_ago=1)
        summary = recalc_summary_for_date(timezone.localdate(self.now))
        self.assertEqual((summary.total_sales, summary.total_profit, summary.total_items_sold),
                         (D("100.00"), D("70.00"), 2))

    def test_products_not_sold_that_day_are_not_read(self):
        self.buy(self.sold, 3, "10.00", days_ago=2)
        self.sell(self.sold, 1, "50.00", days_ago=0)
        for days_ago in range(1, 30):
            self.buy(self.other, 2, "30.00", days_ago=days_ago)
            self.sell(self.other, 1, "80.00", days_ago=days_ago)
        with CaptureQueriesContext(connection) as ctx:
            summary = recalc_summary_for_date(timezone.localdate(self.now))
        self.assertEqual((summary.total_sales, summary.total_profit), (D("50.00"), D("40.00")))
        history = [q["sql"] for q in ctx.captured_queries
                   if q["sql"].startswith("SELECT") and ('"cost_price"' in q["sql"] or '"unit_price"' in q["sql"])]
        self.assertTrue(history)
        for sql in history:
            self.assertIn(f'"product_id" IN ({self.sold.pk})', sql)

    def test_a_day_without_sales_has_no_summary(self):
        self.buy(self.other, 2, "30.00", days_ago=2)
        self.sell(self.other, 1, "80.00", days_ago=1)
        self.assertIsNone(recalc_summary_for_date(timezone.localdate(self.now)))
