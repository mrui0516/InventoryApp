"""Whose installation it is comes from Settings, not from the code (2026-12-16)."""
import re
from io import BytesIO
from pathlib import Path
from tempfile import mkdtemp

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from stock.models import BusinessSettings, PrintProfile, Store
from stock.models.core import forget_current


def png():
    out = BytesIO()
    Image.new("RGB", (40, 40), "navy").save(out, "PNG")
    return SimpleUploadedFile("mark.png", out.getvalue(), "image/png")


@override_settings(MEDIA_ROOT=mkdtemp())
class CompanyTests(TestCase):
    def setUp(self):
        self.addCleanup(forget_current)
        Store.objects.update(is_default=False)
        self.store = Store.objects.create(name="Loja Um", code="UM", is_default=True)
        self.client.force_login(get_user_model().objects.create_superuser("company-admin", password="x"))

    def save(self, **data):
        return self.client.post(reverse("business_settings"), {"purchasing_store": self.store.pk, **data}, follow=True)

    def test_the_name_shows_in_the_menu_the_title_and_at_sign_in(self):
        self.assertContains(self.client.get(reverse("home"), follow=True), "Loja <span>Um</span>")   # until it is set
        self.save(company_name="  Aroma   Fino ")
        self.assertEqual(BusinessSettings.get().company_name, "Aroma Fino")
        self.client.logout()
        page = self.client.get(reverse("login"))
        self.assertContains(page, "Aroma <span>Fino</span>")
        self.assertContains(page, "&middot; Aroma Fino</title>")
        self.assertContains(self.client.get(reverse("portal_login")), "Aroma Fino")     # no portal name of its own

    def test_a_logo_goes_up_is_replaced_and_comes_off(self):
        self.assertContains(self.save(company_logo=SimpleUploadedFile("x.png", b"no image")), "must be a JPG, PNG or WebP")
        self.save(company_logo=png())
        first = BusinessSettings.get().company_logo
        self.assertContains(self.client.get(reverse("business_settings")), first.url)
        self.save(company_logo=png())
        second = BusinessSettings.get().company_logo
        self.assertNotEqual(first.name, second.name)
        self.assertFalse(first.storage.exists(first.name))
        self.save(remove_logo="1")
        self.assertFalse(BusinessSettings.get().company_logo)
        self.assertFalse(second.storage.exists(second.name))

    def test_a_new_shop_never_prints_somebody_elses_details(self):
        blank = PrintProfile.get_for_store(self.store)
        self.assertEqual((blank.name, blank.nif, blank.phone, blank.email, blank.payment_info), ("Loja Um", "", "", "", ""))
        PrintProfile.objects.filter(pk=blank.pk).update(nif="123", payment_info="MB WAY 9")
        second = PrintProfile.get_for_store(Store.objects.create(name="Loja Dois", code="DOIS"))
        self.assertEqual((second.name, second.nif, second.payment_info), ("Loja Dois", "123", "MB WAY 9"))

    def test_shop_settings_open_each_shops_own_header(self):
        other = Store.objects.create(name="Loja Dois", code="DOIS")
        page = self.client.get(reverse("print_profile_edit"), {"store": other.pk})
        self.assertEqual(page.context["target_store"], other)

    def test_the_code_names_no_company(self):
        app = Path(settings.BASE_DIR) / "stock"
        names = re.compile(r"khan|scentory|517067226|920303435|45602078635", re.I)
        for path in [*app.rglob("*.py"), *app.rglob("*.html")]:
            place = path.relative_to(app).as_posix()
            # old migrations are history; Shopify is its own module (docs/MODULES.md, step 4)
            if path.name.startswith("test") or place.startswith(("migrations/", "management/")) or "shopify" in place:
                continue
            self.assertIsNone(names.search(path.read_text(encoding="utf-8")), place)
