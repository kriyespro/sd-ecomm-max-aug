"""Product page "Materials & care" / "Shipping & returns" tabs used to be
literal hardcoded text in every skin's product.jinja -- identical for every
store and every product, with no way to edit it. Now: a per-product override
(Product.materials_care/shipping_returns) wins, else the store's own default
(StoreProfile.default_materials_care/default_shipping_returns), else each
skin's original generic placeholder."""

from decimal import Decimal

from django.test import TestCase, override_settings

from apps.catalog.models import Product
from apps.cms.models import StoreProfile
from apps.projects.models import Domain, Project


@override_settings(ALLOWED_HOSTS=["*"])
class ProductCareShippingTabsTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(
            name="Acme", feature_flags={"onboarded": True},
        )
        Domain.objects.create(project=self.project, host="acme.test", is_verified=True)
        self.product = Product.objects.create(
            project=self.project, title="Gold Ring", slug="gold-ring",
            price=Decimal("1000"), status="active",
        )

    def _get(self):
        return self.client.get(f"/p/{self.product.slug}/", HTTP_HOST="acme.test")

    def test_falls_back_to_skin_generic_text(self):
        resp = self._get()
        self.assertContains(resp, "Made from responsibly sourced materials")

    def test_store_default_overrides_generic_text(self):
        StoreProfile.objects.create(
            project=self.project,
            default_materials_care="Handle with care, 92.5 silver.",
            default_shipping_returns="Ships in 2 days, 10-day returns.",
        )
        resp = self._get()
        self.assertContains(resp, "Handle with care, 92.5 silver.")
        self.assertContains(resp, "Ships in 2 days, 10-day returns.")
        self.assertNotContains(resp, "Made from responsibly sourced materials")

    def test_product_override_wins_over_store_default(self):
        StoreProfile.objects.create(
            project=self.project, default_materials_care="Store default care text.",
        )
        self.product.materials_care = "Hand-wash only, this exact piece."
        self.product.save(update_fields=["materials_care"])
        resp = self._get()
        self.assertContains(resp, "Hand-wash only, this exact piece.")
        self.assertNotContains(resp, "Store default care text.")
