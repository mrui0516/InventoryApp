"""Each shop pays the supplier its own part of an inbound order (2026-12-16):
what it owes, what it paid and what is left are worked out shop by shop."""
from datetime import timedelta
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from stock.models import FinanceLog, InboundOrder, SupplierPayment
from stock.services import finance, finance_trend, store_stock
from stock.test_inbound_paid_state import PaidStateMixin, choose


class ShopPaymentsTests(PaidStateMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.shared = self.split_order()

    def split_order(self, khan=3, scentory=2, **fields):
        """Khan 300, Scentory 200 by default."""
        order = InboundOrder.objects.create(supplier=self.supplier, status="received", **fields)
        store_stock.receive_batches(product=self.product, quantity=khan + scentory, cost_price=D("100"),
                                    allocation={self.khan.id: khan, self.scentory.id: scentory},
                                    supplier=self.supplier, inbound_order=order)
        return order

    def on_the_way(self, allocation=None):
        order = InboundOrder.objects.create(supplier=self.supplier, status="pending_receipt")
        order.pending_items.create(product=self.product, quantity=5, cost_price=D("100"), allocation=allocation or {})
        return order

    def pays(self, store, amount, order=None):
        return finance.add_payment(order or self.shared, store=store, amount=D(amount), paid_on=self.today,
                                   method="bank", note="", user=self.admin)

    def bill(self, order=None):
        return finance.bill(InboundOrder.objects.get(pk=(order or self.shared).pk))

    def owed(self, order=None):
        return {s["label"]: s["owed"] for s in self.bill(order)["shops"]}

    def send(self, stores, order=None, **data):
        return self.client.post(reverse("finance_payment_add", args=[(order or self.shared).pk]), {
            "store": [s.id for s in stores], "paid_on": self.today.isoformat(), "method": "bank", **data})

    # ---------------------------------------------------------------- the rule
    def test_a_shop_that_paid_its_part_is_settled_and_the_other_still_owes(self):
        self.pays(self.scentory, "200")
        bill = self.bill()
        self.assertEqual(self.owed(), {"Khan": D("300"), "Scentory": D("0")})
        self.assertEqual([s["unpaid"] for s in bill["shops"]], [True, False])
        self.assertTrue(bill["unpaid"])
        self.pays(self.khan, "300")
        self.assertFalse(self.bill()["unpaid"])

    def test_one_shop_paying_everything_still_settles_the_order(self):
        self.pays(self.scentory, "500")
        bill = self.bill()
        self.assertFalse(bill["unpaid"])
        self.assertEqual(bill["shops"][0]["payers"], ["Scentory"])

    def test_the_order_in_which_they_pay_changes_nothing(self):
        self.pays(self.scentory, "250")         # 50 too much, meant for nobody
        self.pays(self.khan, "300")
        self.assertEqual(self.owed(), {"Khan": D("0"), "Scentory": D("-50")})
        self.assertEqual(finance.payables()[0]["owed"], D("-50"))

    def test_the_parts_always_add_up_to_the_order(self):
        for store, amount in ((self.khan, "120.55"), (self.scentory, "333.33"), (self.khan, "90")):
            self.pays(store, amount)
            bill = self.bill()
            self.assertEqual(sum(s["owed"] for s in bill["shops"]), bill["owed"])
            self.assertEqual(sum(s["paid"] for s in bill["shops"]), bill["paid"])

    def test_rounding_counts_for_each_shop(self):
        self.pays(self.khan, "299.30")
        self.pays(self.scentory, "199.40")      # 1.30 in all, under 1 for each
        self.assertFalse(self.bill()["unpaid"])
        self.assertEqual(finance.payables(), [])
        self.assertEqual(self.bill()["schedule"][0]["left"], D("0"))

    def test_instalments_are_each_shops_own(self):
        order = self.split_order(pay_instalments=2, pay_first_due=self.today - timedelta(days=1))
        self.pays(self.scentory, "200", order)   # both its months
        khan, scentory = self.bill(order)["shops"]
        self.assertEqual((khan["ask"], khan["overdue"]), (D("150"), True))
        self.assertEqual((scentory["ask"], scentory["next_due"]), (D("0"), None))
        self.assertTrue(self.bill(order)["overdue"])
        self.assertEqual(sum(r["amount"] for r in finance.supplier_forecast(self.today)), D("800"))

    # --------------------------------------------------------------- recording
    def test_the_panel_has_a_line_for_each_shop(self):
        choose(self.client, None)
        html = self.client.get(reverse("finance_payment_panel", args=[self.shared.pk])).content.decode()
        self.assertIn(f'name="amount_{self.khan.id}" class="form-control" value="300.00"', html)
        self.assertIn(f'name="amount_{self.scentory.id}" class="form-control" value="200.00"', html)
        self.assertNotIn(" checked", html)      # two to pay: whoever pays is chosen, not guessed
        self.pays(self.scentory, "200")
        html = self.client.get(reverse("finance_payment_panel", args=[self.shared.pk])).content.decode()
        self.assertIn(f'value="{self.khan.id}" checked', html)
        self.assertNotIn(f"amount_{self.scentory.id}", html)

    def test_the_shop_in_view_starts_ticked(self):
        choose(self.client, self.scentory)
        html = self.client.get(reverse("finance_payment_panel", args=[self.shared.pk])).content.decode()
        self.assertIn(f'value="{self.scentory.id}" checked', html)
        self.assertNotIn(f'value="{self.khan.id}" checked', html)

    def test_one_shop_or_both_in_one_go(self):
        data = {f"amount_{self.khan.id}": "300", f"amount_{self.scentory.id}": "200"}
        page = self.send([self.scentory], **data)
        self.assertEqual([(p.store, p.amount) for p in SupplierPayment.objects.all()], [(self.scentory, D("200"))])
        self.assertIn("still to pay Khan €300.00", str(list(page.wsgi_request._messages)[0]))
        other = self.split_order()
        self.send([self.khan, self.scentory], other, **data)
        self.assertEqual({p.store.name: p.amount for p in other.payments.all()},
                         {"Khan Perfume": D("300"), "Scentory": D("200")})

    def test_a_wrong_amount_records_neither(self):
        self.send([self.khan, self.scentory], **{f"amount_{self.khan.id}": "300", f"amount_{self.scentory.id}": "x"})
        self.send([])
        self.assertFalse(SupplierPayment.objects.exists())

    def test_goods_not_split_yet_are_asked_of_the_usual_payer(self):
        order = self.on_the_way()
        rows = finance.pay_rows(self.bill(order), [self.khan, self.scentory], self.scentory.id)
        self.assertEqual([(r["label"], r["ask"], r["can_pay"], r["ticked"]) for r in rows],
                         [("Khan", D("0"), True, False), ("Scentory", D("500"), True, True)])
        self.pays(self.scentory, "500", order)
        self.assertFalse(self.bill(order)["unpaid"])

    def test_paid_on_the_order_form_pays_each_part(self):
        order = self.on_the_way({str(self.khan.id): 1, str(self.scentory.id): 4})
        data = {"pay_mode": "paid", "pay_store": "each", "pay_method": "bank", "pay_on": self.today.isoformat()}
        for _ in range(2):                      # saving again pays nothing more
            self.client.post(reverse("inbound_order_terms", args=[order.pk]), data)
            self.assertEqual({p.store.name: p.amount for p in order.payments.all()},
                             {"Khan Perfume": D("100"), "Scentory": D("400")})
            self.assertEqual(order.payments.count(), 2)

    # --------------------------------------------------------------- correcting
    def test_a_payment_under_one_shop_is_split_into_each_part(self):
        payment = self.pays(self.scentory, "500")
        self.assertContains(self.client.get(reverse("finance_payables") + "?"), "Split by shop")
        url = reverse("finance_payment_split", args=[payment.pk])
        self.client.post(url)
        self.assertEqual({p.store.name: (p.amount, p.paid_on, p.method) for p in self.shared.payments.all()},
                         {"Khan Perfume": (D("300"), self.today, "bank"), "Scentory": (D("200"), self.today, "bank")})
        self.assertEqual(FinanceLog.objects.filter(action="split").count(), 1)
        self.client.post(url)                   # nothing more to split
        self.assertEqual(self.shared.payments.count(), 2)
        self.assertNotContains(self.client.get(reverse("finance_payables")), "Split by shop")

    def test_a_payment_for_goods_of_the_other_shop_only_moves_to_it(self):
        order = self.order()                    # all Khan's
        payment = self.pays(self.scentory, "100", order)
        self.client.post(reverse("finance_payment_split", args=[payment.pk]))
        self.assertEqual([(p.store, p.amount) for p in order.payments.all()], [(self.khan, D("100"))])

    def test_the_cash_of_the_month_follows_the_split(self):
        payment = self.pays(self.scentory, "500")
        finance.split_payment(payment, self.admin)
        for store, amount in ((self.khan, D("300")), (self.scentory, D("200"))):
            self.assertEqual(finance.month_cash(self.month, self.today, store)["bank"]["out"], amount)

    # ----------------------------------------------------------------- the pages
    def test_one_shop_sees_only_what_it_owes(self):
        self.pays(self.scentory, "200")
        self.assertEqual(finance.payables(self.scentory), [])
        self.assertEqual(finance.payables(self.khan)[0]["owed"], D("300"))
        self.assertEqual(finance.unpaid(self.khan)["suppliers"], D("300"))
        panel = reverse("finance_payment_panel", args=[self.shared.pk])
        for store, seen in ((self.khan, True), (self.scentory, False), (None, True)):
            choose(self.client, store)
            for name in ("finance", "finance_payables"):
                self.assertEqual(panel in self.client.get(reverse(name)).content.decode(), seen, (store, name))
            listed = self.page(pay="unpaid").context["purchases"]
            self.assertEqual([g["key"] for g in listed], [f"in-{self.shared.pk}"] if seen else [])
            state = self.group(self.page(), self.shared)["pay_state"]
            self.assertEqual(state, "unpaid" if seen else "paid")

    def test_all_stores_says_who_owes_what(self):
        choose(self.client, None)
        page = self.client.get(reverse("finance_payables"))
        self.assertEqual([(s["label"], s["owed"]) for s in page.context["by_shop"]],
                         [("Khan", D("300")), ("Scentory", D("200"))])
        bill = finance_trend.next_bills(finance.payables(), self.today)[0]
        self.assertEqual(bill["shops"], [{"label": "Khan", "amount": D("300")}, {"label": "Scentory", "amount": D("200")}])
        self.assertContains(self.page(), "<dt>Khan owes</dt><dd>EUR 300.00</dd>")

    def test_the_inbound_card_says_which_shop_still_owes(self):
        order = self.on_the_way({str(self.khan.id): 1, str(self.scentory.id): 4})
        self.pays(self.scentory, "400", order)
        self.assertContains(self.client.get(reverse("inbound")), "Khan &euro;100.00 &middot; Scentory paid")
