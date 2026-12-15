"""Paying a supplier from wherever the bill shows, and the Finance overview's
drawings, which must agree with the figures of the month (2026-12-15)."""
from datetime import datetime, timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from stock.models import BusinessSettings, InboundOrder, Purchase, Sale, SaleOrder, SaleOrderPayment, SupplierPayment
from stock.services import finance, finance_trend
from stock.test_inbound_paid_state import PaidStateMixin


class PayingTests(PaidStateMixin, TestCase):
    def panel(self, order, **params):
        return self.client.get(reverse("finance_payment_panel", args=[order.pk]), params)

    def send(self, order, amount, **data):
        return self.client.post(reverse("finance_payment_add", args=[order.pk]), {
            "store": self.scentory.id, "amount": amount, "paid_on": self.today.isoformat(), "method": "bank", **data})

    def test_the_panel_asks_for_all_that_is_owed(self):
        html = self.panel(self.order()).content.decode()
        self.assertIn('name="amount" class="form-control" value="100.00"', html)
        self.assertIn("Save payment", html)

    def test_with_instalments_it_asks_for_the_next_one(self):
        order = self.order(pay_instalments=4)
        self.assertEqual(finance.bill(order)["ask"], D("25.00"))
        html = self.panel(order).content.decode()
        self.assertIn('value="25.00"', html)
        self.assertIn("All &euro;100.00", html)

    def test_a_payment_returns_to_the_page_it_was_made_from(self):
        order = self.order()
        back = reverse("sales_records") + "?view=purchases"
        self.assertRedirects(self.send(order, "100", next=back), back, fetch_redirect_response=False)
        self.assertRedirects(self.send(self.order(), "1", next="https://evil.example/"), reverse("finance_payables"))
        self.assertFalse(finance.bill(InboundOrder.objects.get(pk=order.pk))["unpaid"])

    def test_paid_in_full_offers_no_form(self):
        order = self.order()
        self.pay(order, "100")
        self.assertNotContains(self.panel(order), "Save payment")

    def test_only_admins_may_open_it(self):
        manager = get_user_model().objects.create_user("pay_mgr", password="pw123456")
        manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        self.client.force_login(manager)
        order = self.order()
        self.assertNotEqual(self.panel(order).status_code, 200)
        self.send(order, "100")
        self.assertFalse(SupplierPayment.objects.exists())
        self.assertNotContains(self.page(), "Record payment")

    def test_the_bill_can_be_paid_where_it_shows(self):
        order = self.order()
        url = reverse("finance_payment_panel", args=[order.pk])
        for page in (self.page(), self.client.get(reverse("finance")), self.client.get(reverse("finance_payables")),
                     self.client.get(reverse("inbound_order_edit", args=[order.pk]))):
            self.assertContains(page, url)
        self.pay(order, "100")
        for page in (self.page(), self.client.get(reverse("finance")), self.client.get(reverse("finance_payables"))):
            self.assertNotContains(page, url)

    def test_an_order_still_on_the_way_can_be_paid_on_inbound(self):
        order = InboundOrder.objects.create(supplier=self.supplier, status="pending_receipt")
        order.pending_items.create(product=self.product, quantity=2, cost_price=D("50"))
        page = self.client.get(reverse("inbound"))
        self.assertContains(page, reverse("finance_payment_panel", args=[order.pk]))
        self.assertContains(page, "Unpaid, due")

    def test_rounding_is_not_a_debt_anywhere(self):
        order = self.order()
        self.pay(order, "99.60")
        self.assertEqual(finance.payables(), [])
        self.assertEqual(self.group(self.page(), order)["pay_state"], "paid")
        self.assertFalse(finance.bill(order)["unpaid"])


class NextBillsTests(PaidStateMixin, TestCase):
    def test_overdue_first_then_the_next_30_days_only(self):
        soon = self.order(pay_first_due=self.today + timedelta(days=10))
        self.order(pay_first_due=self.today + timedelta(days=45))
        late = self.order(pay_first_due=self.today - timedelta(days=3))
        bills = finance_trend.next_bills(finance.payables(), self.today)
        self.assertEqual([b["order"].pk for b in bills], [late.pk, soon.pk])
        self.assertEqual([(b["overdue"], b["days"]) for b in bills], [(True, 3), (False, 10)])

    def test_instalments_count_only_what_is_due_by_then(self):
        self.order(pay_instalments=4, pay_first_due=self.today)
        bill = finance_trend.next_bills(finance.payables(), self.today)[0]
        self.assertEqual(bill["owed"], D("100.00"))
        self.assertLess(bill["amount"], D("100.00"))


