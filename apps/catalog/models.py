"""Catalog: brands, product types, attributes, products, images, variants.

All top-level entities are project-scoped (project.md section 7). Child rows
(images, variants, attribute values) reach the project through their parent.
"""

import re
import secrets
from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.utils.text import slugify

from apps.core.html import sanitize_html
from apps.core.models import SeoFieldsModel, TenantScopedModel, TimeStampedModel
from apps.core.youtube import extract_youtube_id

MONEY = dict(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0"))])


class ProductKind(models.TextChoices):
    SIMPLE = "simple", "Simple"
    VARIABLE = "variable", "Variable"
    DIGITAL = "digital", "Digital"
    SERVICE = "service", "Service"


class ProductStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    ACTIVE = "active", "Active"
    ARCHIVED = "archived", "Archived"


def _unique_slug(model, project, value, *, instance_pk=None, field="slug"):
    base = slugify(value)[:150] or "item"
    slug = base
    i = 2
    qs = model.objects.filter(project=project)
    if instance_pk:
        qs = qs.exclude(pk=instance_pk)
    while qs.filter(**{field: slug}).exists():
        slug = f"{base}-{i}"
        i += 1
    return slug


def _unique_sku(scope_qs, seed, *, instance_pk=None):
    """Auto SKU: initials of the seed text + a short random tail, unique within
    ``scope_qs`` (project- or product-scoped)."""
    words = [w for w in re.split(r"[-\s]+", slugify(seed)) if w]
    prefix = ("".join(w[0] for w in words)[:5] or "SKU").upper()
    qs = scope_qs.exclude(pk=instance_pk) if instance_pk else scope_qs
    for _ in range(25):
        candidate = f"{prefix}-{secrets.token_hex(3).upper()}"
        if not qs.filter(sku=candidate).exists():
            return candidate
    return f"{prefix}-{secrets.token_hex(6).upper()}"


class Brand(TenantScopedModel):
    name = models.CharField(max_length=140)
    slug = models.SlugField(max_length=160, blank=True)
    logo = models.ImageField(upload_to="brands/", blank=True, null=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["project", "slug"], name="uniq_brand_project_slug")
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        from apps.media.services import shrink_image_field

        if not self.slug:
            self.slug = _unique_slug(Brand, self.project, self.name, instance_pk=self.pk)
        shrink_image_field(self.logo, target_kb=40, max_edge=512)
        super().save(*args, **kwargs)


class ProductType(TenantScopedModel):
    """Groups the attribute set a product exposes."""

    name = models.CharField(max_length=140)
    slug = models.SlugField(max_length=160, blank=True)
    kind = models.CharField(max_length=20, choices=ProductKind.choices, default=ProductKind.SIMPLE)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["project", "slug"], name="uniq_producttype_project_slug")
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(ProductType, self.project, self.name, instance_pk=self.pk)
        super().save(*args, **kwargs)


class Attribute(TenantScopedModel):
    name = models.CharField(max_length=140)
    slug = models.SlugField(max_length=160, blank=True)
    is_variant = models.BooleanField(
        default=False, help_text="Used to build product variants (e.g. Size, Color)."
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["project", "slug"], name="uniq_attribute_project_slug")
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Attribute, self.project, self.name, instance_pk=self.pk)
        super().save(*args, **kwargs)


class AttributeValue(TimeStampedModel):
    attribute = models.ForeignKey(Attribute, on_delete=models.CASCADE, related_name="values")
    value = models.CharField(max_length=140)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["attribute__name", "order", "value"]
        constraints = [
            models.UniqueConstraint(fields=["attribute", "value"], name="uniq_attributevalue")
        ]

    def __str__(self):
        return f"{self.attribute.name}: {self.value}"


class Tag(TenantScopedModel):
    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=90, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["project", "slug"], name="uniq_tag_project_slug")
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Tag, self.project, self.name, instance_pk=self.pk)
        super().save(*args, **kwargs)


