"""Lists that read related data with the list, not one query per row (2026-12-22)."""
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from .models import Product, Purchase
from .test_store_stock_pages import PagesMixin


class ListQueryCountTests(PagesMixin, TestCase):
    """Catalog and Prices read each product's strength and cost with the list,
    not one query per product (2026-12-22: 153 and 154 queries)."""

    def add_products(self, n, start):
        from .models import Concentration
        edp = Concentration.objects.first() or Concentration.objects.create(name="Eau de Parfum", short="EDP")
        for i in range(start, start + n):
            p = Product.objects.create(name=f"P{i}", brand="B", barcode=f"99500000{i:05d}", category=self.cat,
                                       concentration=edp, wholesale_price=Decimal("20"), volume_ml=100)
            Purchase.objects.create(product=p, store=self.khan, quantity=3, remaining=3, cost_price=Decimal("9"))

    def count(self, url):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.get(url)                                    # settings and types cached
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(ctx.captured_queries)

    def test_catalog_and_prices_do_not_grow_with_the_list(self):
        self.pick(self.khan)
        self.add_products(2, 0)
        few = {u: self.count(reverse(u)) for u in ("catalog", "product_prices", "product_list")}
        self.add_products(8, 2)
        many = {u: self.count(reverse(u)) for u in ("catalog", "product_prices", "product_list")}
        self.assertEqual(few, many)

    def test_fifo_costs_in_bulk_match_one_by_one(self):
        self.add_products(3, 20)
        first = Product.objects.get(name="P20")
        Purchase.objects.filter(product=first).update(remaining=0)     # sold out: the last cost
        Purchase.objects.create(product=first, store=self.khan, quantity=1, remaining=0, cost_price=Decimal("11"))
        empty = Product.objects.create(name="Never", brand="B", barcode="9950000099999", category=self.cat)
        ids = list(Product.objects.values_list("id", flat=True))
        bulk = Product.fifo_cost_prices(ids)
        self.assertEqual(bulk, {p.id: p.current_fifo_cost_price() for p in Product.objects.all()})
        self.assertEqual((bulk[first.id], bulk[empty.id]), (Decimal("11"), Decimal("0.00")))


class CustomerListQueryTests(PagesMixin, TestCase):
    """The customer list works out each customer's orders, spend, balance and
    last order in one query; counting and sorting no longer repeat it."""

    def test_the_per_customer_figures_are_read_once(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from .models import Customer, Sale, SaleOrder
        for i in range(3):
            customer = Customer.objects.create(name=f"C{i}", kind="revenda" if i else "retail")
            order = SaleOrder.objects.create(store=self.khan, customer=customer)
            Sale.objects.create(order=order, product=self.product, quantity=1, unit_price=Decimal("10"),
                                store=self.khan, customer=customer)
        self.pick(self.khan)
        for params in ({}, {"kind": "revenda", "status": "quiet", "sort": "spent"}):
            with CaptureQueriesContext(connection) as ctx:
                page = self.client.get(reverse("customer_search"), params)
            self.assertEqual(page.status_code, 200)
            heavy = [q for q in ctx.captured_queries if "stock_arinvoice" in q["sql"]]
            self.assertEqual(len(heavy), 1, params)
        self.assertEqual(page.context["kind_counts"]["all_count"], 0)       # nobody is quiet yet
        self.assertEqual(self.client.get(reverse("customer_search"), {"kind": "revenda"})
                         .context["customer_summary"]["customer_count"], 2)
