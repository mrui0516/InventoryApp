"""How a product reads and what it costs on any page: its label, photo, availability and price steps."""
from decimal import Decimal

from .availability import low_stock_below, sample_reserve


def build_product_label(product):
    if not product:
        return 'Unknown product'
    return product.display_name


def get_product_image_url(product):
    if not product:
        return ''

    images_manager = getattr(product, 'images', None)
    if images_manager is None:
        return ''

    for image in images_manager.all():
        image_file = getattr(image, 'image', None)
        if not image_file:
            continue
        try:
            return image_file.url
        except ValueError:
            continue
    return ''


def discount_code(discount):
    """``D25_`` for a discount of 2.50, for the shop to tell two exports apart.
    A code rather than a word, because the customer sees the file name."""
    if not discount:
        return ''
    tenths = discount * 10
    digits = str(int(tenths)) if tenths == int(tenths) else format(tenths.normalize(), 'f').replace('.', '')
    return f'D{digits}_'


# fill, font - light enough to read black text over, and distinct in greyscale
AVAILABILITY_STYLES = {
    'in-stock': ('FFDCFCE7', 'FF166534'),     # light green
    'low-stock': ('FFFEF3C7', 'FF92400E'),    # light yellow
    'incoming': ('FFDBEAFE', 'FF1E40AF'),     # light blue - on order
    'out-stock': ('FFFEE2E2', 'FF991B1B'),    # red
}

# The customer list is written in European Portuguese: it goes to customers in
# Portugal, and a list half in English reads as somebody else's paperwork.
PT_AVAILABILITY = {
    'in-stock': 'Disponível',
    'low-stock': 'Stock reduzido',
    'incoming': 'Brevemente em stock',
    'out-stock': 'Indisponível',
}

# PVP is the recommended retail price shown to customers, which the shop sets
# above its own till price. Held here rather than on each product so it is one
# number to change, not several hundred.
PVP_UPLIFT = Decimal('2.00')


def pvp_price(retail):
    """The price a customer is quoted: the till price plus the PVP uplift."""
    if retail is None:
        return None
    from ..models.core import BusinessSettings
    return (Decimal(retail) + BusinessSettings.current().pvp_uplift).quantize(Decimal('0.01'))


def discounted_wholesale(wholesale, discount):
    """Wholesale less whatever discount this export is being sent with.

    Never negative: a list quoting a price below zero would be worse than
    quoting the full one.
    """
    if wholesale is None:
        return None
    value = Decimal(wholesale) - (discount or Decimal('0'))
    return max(value, Decimal('0')).quantize(Decimal('0.01'))


def sellable_stock(stock_val):
    """What a customer can actually be sold, with the display sample held back."""
    return max(int(stock_val or 0) - sample_reserve(), 0)


def get_catalog_availability_parts(stock_val, on_order=False):
    sellable = sellable_stock(stock_val)
    if sellable >= low_stock_below():
        return 'Available now', 'in-stock'
    if sellable > 0:
        # Still the honest answer even when more is coming: what matters to
        # someone buying today is how many are on the shelf today.
        return 'Low stock', 'low-stock'
    if on_order:
        return 'In stock soon', 'incoming'
    return 'Currently unavailable', 'out-stock'


def _last_net(purchase):
    """The price to start a new stock-in at: as quoted, before IVA and shipping."""
    if purchase is None:
        return None
    return float(purchase.cost_price if purchase.net_cost is None else purchase.net_cost)
