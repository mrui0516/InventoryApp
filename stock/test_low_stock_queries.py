"""The low stock list costs the same few queries however many products are low
(2026-12-22: ``.only()`` left out fields the display name reads, so every low
product cost four or five more queries - 725 for 160 products)."""
from decimal import Decimal as D

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from stock.models import Category, Product, Purchase
from stock.services.low_stock import low_stock_data


class LowStockQueryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.category = Category.objects.create(name="Perfume")
        self.made = 0

    def add_low(self, count):
        for _ in range(count):
            self.made += 1
            product = Product.objects.create(name=f"Scent {self.made}", barcode=f"20000000{self.made:05d}",
                                             brand="Maison", model="Eau", spec="100ml", color="Gold",
                                             category=self.category, default_price=D("40.00"))
            Purchase.objects.create(product=product, quantity=1, cost_price=D("10.00"), remaining=1)

    def queries(self):
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            data = low_stock_data()
        return data["count"], len(ctx.captured_queries)

    def test_queries_do_not_grow_with_the_list(self):
        self.add_low(2)
        self.queries()          # settings and product types are read once per process
        few, few_queries = self.queries()
        self.add_low(8)
        many, many_queries = self.queries()
        self.assertEqual((few, many), (2, 10))
        self.assertEqual(many_queries, few_queries)
        self.assertLessEqual(many_queries, 8)
