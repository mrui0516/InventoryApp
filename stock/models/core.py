# stock/models/core.py
"""Cross-cutting configuration models used across every domain."""
from django.conf import settings
from decimal import Decimal

from django.core.signals import request_started
from django.db import models


class Store(models.Model):
    """A physical shop. Each has its own stock (batches carry the store), and
    its own sales, employees, AR and reporting; suppliers are shared."""
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, unique=True)
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    # One opened bottle of every product stands on the counter as the sample
    # (decants are poured from it). While the shop has a product, one of its
    # bottles is that sample, so a full-price sale may take only the rest.
    keeps_samples = models.BooleanField(default=False)
    # What this shop's card terminal keeps of every card payment. Each order
    # stores its own fee when it is made, so a new rate never rewrites the past.
    card_fee_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('1.00'),
                                       verbose_name='Card fee (%)')
    created_at = models.DateTimeField(auto_now_add=True)

    # Which categories this store actually sells. Khan Perfume carries perfume
    # and phone accessories; Scentory is perfume only, and its staff should not
    # be wading through phone cases at the till. Left empty the store sells
    # everything, so adding a category later is a tick box, not a code change.
    sellable_categories = models.ManyToManyField(
        'Category', blank=True, related_name='stores')

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    def sells_everything(self):
        return not self.sellable_categories.exists()

    @classmethod
    def get_default(cls):
        return cls.objects.filter(is_default=True).first() or cls.objects.order_by('id').first()


class StoreProfile(models.Model):
    """Each user's home store. Employees are locked to it; managers/admins can
    switch the active store (and view all stores)."""
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='store_profile',
    )
    store = models.ForeignKey(
        Store, on_delete=models.SET_NULL, null=True, blank=True, related_name='staff',
    )

    def __str__(self):
        return f"{self.user} @ {self.store or 'no store'}"


# What the shop tells a customer about paying, printed at the foot of a quote.
# It lives on the print profile rather than in this file so a changed phone
# number or IBAN is an edit on the Print Header page, not a deploy. Written
# without emoji on purpose: the PDF's standard fonts have no glyphs for them,
# so they would print as blanks or boxes - what is typed here is what prints.
DEFAULT_PAYMENT_INFO = """Relativamente ao pagamento, pode escolher uma das seguintes opções:

MB WAY
Número: 920303435

Transferência bancária
IBAN: PT50 0033 0000 45602078635 05
Titular: RUI MAO

Revolut
Número: 920303435
ou
Revolut: https://revolut.me/rm0516

Após efetuar o pagamento, agradecemos que nos envie o comprovativo para podermos confirmar e dar seguimento à preparação da encomenda."""


class PrintProfile(models.Model):
    store = models.OneToOneField(
        Store, on_delete=models.CASCADE, null=True, blank=True, related_name='print_profile',
    )
    name = models.CharField(max_length=120, default='KHAN PERFUME')
    nif = models.CharField(max_length=32, blank=True, default='517067226')
    phone = models.CharField(max_length=40, blank=True, default='(+351) 920 106 263')
    address = models.CharField(max_length=255, blank=True, default='CENTRO BABILONIA LOJA 90A, AMADORA, 2700-337')
    email = models.EmailField(blank=True, default='SADIWALIKHAN@YAHOO.COM')
    footer_note = models.CharField(max_length=160, blank=True, default='Thank you for your purchase.')
    payment_info = models.TextField(blank=True, default=DEFAULT_PAYMENT_INFO,
                                    verbose_name='Payment instructions')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Print profile'
        verbose_name_plural = 'Print profiles'

    def __str__(self):
        return f"{self.name} ({self.store.name})" if self.store_id else (self.name or 'Print profile')

    @classmethod
    def get_for_store(cls, store):
        """Return the print header for a store, creating one seeded from the
        default store's profile (or model defaults) the first time."""
        if store is None:
            store = Store.get_default()
        if store is None:
            # No stores exist yet — fall back to a legacy singleton.
            profile, _ = cls.objects.get_or_create(store__isnull=True, defaults={})
            return profile

        profile = cls.objects.filter(store=store).first()
        if profile:
            return profile

        default_store = Store.get_default()
        base = cls.objects.filter(store=default_store).first() if default_store and default_store != store else None
        if base:
            return cls.objects.create(
                store=store, name=store.name or base.name, nif=base.nif, phone=base.phone,
                address=base.address, email=base.email, footer_note=base.footer_note,
            )
        return cls.objects.create(store=store, name=store.name or 'KHAN PERFUME')

    @classmethod
    def get_solo(cls):
        """Backward-compatible accessor → the default store's print header."""
        return cls.get_for_store(Store.get_default())


class BusinessSettings(models.Model):
    """Business-wide settings that are not per store - one row.

    ``card_fee_pct``: the card fee for an order without a shop; each shop has
    its own (``Store.card_fee_pct``).
    """
    card_fee_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('1.00'),
                                       verbose_name='Card fee (%)')
    # What a shop charges the other per unit on top of cost when goods move
    # between them. Each transfer line keeps the markup it was made with.
    transfer_markup = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('3.00'),
                                          verbose_name='Transfer markup (€ per unit)')
    # Inbound orders from before this day never count as owed to a supplier:
    # there is no record of what was paid for them.
    payables_from = models.DateField(null=True, blank=True)
    # The shop that pays the suppliers; the other shops pay it their share.
    purchasing_store = models.ForeignKey(Store, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    # The shop that takes the wholesale catalogue's orders: their Pedido drafts
    # are its own, and customers see its phone. Empty: the default shop.
    wholesale_store = models.ForeignKey(Store, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    # What customers read at the top of the catalogue and its login page.
    portal_name = models.CharField(max_length=60, default='Scentory B2B')
    # € per unit on top of cost for that share. Each payment keeps its own.
    purchase_share_markup = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'),
                                                verbose_name='Purchase share markup (€ per unit)')

    # Settings -> Rules (services/rules.py). The defaults are what was in the code.
    wholesale_minimum = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('150.00'))
    wholesale_free_shipping = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('300.00'))
    wholesale_shipping_fee = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('5.00'))
    wholesale_tier1_from = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('500.00'))
    wholesale_tier1_off = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('1.00'))
    wholesale_tier2_from = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1000.00'))
    wholesale_tier2_off = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('2.00'))
    discount_min_ml = models.PositiveIntegerField(default=60)
    discount_max_ml = models.PositiveIntegerField(default=120)
    supplier_term_days = models.PositiveIntegerField(default=30)
    iva_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('23.00'))
    pedido_valid_days = models.PositiveIntegerField(default=7)
    catalog_low_stock_below = models.PositiveIntegerField(default=3)
    low_stock_alert_below = models.PositiveIntegerField(default=5)
    samples_per_shop = models.PositiveIntegerField(default=1)
    # Reorder (services/reorder.py): a purchase lasts this long, and how long a
    # supplier takes while none of its orders has been timed.
    reorder_cover_days = models.PositiveIntegerField(default=30)
    reorder_lead_days = models.PositiveIntegerField(default=7)
    wholesale_markup = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('10.00'))
    retail_markup = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('12.00'))
    pvp_uplift = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('2.00'))
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return 'Business settings'

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def current(cls):
        """The row, read once per request: a rule is asked for inside loops."""
        global _current
        if _current is None:
            _current = cls.get()
        return _current

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        forget_current()


_current = None


def forget_current(**kwargs):
    global _current
    _current = None


request_started.connect(forget_current, dispatch_uid='business_settings_current')
