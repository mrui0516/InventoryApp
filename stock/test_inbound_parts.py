"""An inbound order that arrives in parts (2026-12-15)."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (BusinessSettings, Category, InboundOrder, InboundPendingItem, Product, Purchase, Store,
                     Supplier, SupplierPayment)
from .services import finance
from .services.inbound_receipt import close_rest, progress, receive
from .services.inbound_rollback import can_roll_back, roll_back_receipt
from .services.low_stock import in_transit_quantities

D = Decimal


class PartsMixin:
    def setUp(self):
        self.khan = Store.get_default() or Store.objects.create(name="Khan Perfume", is_default=True)
        self.scentory = Store.objects.filter(name="Scentory").first() or Store.objects.create(name="Scentory")
        self.boss = get_user_model().objects.create_superuser("parts_boss", "p@x.com", "pw")
        self.client.force_login(self.boss)
        self.today = timezone.localdate()
        BusinessSettings.get()
        BusinessSettings.objects.update(payables_from=self.today - timedelta(days=90))
        category = Category.objects.create(name="Parts")
        self.a, self.b = (Product.objects.create(name=n, brand="B", barcode=f"99100000000{i}", category=category)
                          for i, n in ((10, "Asad"), (11, "Yara")))
        self.supplier = Supplier.objects.create(name="Parts Supplier")
        self.order = InboundOrder.objects.create(supplier=self.supplier, status="pending_receipt", shipping=D("10.00"),
                                                 iva_rate=D("23"), invoice_date=self.today)
        self.line = self.add(self.a, 3, "5.00", "10.00")
        self.other = self.add(self.b, 4, "20.00", "0")
        self.due = finance.order_due(self.order)
        self.url = reverse("inbound_receive", args=[self.order.pk])

    def add(self, product, quantity, cost, share="0", **extra):
        return InboundPendingItem.objects.create(inbound_order=self.order, product=product, quantity=quantity,
                                                 cost_price=D(cost), shipping_share=D(share), **extra)

    def fresh(self):
        return InboundOrder.objects.get(pk=self.order.pk)

    def take(self, line, khan=0, scentory=0):
        return receive(self.fresh(), {line.pk: {self.khan.pk: khan, self.scentory.pk: scentory}})

    def arrive(self, follow=True, **counts):
        """counts: a=(khan, scentory), b=(khan, scentory)"""
        data = {"action": "arrive"}
        for key, (khan, scentory) in counts.items():
            pk = {"a": self.line, "b": self.other}[key].pk
            data.update({f"now-{pk}-{self.khan.pk}": khan, f"now-{pk}-{self.scentory.pk}": scentory})
        return self.client.post(self.url, data, follow=follow)

    def edit(self, **fields):
        lines = list(self.fresh().pending_items.all())
        data = {"action": "save", "supplier": self.supplier.pk, "invoice_date": self.today.isoformat(),
                "lines-TOTAL_FORMS": len(lines), "lines-INITIAL_FORMS": len(lines), "lines-MIN_NUM_FORMS": 0,
                "lines-MAX_NUM_FORMS": 1000}
        for n, line in enumerate(lines):
            data.update({f"lines-{n}-id": line.pk, f"lines-{n}-quantity": line.quantity,
                         f"lines-{n}-cost_price": line.cost_price})
        return self.client.post(self.url, {**data, **fields}, follow=True)


class ReceivePartTests(PartsMixin, TestCase):
    def test_only_what_arrived_goes_into_stock(self):
        self.arrive(a=(1, 1))
        order = self.fresh()
        self.assertEqual((order.status, order.received_at), ("pending_receipt", None))
        self.assertEqual(self.a.total_stock(), 2)
        self.assertEqual(self.b.total_stock(), 0)
        self.assertEqual(dict(order.items.values_list("received_store", "quantity")),
                         {self.khan.pk: 1, self.scentory.pk: 1})
        self.assertEqual(in_transit_quantities(), {self.a.pk: 1, self.b.pk: 4})
        self.assertEqual(progress(order), {"arrived": 2, "coming": 5, "ordered": 7, "percent": 28, "partial": True})

    def test_the_last_part_finishes_the_order(self):
        self.arrive(a=(2, 0))
        response = self.arrive(a=(1, 0), b=(0, 4))
        order = self.fresh()
        self.assertEqual(order.status, "received")
        self.assertIsNotNone(order.received_at)
        self.assertFalse(order.pending_items.exists())
        self.assertEqual(sorted(order.items.values_list("delivery", flat=True)), [1, 2, 2])
        self.assertRedirects(response, reverse("inbound"))

    def test_every_part_costs_the_same_and_the_bill_does_not_move(self):
        # 5.00 + 23% + 10/3 of shipping = 9.48, whatever way it is split
        for _ in range(3):
            self.take(self.line, khan=1)
            self.assertEqual(finance.order_due(self.fresh()), self.due)
            self.assertEqual(self.fresh().total_amount, self.due)
        self.assertEqual(set(Purchase.objects.values_list("cost_price", flat=True)), {D("9.48")})

    def test_more_than_is_to_come_is_refused_and_changes_nothing(self):
        response = self.arrive(a=(2, 2), b=(1, 0))
        self.assertContains(response, "4 counted, 3 to come")
        self.assertFalse(Purchase.objects.exists())

    def test_nothing_counted_and_bad_numbers_are_refused(self):
        self.assertContains(self.arrive(a=(0, 0)), "Nothing counted")
        self.assertContains(self.client.post(self.url, {"action": "arrive", f"now-{self.line.pk}-{self.khan.pk}": "-1"},
                                             follow=True), "whole numbers")
        self.assertFalse(Purchase.objects.exists())

    def test_a_line_of_another_order_is_refused(self):
        other = InboundOrder.objects.create(supplier=self.supplier, status="pending_receipt")
        line = InboundPendingItem.objects.create(inbound_order=other, product=self.a, quantity=1, cost_price=D("1"))
        with self.assertRaises(ValueError):
            receive(self.fresh(), {line.pk: {self.khan.pk: 1}})

    def test_the_same_delivery_sent_twice_counts_once(self):
        data = {"action": "arrive", f"now-{self.line.pk}-{self.khan.pk}": 1, "submit_token": "a" * 32}
        self.client.post(self.url, data)
        response = self.client.post(self.url, data, follow=True)
        self.assertContains(response, "not added again")
        self.assertEqual(self.a.total_stock(), 1)

    def test_shipping_must_be_allocated_before_the_first_part(self):
        InboundOrder.objects.update(shipping=D("12.00"))
        self.assertContains(self.client.get(self.url), "allocated to the lines")
        self.arrive(a=(1, 0))
        self.assertFalse(Purchase.objects.exists())

    def test_the_split_planned_keeps_what_is_left_of_it(self):
        InboundPendingItem.objects.filter(pk=self.other.pk).update(
            allocation={str(self.khan.pk): 2, str(self.scentory.pk): 2})
        self.take(self.other, khan=2)
        self.other.refresh_from_db()
        self.assertEqual(self.other.allocation, {str(self.scentory.pk): 2})
        self.take(self.other, khan=1)           # not as planned: no plan any more
        self.other.refresh_from_db()
        self.assertEqual(self.other.allocation, {})

    def test_an_employee_cannot_receive(self):
        self.client.force_login(get_user_model().objects.create_user("parts_emp", password="pw"))
        self.arrive(a=(1, 0))
        self.assertFalse(Purchase.objects.exists())


class MoneyTests(PartsMixin, TestCase):
    def test_the_bill_is_the_whole_invoice_and_goods_count_once(self):
        before = finance.business_value()
        self.take(self.other, khan=3)
        after = finance.business_value()
        self.assertEqual(finance.payables()[0]["owed"], self.due)
        self.assertEqual(after["value"], before["value"])
        self.assertEqual(after["stock"], D("73.80"))
        self.assertEqual(after["stock"] + after["on_the_way"], before["on_the_way"])

    def test_closing_takes_the_rest_off_the_bill(self):
        self.take(self.line, khan=2)            # 2 x 9.48
        response = self.client.post(self.url, {"action": "close"}, follow=True)
        order = self.fresh()
        self.assertContains(response, "5 unit(s) cancelled")
        self.assertEqual((order.status, order.total_amount, order.shipping), ("received", D("18.96"), D("6.67")))
        self.assertEqual(finance.order_due(order), D("18.96"))
        self.assertEqual(order.received_at, order.items.get().date)

    def test_closing_says_when_too_much_was_paid(self):
        finance.add_payment(self.order, store=self.khan, amount=self.due, paid_on=self.today, method="bank", note="",
                            user=self.boss)
        self.take(self.line, khan=2)
        self.assertContains(self.client.post(self.url, {"action": "close"}, follow=True), "paid too much")

    def test_nothing_arrived_cannot_be_closed(self):
        with self.assertRaises(ValueError):
            close_rest(self.fresh())
        self.assertEqual(self.fresh().pending_items.count(), 2)

    def test_a_pending_iva_order_owes_the_same_on_purchases_and_in_finance(self):
        # the list used to add the IVA to lines it had already added it to
        page = self.client.get(reverse("sales_records"), {"view": "purchases", "pay": "unpaid"})
        self.assertEqual(page.context["purchases"][0]["order_owing"], self.due)


class RollBackTests(PartsMixin, TestCase):
    def test_the_last_delivery_goes_back_and_the_first_stays(self):
        self.take(self.line, khan=1)
        Purchase.objects.update(remaining=0)            # the first one is sold already
        self.take(self.line, khan=1)
        self.take(self.other, khan=4)
        ok, _ = roll_back_receipt(self.fresh())
        self.assertTrue(ok)
        ok, _ = roll_back_receipt(self.fresh())
        self.assertTrue(ok)
        order = self.fresh()
        self.assertEqual(order.items.get().quantity, 1)
        self.assertEqual({i.product_id: i.quantity for i in order.pending_items.all()}, {self.a.pk: 2, self.b.pk: 4})
        self.assertEqual(finance.order_due(order), self.due)
        self.assertFalse(can_roll_back(order)[0])       # sold
        self.take(order.pending_items.get(product=self.a), khan=2)
        self.assertEqual(set(Purchase.objects.filter(product=self.a).values_list("cost_price", flat=True)), {D("9.48")})

    def test_all_the_way_back_opens_the_shipping_again(self):
        self.take(self.line, khan=1)
        self.take(self.line, khan=2)
        roll_back_receipt(self.fresh())
        roll_back_receipt(self.fresh())
        order = self.fresh()
        line = order.pending_items.get(product=self.a)
        self.assertEqual((line.quantity, line.shipping_share, line.shipping_units), (3, D("10.00"), None))
        self.assertEqual(finance.order_due(order), self.due)
        self.take(line, khan=3)                 # and it can be received again

    def test_a_finished_order_goes_back_to_waiting(self):
        self.take(self.line, khan=3)
        self.take(self.other, khan=4)
        roll_back_receipt(self.fresh())
        order = self.fresh()
        self.assertEqual((order.status, order.received_at), ("pending_receipt", None))
        self.assertEqual(order.pending_items.get().quantity, 4)

    def test_a_part_moved_to_the_other_shop_keeps_its_delivery(self):
        from .services.store_stock import move_units
        self.take(self.other, khan=1)
        self.take(self.other, khan=2)
        move_units(self.b, 2, self.khan, self.scentory)
        self.assertEqual(sorted(Purchase.objects.values_list("delivery", "quantity")), [(1, 1), (2, 1), (2, 1)])
        self.assertIn("moved to the other shop", can_roll_back(self.fresh())[1])


class EditOrderTests(PartsMixin, TestCase):
    def test_iva_and_shipping_are_fixed_once_part_is_in(self):
        self.take(self.line, khan=1)
        self.assertContains(self.client.get(reverse("inbound_pending_edit", args=[self.order.pk])), "part of it has arrived")
        self.edit(shipping="99", **{"lines-0-shipping_share": "99"})
        order = self.fresh()
        self.assertEqual((order.shipping, order.iva_rate), (D("10.00"), D("23.00")))
        self.assertEqual(finance.order_due(order), self.due)

    def test_more_arrived_than_ordered(self):
        self.take(self.line, khan=2)
        self.edit(**{"lines-0-quantity": 3})
        self.take(self.line, khan=3)
        self.assertEqual(self.a.total_stock(), 5)

    def test_taking_the_last_lines_off_finishes_the_order(self):
        self.take(self.line, khan=3)
        self.edit(**{"lines-0-DELETE": "on"})
        order = self.fresh()
        self.assertEqual((order.status, order.total_amount, order.shipping), ("received", D("28.44"), D("10.00")))

    def test_an_order_partly_in_is_not_cancelled(self):
        self.take(self.line, khan=1)
        self.client.post(self.url, {"action": "cancel"})
        self.assertTrue(InboundOrder.objects.filter(pk=self.order.pk).exists())

    def test_the_record_keeps_the_days_the_goods_came(self):
        self.take(self.line, khan=1)
        InboundOrder.objects.update(created_at=timezone.now() - timedelta(days=20))
        order = self.fresh()
        batch = order.items.get()
        self.client.post(reverse("inbound_order_edit", args=[order.pk]), {
            "recorded_at": timezone.localtime(order.created_at).strftime("%Y-%m-%dT%H:%M"),
            "supplier": self.supplier.pk, "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 1, "lines-MIN_NUM_FORMS": 0,
            "lines-MAX_NUM_FORMS": 1000, "lines-0-id": batch.pk, "lines-0-quantity": 1, "lines-0-cost_price": "9.00"})
        batch.refresh_from_db()
        self.assertEqual(batch.cost_price, D("9.00"))
        self.assertEqual(timezone.localtime(batch.date).date(), self.today)
        self.assertEqual(self.fresh().total_amount, self.due - D("0.48"))       # what is still coming counts


class PagesTests(PartsMixin, TestCase):
    def test_the_card_shows_how_much_is_in(self):
        self.take(self.other, khan=3)
        page = self.client.get(reverse("inbound"))
        self.assertContains(page, "3 of 7 units in")
        self.assertContains(page, self.url)

    def test_the_receive_page_asks_only_for_units(self):
        self.take(self.other, khan=3)
        page = self.client.get(self.url)
        self.assertContains(page, f'name="now-{self.line.pk}-{self.scentory.pk}"')
        self.assertContains(page, "Delivery 1")
        self.assertNotContains(page, "cost_price")

    def test_one_shop_needs_no_split(self):
        Store.objects.filter(pk=self.scentory.pk).update(is_active=False)
        page = self.client.get(self.url)
        self.assertContains(page, f'name="now-{self.line.pk}-{self.khan.pk}"')
        self.assertNotContains(page, 'data-into="')

    def test_purchases_by_day_shows_only_that_days_part(self):
        self.take(self.line, khan=1)
        Purchase.objects.update(date=timezone.now() - timedelta(days=3))
        self.take(self.other, khan=2)
        day = self.today.isoformat()
        show = {"view": "purchases", "start_date": day, "end_date": day}
        group = self.client.get(reverse("sales_records"), show).context["purchases"][0]
        self.assertEqual((group["qty"], group["coming"], group["rollback_units"]), (2, 4, 2))
        ordered = self.client.get(reverse("sales_records"), {**show, "pdate": "paid"})
        group = ordered.context["purchases"][0]
        self.assertEqual((group["qty"], group["cost"], len(group["received_days"])), (7, self.due, 2))
        self.assertContains(ordered, "Still to come")

    def test_the_supplier_page_and_the_pdf(self):
        self.take(self.other, khan=3)
        self.assertContains(self.client.get(reverse("supplier_detail", args=[self.supplier.pk])), "partly received")
        self.assertEqual(self.client.get(reverse("inbound_order_pdf", args=[self.order.pk])).status_code, 200)

    def test_a_manager_sees_no_payment(self):
        manager = get_user_model().objects.create_user("parts_mgr", password="pw")
        manager.groups.add(Group.objects.get_or_create(name="Managers")[0])
        self.client.force_login(manager)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertNotContains(self.client.get(reverse("inbound_pending_edit", args=[self.order.pk])), 'class="rcv-pay"')
        self.assertFalse(SupplierPayment.objects.exists())
