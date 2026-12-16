"""The pages used every day (2026-12-16): Today, an order, Orders, a product."""
from datetime import date, timedelta
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from stock.models import Product, Category, Purchase, Sale, SaleOrder
from stock.orders_views import range_text
from stock.services.dashboard import payment_rows
from stock.services.reorder import days_left
from stock.services.sales_bars import by_day, by_week
from stock.templatetags.math_extras import eur


class FormatTests(SimpleTestCase):
    def test_money(self):
        self.assertEqual(eur(D("1234.5")), "€1,234.50")
        self.assertEqual(eur(-5), "-€5.00")

    def test_a_range_says_each_part_once(self):
        day = date(2026, 12, 16)
        self.assertEqual(range_text(day, day), "16 Dec 2026")
        self.assertEqual(range_text(date(2026, 12, 1), day), "1 – 16 Dec 2026")
        self.assertEqual(range_text(date(2026, 11, 16), day), "16 Nov – 16 Dec 2026")
        self.assertEqual(range_text(date(2025, 12, 20), day), "20 Dec 2025 – 16 Dec 2026")

    def test_payment_shares(self):
        rows = payment_rows({"cash": D("25"), "card": D("75"), None: D("9"), "mbway": D("0")})
        self.assertEqual([(r["code"], r["pct"]) for r in rows], [("card", 75.0), ("cash", 25.0)])
        self.assertEqual(payment_rows({}), [])


class CommonPagesTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("cp_admin", password="pw123456"))
        category = Category.objects.create(name="Perfume")
        self.product = Product.objects.create(name="Asad", brand="Lattafa", barcode="9700000000777",
                                              category=category, default_price=D("30"))
        Purchase.objects.create(product=self.product, quantity=20, remaining=20, cost_price=D("10"))
        Purchase.objects.update(date=timezone.now() - timedelta(days=60))

    def sell(self, quantity, days_ago=0, method="cash"):
        order = SaleOrder.objects.create()
        sale = Sale.objects.create(order=order, product=self.product, quantity=quantity,
                                   unit_price=D("30"), payment_method=method)
        at = timezone.now() - timedelta(days=days_ago)
        SaleOrder.objects.filter(pk=order.pk).update(created_at=at)
        Sale.objects.filter(pk=sale.pk).update(date=at)
        return order

    def test_the_day_bars_cover_every_day(self):
        self.sell(1)
        self.sell(2, days_ago=3)
        self.sell(5, days_ago=14)                             # before the first bar
        bars = by_day(Sale.objects.all(), timezone.localdate())
        self.assertEqual(len(bars["rows"]), 14)
        self.assertEqual([r["value"] for r in bars["rows"] if r["value"]], [D("60"), D("30")])
        self.assertEqual([r["h"] for r in bars["rows"] if r["value"]], [100.0, 50.0])
        self.assertTrue(bars["rows"][-1]["on"])

    def test_no_sales_draw_no_bars(self):
        self.assertFalse(by_day(Sale.objects.all(), timezone.localdate())["any"])
        self.assertFalse(by_week(Sale.objects.all(), timezone.localdate())["any"])

    def test_the_week_bars_end_today(self):
        self.sell(1)
        self.sell(2, days_ago=7)
        rows = by_week(Sale.objects.all(), timezone.localdate())["rows"]
        self.assertEqual([r["value"] for r in rows[-2:]], [2, 1])
        self.assertEqual(rows[-1]["until"], timezone.localdate())

    def test_how_long_the_stock_lasts(self):
        self.assertIsNone(days_left(self.product.pk))         # never sold: no guess
        self.sell(2)
        self.assertGreater(days_left(self.product.pk), 0)
        Purchase.objects.update(remaining=0)
        self.assertIsNone(days_left(self.product.pk))         # nothing left

    def test_today_compares_with_the_same_weekday(self):
        self.sell(2)
        self.sell(1, days_ago=7)
        context = self.client.get(reverse("daily_summary")).context
        self.assertEqual(context["week_ago"], timezone.localdate() - timedelta(days=7))
        self.assertEqual(len(context["trend"]["rows"]), 14)

    def test_the_order_page_shows_how_it_was_paid(self):
        order = self.sell(2, method="card")
        response = self.client.get(reverse("sale_order_detail", args=[order.pk]))
        self.assertEqual([(r["code"], r["amount"]) for r in response.context["payment_rows"]], [("card", D("60"))])
        self.assertContains(response, "€60.00")

    def test_the_dashboard_uses_the_shared_tiles(self):
        self.sell(1)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, 'class="op-kpi hi"', count=1)
        self.assertContains(response, 'class="seg pay-cash"')
        self.assertNotContains(response, "snapshot-card")
