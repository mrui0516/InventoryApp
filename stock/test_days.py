"""on_days() picks the same rows as ``__date`` filters, at the day's edges too."""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from .models import Category, Product, Sale
from .services.days import day_start, on_days


class OnDaysTests(TestCase):
    def setUp(self):
        cat = Category.objects.create(name="Perfumes")
        self.product = Product.objects.create(name="Oud", brand="B", barcode="9960000000001", category=cat)

    def sale_at(self, local):
        sale = Sale.objects.create(product=self.product, quantity=1, unit_price=Decimal("10"))
        Sale.objects.filter(pk=sale.pk).update(date=timezone.make_aware(local))
        return sale.pk

    def test_same_rows_as_date_lookups_at_the_edges(self):
        # 2026-03-29: Lisbon moves the clock from 01:00 to 02:00; 2026-10-25 back.
        moments = [datetime(2026, 3, 28, 23, 59, 59), datetime(2026, 3, 29, 0, 0), datetime(2026, 3, 29, 23, 59, 59),
                   datetime(2026, 3, 30, 0, 0), datetime(2026, 10, 25, 0, 30), datetime(2026, 10, 25, 23, 30),
                   datetime(2026, 10, 26, 0, 0, 0, 1)]
        for moment in moments:
            self.sale_at(moment)
        for first, last in ((date(2026, 3, 29), date(2026, 3, 29)), (date(2026, 3, 28), date(2026, 3, 30)),
                            (date(2026, 10, 25), date(2026, 10, 25)), (date(2026, 10, 26), None), (None, date(2026, 3, 28))):
            old = Sale.objects.all()
            if first:
                old = old.filter(date__date__gte=first)
            if last:
                old = old.filter(date__date__lte=last)
            new = Sale.objects.filter(**on_days("date", first, last))
            self.assertEqual(set(new.values_list("id", flat=True)), set(old.values_list("id", flat=True)), (first, last))
            self.assertTrue(old.exists())

    def test_day_start_is_local_midnight(self):
        start = day_start(date(2026, 7, 1))
        self.assertEqual(timezone.localtime(start).replace(tzinfo=None), datetime(2026, 7, 1))
        utc = dt_timezone.utc
        span = day_start(date(2026, 3, 30)).astimezone(utc) - day_start(date(2026, 3, 29)).astimezone(utc)
        self.assertEqual(span, timedelta(hours=23))                     # the day the clock goes forward
