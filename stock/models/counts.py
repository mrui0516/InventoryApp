"""Counting: a stocktake of one shop's shelf, and the cash in its till."""
from django.conf import settings
from django.db import models


class StockCount(models.Model):
    OPEN, APPLIED, CANCELLED = 'open', 'applied', 'cancelled'
    STATUS_CHOICES = [(OPEN, 'Counting'), (APPLIED, 'Applied'), (CANCELLED, 'Cancelled')]

    store = models.ForeignKey('Store', on_delete=models.CASCADE, related_name='stock_counts')
    # What is being counted; both empty: the whole shop.
    category = models.ForeignKey('Category', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    brand = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='+')
    closed_at = models.DateTimeField(null=True, blank=True)
    # What applying it changed, at cost (both positive).
    missing_units = models.PositiveIntegerField(default=0)
    missing_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    extra_units = models.PositiveIntegerField(default=0)
    extra_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'Stocktake #{self.pk} - {self.store}'

    @property
    def scope(self):
        return ', '.join(x for x in (self.category.name if self.category_id else '', self.brand) if x) or 'Whole shop'


class StockCountLine(models.Model):
    count = models.ForeignKey(StockCount, on_delete=models.CASCADE, related_name='lines')
    product = models.ForeignKey('Product', on_delete=models.CASCADE, related_name='+')
    counted = models.PositiveIntegerField()
    # What the system held when the product was counted: a sale made later in
    # the day moves both, so only the difference is ever applied.
    expected = models.IntegerField()
    counted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['count', 'product'], name='one_line_per_counted_product')]

    @property
    def diff(self):
        return self.counted - self.expected


class CashCount(models.Model):
    """The till of a shop, counted once a day (services/cash_count.py)."""
    store = models.ForeignKey('Store', on_delete=models.CASCADE, related_name='cash_counts')
    day = models.DateField()
    counted_at = models.DateTimeField()
    opening = models.DecimalField(max_digits=10, decimal_places=2)          # what the last count left there
    sales = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    refunds = models.DecimalField(max_digits=10, decimal_places=2, default=0)          # zero or negative
    iou = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    paid_out = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    paid_note = models.CharField(max_length=120, blank=True)
    counted = models.DecimalField(max_digits=10, decimal_places=2)
    # Counted again the same day: the first number stays visible to managers.
    first_counted = models.DecimalField(max_digits=10, decimal_places=2)
    left = models.DecimalField(max_digits=10, decimal_places=2)             # stays in the till
    note = models.CharField(max_length=200, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='+')

    class Meta:
        ordering = ['-day', 'store']
        constraints = [models.UniqueConstraint(fields=['store', 'day'], name='one_cash_count_a_day')]

    def __str__(self):
        return f'{self.store} {self.day}'

    @property
    def expected(self):
        return self.opening + self.sales + self.refunds + self.iou - self.paid_out

    @property
    def difference(self):
        return self.counted - self.expected

    @property
    def banked(self):
        return self.counted - self.left
