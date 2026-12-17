"""Dialogs (2026-12-17): one line dialog for Sell and Correct order, one set of phone rules
in app.css, scans kept out of open fields, and carts that survive a refresh or a refusal.
The layout itself is measured in a browser; these tests keep the pieces wired together."""
import json
import re
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from stock.models import SaleOrder
from stock.test_sell_locks import SaleFixture

TEMPLATES = Path(settings.BASE_DIR) / "stock" / "templates" / "stock"
STATIC = Path(settings.BASE_DIR) / "stock" / "static"
ENTRY_PAGES = ("outbound.html", "sale_order_correction_form.html", "inbound.html")


def read(name):
    return (TEMPLATES / name).read_text(encoding="utf-8")


class DialogStructureTests(SimpleTestCase):
    def test_every_dialog_scrolls_inside_itself(self):
        # Without it a tall dialog pushes its buttons off a phone's screen.
        found = [(path.name, tag) for path in sorted(TEMPLATES.rglob("*.html"))
                 for tag in re.findall(r'class="(modal-dialog[^"]*)"', path.read_text(encoding="utf-8"))
                 if "modal-dialog-scrollable" not in tag]
        self.assertEqual(found, [])

    def test_the_phone_rules_are_only_in_app_css(self):
        own = [path.name for path in sorted(TEMPLATES.rglob("*.html"))
               if re.search(r"^\s*\.modal(-dialog|-content|-footer|-body|-header)?\s*\{", path.read_text(encoding="utf-8"), re.M)]
        self.assertEqual(own, [])
        self.assertIn("--vv-h", (STATIC / "css" / "app.css").read_text(encoding="utf-8"))
        self.assertIn("--vv-h", read("base.html"))

    def test_sell_and_correct_order_share_one_line_dialog(self):
        for name in ENTRY_PAGES[:2]:
            self.assertIn("{% include 'stock/_line_modal.html' %}", read(name))
            self.assertNotIn('id="lineItemModal"', read(name))

    def test_every_entry_page_guards_against_stray_scans(self):
        for name in ENTRY_PAGES:
            self.assertIn("js/entry.js", read(name))
            self.assertIn("scanGuard(", read(name))


class KeptCartTests(SaleFixture, TestCase):
    """What the page is told decides whether a cart already sent comes back."""
    def setUp(self):
        self.make_fixture("dialogs")

    def test_a_refused_sale_says_so_to_the_kept_cart(self):
        page = self.client.post(reverse("outbound"), {
            "items_json": json.dumps([{"barcode": self.product.barcode, "qty": 1, "price": "10.00"}]),
            "payments_json": json.dumps([{"method": "cash", "amount": "1.00"}])})
        self.assertContains(page, "const refused = true;")
        self.assertFalse(SaleOrder.objects.exists())

    def test_after_a_recorded_sale_the_cart_does_not_come_back(self):
        self.assertRedirects(self.sell(), reverse("outbound"), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("outbound")), "const refused = false;")

    def test_the_cart_belongs_to_the_person_and_the_shop(self):
        self.assertContains(self.client.get(reverse("outbound")), f"'sell:{self.admin.pk}:{self.store.pk}:'")

    def test_a_refused_stock_in_says_so_too(self):
        page = self.client.post(reverse("inbound"), {"items_json": json.dumps([
            {"barcode": self.product.barcode, "qty": 1, "cost_price": str(Decimal("4"))}])})
        self.assertContains(page, "mine.read(true)")
        self.assertContains(self.client.get(reverse("inbound")), "mine.read(false)")