class Product(TenantScopedModel, SeoFieldsModel):
    kind = models.CharField(max_length=20, choices=ProductKind.choices, default=ProductKind.SIMPLE)
    # Off by default: a Size/Colour variant's "stock" number is otherwise just
    # display text, never enforced (apps.catalog.variants.apply_size_color).
    # Turning this on makes each combo's stock a real InventoryItem, checked
    # and reserved like any other tracked product. See apply_size_color's
    # docstring for exactly what flipping it does/undoes.
    track_variant_stock = models.BooleanField(
        default=False,
        help_text="Enforce stock limits for this product's Size/Colour variants.",
    )
    type = models.ForeignKey(
        ProductType, on_delete=models.SET_NULL, null=True, blank=True, related_name="products"
    )
    brand = models.ForeignKey(
        Brand, on_delete=models.SET_NULL, null=True, blank=True, related_name="products"
    )
    category = models.ForeignKey(
        "categories.Category",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="products",
    )

    title = models.CharField(max_length=220)
    slug = models.SlugField(max_length=240, blank=True)
    sku = models.CharField(max_length=64, blank=True)
    short_description = models.CharField(max_length=320, blank=True)
    description = models.TextField(blank=True)

    price = models.DecimalField(default=Decimal("0"), **MONEY)
    sale_price = models.DecimalField(null=True, blank=True, **MONEY)
    cost_price = models.DecimalField(null=True, blank=True, **MONEY)

    tax_class = models.CharField(max_length=60, blank=True)
    barcode = models.CharField(max_length=64, blank=True)
    hsn_sac = models.CharField(max_length=20, blank=True)

    weight = models.DecimalField(max_digits=8, decimal_places=3, null=True, blank=True)
    length = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    width = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    height = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)

    status = models.CharField(
        max_length=20, choices=ProductStatus.choices, default=ProductStatus.DRAFT, db_index=True
    )
    is_featured = models.BooleanField(default=False)
    is_new_arrival = models.BooleanField(default=False)
    is_bestseller = models.BooleanField(default=False)
    search_indexed = models.BooleanField(default=True)

    # Cached review aggregate, refreshed by apps.reviews.services.
    rating_avg = models.DecimalField(max_digits=3, decimal_places=2, default=Decimal("0"))
    rating_count = models.PositiveIntegerField(default=0)

    # Trash: set on "delete". The product is forced to ``archived`` status so
    # the storefront hides it; a purge task hard-deletes it after 30 days, or an
    # owner/manager restores it (status goes back to ``trashed_from_status``).
    trashed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    trashed_from_status = models.CharField(max_length=20, blank=True)

    tags = models.ManyToManyField(Tag, blank=True, related_name="products")
    attribute_values = models.ManyToManyField(AttributeValue, blank=True, related_name="products")
    related_products = models.ManyToManyField("self", symmetrical=False, blank=True, related_name="related_to")
    cross_sell = models.ManyToManyField("self", symmetrical=False, blank=True, related_name="cross_sold_by")
    upsell = models.ManyToManyField("self", symmetrical=False, blank=True, related_name="upsold_by")

    video_url = models.URLField(
        max_length=300, blank=True, default="",
        help_text="YouTube link — shown as a video on the product page.",
    )
    video_youtube_id = models.CharField(max_length=20, blank=True, editable=False)

    # Product-page accordion overrides. Blank = fall back to the store's own
    # default (StoreProfile.default_materials_care/default_shipping_returns),
    # then to the skin's generic placeholder text. See apps.shopfront's skin
    # product.jinja templates.
    materials_care = models.TextField(
        blank=True, default="",
        help_text="Shown in the \"Materials & care\" tab on this product's page. "
                  "Blank uses your store-wide default (Store profile).",
    )
    shipping_returns = models.TextField(
        blank=True, default="",
        help_text="Shown in the \"Shipping & returns\" tab on this product's page. "
                  "Blank uses your store-wide default (Store profile).",
    )

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["project", "slug"], name="uniq_product_project_slug")
        ]
        indexes = [
            models.Index(fields=["project", "status"]),
            models.Index(fields=["project", "sku"]),
            # storefront product feed (home / shop default sort)
            models.Index(fields=["project", "status", "search_indexed", "-created_at"],
                         name="catalog_prod_feed_idx"),
            # category-filtered storefront listing
            models.Index(fields=["project", "category", "status"],
                         name="catalog_prod_cat_idx"),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Product, self.project, self.title, instance_pk=self.pk)
        if not self.sku:
            self.sku = _unique_sku(
                Product.objects.filter(project=self.project), self.title, instance_pk=self.pk
            )
        self.description = sanitize_html(self.description)
        self.video_youtube_id = extract_youtube_id(self.video_url)
        super().save(*args, **kwargs)

    @property
    def current_price(self):
        if self.sale_price is not None and self.sale_price < self.price:
            return self.sale_price
        return self.price

    @property
    def on_sale(self):
        return self.sale_price is not None and self.sale_price < self.price


