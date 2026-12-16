"""One look on every staff page (2026-12-16): colours come from the tokens in app.css,
text is never under .85rem, and there are three kinds of button. A page that brings its
own fails here - add the token or the shared class instead. See docs/UI_COMPONENTS.md."""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

TEMPLATES = Path(settings.BASE_DIR) / "stock" / "templates" / "stock"
# What customers see has its own theme.
CUSTOMER = ("wholesale_", "_wholesale_", "portal_", "catalog.html")
# Chart series and WhatsApp green: chosen for telling series apart, not part of the theme.
OWN_COLOURS = {
    "base.html": {"#3ba6f1", "#10b981", "#f59e0b", "#7c3aed", "#78716c"},
    "dashboard.html": {"#3ba6f1", "#3398e1", "#78716c", "#e8e6e5", "#f0eeed"},
    "sales_records.html": {"#3ba6f1", "#10b981", "#f59e0b"},
    "finance_base.html": {"#1677bd", "#6a4ce2", "#eb6834"},
    "daily_summary.html": {"#8bbbde"},
    "stock_transfers.html": {"#44403c"},
    "_stock_ledger.html": {"#16a34a"},
    "customer_detail.html": {"#128c4a"},
    "sale_order_detail.html": {"#333", "#444"},          # the 48mm receipt
}
BUTTONS = {"btn-primary", "btn-outline-secondary", "btn-outline-danger", "btn-outline-light", "btn-danger"}


def staff_templates():
    for path in sorted(TEMPLATES.rglob("*.html")):
        if not path.name.startswith(CUSTOMER):
            yield path.name, path.read_text(encoding="utf-8")


class OneLookTests(SimpleTestCase):
    def test_colours_come_from_the_tokens(self):
        found = []
        for name, text in staff_templates():
            used = {c.lower() for c in re.findall(r"(?<!&)#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b(?=[;\s\"'}),])", text)}
            extra = used - {"#fff", "#000"} - OWN_COLOURS.get(name, set())
            if extra:
                found.append((name, sorted(extra)))
        self.assertEqual(found, [])

    def test_no_text_is_too_small_to_read(self):
        css = (Path(settings.BASE_DIR) / "stock" / "static" / "css" / "app.css").read_text(encoding="utf-8")
        found = [(name, size) for name, text in [*staff_templates(), ("app.css", css)]
                 for size in re.findall(r"font-size:\s*(0?\.\d+)rem", text) if float(size) < .85]
        self.assertEqual(found, [])

    def test_there_are_three_kinds_of_button(self):
        found = [(name, kind) for name, text in staff_templates()
                 for kind in re.findall(r"\bbtn-(?:outline-)?(?:primary|secondary|success|danger|warning|info|dark|light)\b", text)
                 if kind not in BUTTONS]
        self.assertEqual(found, [])

    def test_money_is_written_by_the_shared_filter(self):
        # ``|eur`` puts the sign and the thousands right; whole euros keep ``floatformat:"0g"``.
        found = [(name, amount) for name, text in staff_templates()
                 for amount in re.findall(r"(?:€|&euro;|\bEUR) ?\{\{[^}]*\}\}", text)
                 if '"0g"' not in amount and name != "sale_order_detail.html"]
        self.assertEqual(found, [])
