"""Today: the All / Retail / Revenda switch and each product's profit (2026-12-22)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import Customer, Product, Purchase, Sale, SaleOrder
from .test_store_stock_pages import PagesMixin


class TodayChannelSwitchTests(PagesMixin, TestCase):
    def setUp(self):
        super().setUp()
        session = self.client.session
        session["active_store_id"] = "all"
        session.save()
        self.trade = Customer.objects.create(name="Atacado", kind="revenda")
        self.regular = Customer.objects.create(name="Ana", kind="retail")
        # (customer, qty, price, cost of the line)
        for customer, qty, price, cost in ((self.trade, 3, "20", "30"), (None, 1, "50", "20"),
                                           (self.regular, 2, "40", "50")):
            order = SaleOrder.objects.create(store=self.khan, customer=customer)
            Sale.objects.create(order=order, product=self.product, quantity=qty, unit_price=Decimal(price),
                                store=self.khan, customer=customer, cost_basis=Decimal(cost))

    def today(self, ch=None):
        return self.client.get(reverse("daily_summary"), {"ch": ch} if ch else {})

    def test_all_shows_both_channels(self):
        ctx = self.today().context
        self.assertEqual((ctx["order_count"], ctx["total_amount"]), (3, Decimal("190.00")))
        self.assertEqual([r["kind"] for r in ctx["channel_rows"]], ["retail", "revenda"])

    def test_retail_counts_walk_ins_and_retail_customers_only(self):
        ctx = self.today("retail").context
        self.assertEqual((ctx["order_count"], ctx["total_amount"], ctx["total_qty"]), (2, Decimal("130.00"), 3))
        self.assertEqual({o.customer_id for o in ctx["orders"]}, {None, self.regular.id})
        self.assertEqual([r["kind"] for r in ctx["channel_rows"]], ["retail"])
        self.assertEqual(ctx["trend"]["rows"][-1]["value"], Decimal("130.00"))
        self.assertEqual(ctx["total_profit"], Decimal("60.00"))          # (50-20) + (80-50)

    def test_revenda_counts_trade_customers_only(self):
        ctx = self.today("revenda").context
        self.assertEqual((ctx["order_count"], ctx["total_amount"]), (1, Decimal("60.00")))
        self.assertEqual([r["kind"] for r in ctx["channel_rows"]], ["revenda"])
        self.assertEqual(ctx["total_profit"], Decimal("30.00"))
        self.assertEqual([p["revenue"] for p in ctx["top_products"]], [Decimal("60.00")])

    def test_stock_received_does_not_follow_the_channel(self):
        Purchase.objects.create(product=self.product, store=self.khan, quantity=4, remaining=4,
                                cost_price=Decimal("10"))
        self.assertEqual(self.today("revenda").context["received_units"], 4)

    def test_links_keep_the_channel(self):
        ctx = self.today("revenda").context
        self.assertIn("ch=revenda", ctx["prev_day_url"])
        self.assertIn("ch=revenda", ctx["bars_base"])
        self.assertIn("ch=revenda", ctx["full_records_url"])
        self.assertEqual([t["on"] for t in ctx["channel_tabs"]], [False, False, True])
        self.assertNotIn("ch=", ctx["channel_tabs"][0]["url"])

    def test_an_unknown_channel_is_all(self):
        self.assertEqual(self.today("nope").context["order_count"], 3)


class TodayProductProfitTests(PagesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.pick(self.khan)
        order = SaleOrder.objects.create(store=self.khan)
        self.line = Sale.objects.create(order=order, product=self.product, quantity=2, unit_price=Decimal("40"),
                                        store=self.khan, cost_basis=Decimal("50"))
        loss = SaleOrder.objects.create(store=self.khan)
        other = Product.objects.create(name="Rose", brand="B", barcode="9940000000002", category=self.cat)
        Sale.objects.create(order=loss, product=other, quantity=1, unit_price=Decimal("10"),
                            store=self.khan, cost_basis=Decimal("15"))

    def test_each_line_and_top_product_shows_profit_and_margin(self):
        page = self.client.get(reverse("daily_summary"))
        lines = {i.product_id: (i.line_profit, i.line_margin) for o in page.context["orders"] for i in o.summary_items}
        self.assertEqual(lines[self.product.id], (Decimal("30.00"), 38))     # 30 / 80
        top = {t["product"].id: (t["profit"], t["margin"]) for t in page.context["top_products"]}
        self.assertEqual(top[self.product.id], (Decimal("30.00"), 38))
        self.assertContains(page, "€30.00 &middot; 38%", count=2)
        self.assertContains(page, 'class="ord-profit neg"')                  # the line sold at a loss

    def test_a_manager_who_is_not_admin_sees_no_profit(self):
        manager = get_user_model().objects.create_user("mgr", password="pw123456", is_staff=True)
        self.client.force_login(manager)
        self.pick(self.khan)
        page = self.client.get(reverse("daily_summary"))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'class="ord-profit')
        self.assertNotContains(page, 'class="tp-profit')