class TrendTests(PaidStateMixin, TestCase):
    def sale(self, price="80", cost="50", units=1, store=None, months_ago=0):
        store = store or self.khan
        day = finance._months_after(self.month, -months_ago)
        at = timezone.make_aware(datetime(day.year, day.month, 1, 12))
        order = SaleOrder.objects.create(store=store)
        SaleOrder.objects.filter(pk=order.pk).update(created_at=at)
        SaleOrderPayment.objects.create(order=order, method="cash", amount=D(price) * units)
        sale = Sale.objects.create(order=order, product=self.product, quantity=units, unit_price=D(price),
                                   payment_method="cash", store=store, cost_basis=D(cost) * units)
        Sale.objects.filter(pk=sale.pk).update(date=at)

    def test_each_month_agrees_with_the_months_own_figures(self):
        BusinessSettings.objects.update(payables_from=finance._months_after(self.month, -2))
        for ago in range(3):
            self.sale(months_ago=ago, units=ago + 1)
            self.expense("10", period=finance._months_after(self.month, -ago), paid_on=self.today, method="bank")
        self.sale(store=self.scentory)
        for store in (None, self.khan, self.scentory):
            for row in finance_trend.month_trend(self.today, store)[-3:]:
                end = min(finance._months_after(row["month"], 1) - timedelta(days=1), self.today)
                profit = finance.month_profit(row["month"], end, store)
                cash = finance.month_cash(row["month"], end, store)
                self.assertEqual((row["gross"], row["expenses"], row["net"], row["cash_net"]),
                                 (profit["gross"], profit["expenses"], profit["net"], cash["net"]))

    def test_months_before_finance_started_have_no_net(self):
        BusinessSettings.objects.update(payables_from=self.month)
        self.sale(months_ago=1)
        self.sale()
        before, now = finance_trend.month_trend(self.today)[-2:]
        self.assertEqual((before["sales"], before["net"], before["cash_in"]), (D("80.00"), None, None))
        self.assertIsNotNone(now["net"])
        self.assertContains(self.client.get(reverse("finance")), "not recorded")

    def test_the_bars_share_one_axis(self):
        trend = [{"label": "Nov", "month": self.month, "a": D("150"), "b": D("30")},
                 {"label": "Dec", "month": self.month, "a": D("75"), "b": None}]
        chart = finance_trend.columns(trend, ("a", "A"), ("b", "B"))
        self.assertEqual(chart["top"], D("200"))
        self.assertEqual([r["a"]["pct"] for r in chart["rows"]], ["75.0", "37.5"])
        self.assertIsNone(chart["rows"][1]["b"]["pct"])

    def test_the_split_adds_up_and_says_a_loss(self):
        row = {"sales": D("100"), "charges": D("5"), "gross": D("40"), "expenses": D("15")}
        split = finance_trend.sales_split(row)
        self.assertEqual([p["amount"] for p in split["parts"]], [D("60"), D("15"), D("30")])
        self.assertEqual(sum(p["amount"] for p in split["parts"]), split["total"])
        self.assertEqual(finance_trend.sales_split({**row, "expenses": D("60")})["short"], D("15"))

    def test_money_in_stock_by_shop_and_idle(self):
        self.order(units=2)                                        # Khan, 100 at cost, new
        Purchase.objects.update(date=timezone.now() - timedelta(days=120))
        money = finance_trend.stock_money(finance_trend.month_trend(self.today), None, self.today)
        self.assertEqual((money["cost"], money["idle"], money["idle_products"]), (D("100.00"), D("100.00"), 1))
        self.assertEqual([(s["label"], s["cost"]) for s in money["shops"]], [("Khan", D("100.00")), ("Scentory", D("0.00"))])
        self.sale()
        money = finance_trend.stock_money(finance_trend.month_trend(self.today), None, self.today)
        self.assertEqual(money["idle"], D("0.00"))

    def test_the_page_does_not_slow_down_with_more_orders(self):
        def queries():
            with CaptureQueriesContext(connection, ) as seen:
                self.assertEqual(self.client.get(reverse("finance")).status_code, 200)
            return len(seen)
        self.order()
        self.sale()
        queries()
        few = queries()
        for _ in range(6):
            self.order()
            self.sale()
        self.assertLessEqual(queries(), few)