class ProductImage(TimeStampedModel):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="images")
    # ``image`` is the served file. On upload it holds the raw original; a
    # background task (apps.catalog.tasks) rewrites it to an optimised WebP,
    # keeps the untouched upload in ``original`` and fills the fields below.
    image = models.ImageField(upload_to="products/")
    original = models.ImageField(upload_to="products/originals/", blank=True)
    alt = models.CharField(max_length=200, blank=True)
    order = models.PositiveIntegerField(default=0)
    is_primary = models.BooleanField(default=False)

    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    bytes = models.PositiveIntegerField(default=0)
    # {"512": "/media/products/r/foo_512.webp", "1024": ...} — responsive set.
    renditions = models.JSONField(default=dict, blank=True)
    optimized_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-is_primary", "order", "id"]

    def __str__(self):
        return f"Image<{self.product_id}>"

    @property
    def is_optimized(self):
        return self.optimized_at is not None

    @property
    def image_is_webp(self):
        return bool(self.image) and self.image.name.lower().endswith(".webp")

    @property
    def kept_original(self):
        """Optimised pass ran but left the file alone — it was already small."""
        return self.is_optimized and not self.image_is_webp

    @property
    def srcset(self):
        """``srcset`` attribute value built from ``renditions`` plus the full
        image. Empty string when nothing has been generated yet."""
        if not self.renditions or not self.image:
            return ""
        parts = [
            f"{url} {w}w"
            for w, url in sorted(self.renditions.items(), key=lambda kv: int(kv[0]))
        ]
        if self.width:
            parts.append(f"{self.image.url} {self.width}w")
        return ", ".join(parts)


class Variant(TimeStampedModel):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="variants")
    name = models.CharField(max_length=200, blank=True)
    sku = models.CharField(max_length=64, blank=True)
    price = models.DecimalField(null=True, blank=True, **MONEY)
    sale_price = models.DecimalField(null=True, blank=True, **MONEY)
    cost_price = models.DecimalField(null=True, blank=True, **MONEY)
    # Placeholder stock. Real inventory (reserved/available/movements) is the
    # inventory app in Phase 4, which will supersede this field.
    stock = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    attribute_values = models.ManyToManyField(AttributeValue, blank=True, related_name="variants")
    # Optional — a Size/Colour combo's own photo (e.g. each colour shot
    # separately). Blank = storefront falls back to the product's own gallery.
    image = models.ImageField(upload_to="variants/", blank=True, null=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.name or f"Variant<{self.product_id}>"

    def save(self, *args, **kwargs):
        from apps.media.services import shrink_image_field

        shrink_image_field(self.image, target_kb=60, max_edge=800)
        if not self.sku and self.product_id:
            parent = self.product.sku or _unique_sku(
                Product.objects.filter(project=self.product.project), self.product.title
            )
            n = (
                Variant.objects.filter(product_id=self.product_id)
                .exclude(pk=self.pk)
                .count()
                + 1
            )
            self.sku = f"{parent}-{n}"
        super().save(*args, **kwargs)

    @property
    def effective_price(self):
        base = self.price if self.price is not None else self.product.price
        if self.sale_price is not None and self.sale_price < base:
            return self.sale_price
        return base


class VariantImage(TimeStampedModel):
    """One Size/Colour combo's own photo gallery — a combo can carry several
    shots (front/back/detail), same idea as ``ProductImage`` but scoped to a
    single ``Variant``. ``Variant.image`` is kept as a denormalised "cover"
    (always the primary gallery shot) so the storefront swap picker and any
    existing reader of that field keep working unchanged."""

    variant = models.ForeignKey(Variant, on_delete=models.CASCADE, related_name="images")
    # Re-encoded to a compact WebP by a background task (apps.catalog.tasks),
    # same pattern as ProductImage -- was a synchronous shrink_image_field()
    # call in save() that ran a full Pillow decode/encode in the upload
    # request itself.
    image = models.ImageField(upload_to="variants/gallery/")
    order = models.PositiveIntegerField(default=0)
    is_primary = models.BooleanField(default=False)
    optimized_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-is_primary", "order", "id"]

    def __str__(self):
        return f"VariantImage<{self.variant_id}>"
