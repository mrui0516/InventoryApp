"""The daily cash count (2026-12-16): services/cash_count.py."""
from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from stock.models import ARInvoice, ARPayment, CashCount, Customer, SaleOrder, SaleOrderPayment, StoreProfile
from stock.test_inbound_paid_state import PaidStateMixin, choose


class CashCountTests(PaidStateMixin, TestCase):
    def setUp(self):
        super().setUp()
        choose(self.client, self.khan)

    def sale(self, amount, method="cash", store=None, **fields):
        order = SaleOrder.objects.create(store=store or self.khan, **fields)
        SaleOrderPayment.objects.create(order=order, method=method, amount=D(amount))
        return order

    def count(self, follow=True, **data):
        data = {"counted": "100", "left": "50", "opening": "50", **data}
        return self.client.post(reverse("cash_count"), data, follow=follow)

    def yesterday(self, left="30"):
        return CashCount.objects.create(store=self.khan, day=self.today - timedelta(days=1), opening=D("0"),
                                        counted_at=timezone.now() - timedelta(hours=20), counted=D(left),
                                        first_counted=D(left), left=D(left))

    def test_only_the_shops_cash_counts(self):
        self.sale("60")
        self.sale("40", method="card")
        self.sale("70", store=self.scentory)
        self.sale("-15", is_return=True)
        invoice = ARInvoice.objects.create(customer=Customer.objects.create(name="Ana"), store=self.khan,
                                           total_amount=D("20"))
        ARPayment.objects.create(invoice=invoice, amount=D("5"), method="cash")
        page = self.count(counted="92,50", paid_out="5", paid_note="Stamps")
        count = CashCount.objects.get()
        self.assertEqual((count.opening, count.sales, count.refunds, count.iou, count.paid_out),
                         (D("50"), D("60"), D("-15"), D("5"), D("5")))
        self.assertEqual((count.expected, count.difference, count.banked, count.user),
                         (D("95"), D("-2.50"), D("42.50"), self.admin))
        self.assertContains(page, "€2.50 missing.")

    def test_the_next_day_starts_from_what_was_left(self):
        last = self.yesterday()
        old = self.sale("500")
        SaleOrder.objects.filter(pk=old.pk).update(created_at=last.counted_at - timedelta(minutes=1))
        self.sale("20")
        self.assertNotContains(self.client.get(reverse("cash_count")), "start of today")
        self.assertContains(self.count(counted="50", opening="999"), "The till is right.")
        self.assertEqual(CashCount.objects.get(day=self.today).opening, D("30"))

    def test_counting_again_replaces_it_and_keeps_the_first_number(self):
        self.count(counted="40", left="40")
        self.count(counted="50", left="50")
        count = CashCount.objects.get()
        self.assertEqual((count.counted, count.first_counted, count.difference), (D("50"), D("40"), D("0")))
        self.assertContains(self.client.get(reverse("cash_count")), "first counted &euro;40.00")

    def test_nothing_is_shown_before_it_is_counted(self):
        self.yesterday()
        self.sale("123.45")
        self.assertNotContains(self.client.get(reverse("cash_count")), "123.45")

    def test_what_makes_no_sense_is_refused(self):
        for data, text in (({"counted": ""}, "Counted: enter an amount."), ({"counted": "abc"}, "must be a number"),
                           ({"counted": "NaN"}, "must be a number"), ({"left": "200"}, "More stays in the till"),
                           ({"counted": "-1", "left": "-2"}, "cannot be negative"),
                           ({"paid_out": "5"}, "Say what the money paid out was for."),
                           ({"opening": ""}, "enter an amount")):
            self.assertContains(self.count(**data), text)
        self.assertFalse(CashCount.objects.exists())

    def test_all_stores_shows_every_till_and_counts_none(self):
        self.yesterday()
        choose(self.client, None)
        self.assertEqual(CashCount.objects.count(), 1)
        page = self.count()
        self.assertContains(page, "Pick the shop whose till you count.")
        self.assertContains(page, "Khan")
        self.assertEqual(CashCount.objects.count(), 1)

    def test_staff_count_their_own_shop_and_see_no_history(self):
        self.yesterday(left="31")
        staff = User.objects.create_user("till", password="x")
        StoreProfile.objects.update_or_create(user=staff, defaults={"store": self.khan})
        self.client.force_login(staff)
        page = self.client.get(reverse("cash_count"))
        self.assertNotContains(page, "Earlier counts")
        self.count(counted="31", left="31")
        self.assertEqual(CashCount.objects.get(day=self.today).user, staff)
