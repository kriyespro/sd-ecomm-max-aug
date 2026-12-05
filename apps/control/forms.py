"""ModelForms for the control panel (project.md: use ModelForms, no manual validation).

Every form is bound to an ``active_project``; the ``project`` FK is never a form
field and related querysets are scoped to that project.
"""

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.password_validation import validate_password

from decimal import Decimal

from apps.accounts.models import PlatformRole
from apps.catalog.models import Brand, Product, ProductStatus, ProductType, Tag, Variant
from apps.categories.models import Category
from apps.cms.models import (
    FAQ,
    Banner,
    BannerPlacement,
    BenefitItem,
    BudgetBand,
    ContentBlock,
    InstagramItem,
    Menu,
    MenuItem,
    Page,
    Skin,
    StoreProfile,
    ThemeSettings,
    UGCVideo,
)
from apps.coupons.models import Coupon
from apps.customers.models import Customer, CustomerGroup
from apps.inventory.models import InventoryItem, Warehouse
from apps.notifications.models import NotificationSettings, NotificationTemplate
from apps.payments.models import PaymentProviderConfig
from apps.seo.models import Redirect, SeoMeta, SeoSettings
from apps.shipping.models import CourierConfig, ShippingMethod, ShippingZone
from apps.webhooks.models import WebhookEndpoint

TEXT = "w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-slate-900 focus:outline-none"
CHECK = "h-4 w-4 rounded border-slate-300"


class ProjectScopedForm(forms.ModelForm):
    def __init__(self, *args, project=None, **kwargs):
        self.project = project
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", CHECK)
            elif isinstance(widget, (forms.Select, forms.SelectMultiple)):
                widget.attrs.setdefault("class", TEXT)
            elif isinstance(widget, (forms.TextInput, forms.NumberInput, forms.Textarea, forms.EmailInput, forms.URLInput, forms.ClearableFileInput)):
                widget.attrs.setdefault("class", TEXT)

    def save(self, commit=True):
        obj = super().save(commit=False)
        if self.project is not None:
            obj.project = self.project
        if commit:
            obj.save()
            self.save_m2m()
        return obj


class CategoryForm(ProjectScopedForm):
    class Meta:
        model = Category
        fields = [
            "parent", "name", "slug", "description",
            "image", "banner", "icon",
            "is_active", "is_featured", "order", "home_row",
            "seo_title", "seo_description", "seo_keywords",
        ]
        help_texts = {"slug": "Leave blank to auto-generate from the name."}
        widgets = {
            "slug": forms.TextInput(attrs={"placeholder": "auto from name"}),
            "home_row": forms.Select(attrs={"class": TEXT}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False
        qs = Category.objects.filter(project=self.project)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        self.fields["parent"].queryset = qs
        self.fields["parent"].required = False


class BrandForm(ProjectScopedForm):
    class Meta:
        model = Brand
        fields = ["name", "slug", "logo", "description", "is_active"]
        help_texts = {"slug": "Leave blank to auto-generate from the name."}
        widgets = {"slug": forms.TextInput(attrs={"placeholder": "auto from name"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False


class ProductTypeForm(ProjectScopedForm):
    class Meta:
        model = ProductType
        fields = ["name", "kind"]
        help_texts = {"kind": "How products of this type behave: simple, variable (has options), digital or service."}


class TagForm(ProjectScopedForm):
    class Meta:
        model = Tag
        fields = ["name"]


class ProductForm(ProjectScopedForm):
    # Plain comma list instead of Product.tags' auto-generated
    # ModelMultipleChoiceField: a native <select multiple> over an
    # always-empty-at-first queryset (Tag rows only exist via a separate,
    # unlinked /admin/tags/ screen) made this field look unfillable — nobody
    # had ever created a Tag anywhere. Typed names are get_or_create'd on save,
    # same pattern as the Size/Colour quick builder.
    tags = forms.CharField(
        required=False,
        help_text="Comma separated — new tags are created automatically.",
    )

    class Meta:
        model = Product
        fields = [
            "title", "kind", "price", "sale_price", "cost_price", "status",
            "type", "brand", "category",
            "barcode", "hsn_sac", "tax_class",
            "short_description", "description", "video_url",
            "materials_care", "shipping_returns",
            "weight", "length", "width", "height",
            "search_indexed",
            "seo_title", "seo_description", "seo_keywords",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "short_description": forms.Textarea(attrs={"rows": 2}),
            "materials_care": forms.Textarea(attrs={"rows": 3}),
            "shipping_returns": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "price": "MRP",
            "sale_price": "Offer Price",
            "search_indexed": "Show in search & storefront listings",
            "video_url": "Product video",
        }
        help_texts = {
            "search_indexed": "Off = hidden from the storefront grid, search and "
                              "sitemap even when the status is Active. Direct link "
                              "still works.",
            "video_url": "YouTube link — shown as a video on the product page.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            # Slug and SKU are auto-generated from the title on save
            # (Product.save()) whenever left blank -- no reason to make
            # every merchant type them. Status defaults to Active here
            # (not on the model, which other create paths like import
            # still want as Draft) since a merchant filling this form out
            # is about to publish, not stage, a product.
            self.initial["status"] = ProductStatus.ACTIVE
        self.fields["type"].queryset = ProductType.objects.filter(project=self.project)
        self.fields["brand"].queryset = Brand.objects.filter(project=self.project)
        self.fields["category"].queryset = Category.objects.filter(project=self.project)
        for f in ("type", "brand", "category"):
            self.fields[f].required = False
        # "tags" is declared on the class (not in Meta.fields, so Django's
        # auto _save_m2m leaves it alone) which puts it last; move it back
        # next to the other flags where it used to sit.
        order = [name for name in self.fields if name != "tags"]
        order.insert(order.index("search_indexed") + 1, "tags")
        self.order_fields(order)
        if self.instance.pk:
            self.fields["tags"].initial = ", ".join(
                self.instance.tags.order_by("name").values_list("name", flat=True)
            )

    def save(self, commit=True):
        obj = super().save(commit=commit)
        names = [n.strip() for n in self.cleaned_data.get("tags", "").split(",") if n.strip()]

        def _sync():
            tags = [
                Tag.objects.get_or_create(project=self.project, name__iexact=name, defaults={"name": name})[0]
                for name in dict.fromkeys(names)  # de-dupe, keep order
            ]
            obj.tags.set(tags)

        if commit:
            _sync()
        else:
            self.save_m2m = _sync
        return obj


class WarehouseForm(ProjectScopedForm):
    class Meta:
        model = Warehouse
        fields = [
            "name", "code", "is_active", "is_default",
            "address_line1", "address_line2", "city", "state", "postal_code", "country",
        ]


class InventoryItemForm(ProjectScopedForm):
    """Create a stock record for a product/variant at a warehouse."""

    initial_quantity = forms.IntegerField(min_value=0, initial=0, required=False)

    class Meta:
        model = InventoryItem
        fields = ["warehouse", "product", "variant", "low_stock_threshold"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["warehouse"].queryset = Warehouse.objects.filter(
            project=self.project, is_active=True
        )
        self.fields["product"].queryset = Product.objects.filter(project=self.project)
        self.fields["variant"].queryset = Variant.objects.filter(product__project=self.project)
        self.fields["variant"].required = False

    def clean(self):
        cleaned = super().clean()
        product = cleaned.get("product")
        variant = cleaned.get("variant")
        if variant and product and variant.product_id != product.id:
            self.add_error("variant", "Variant does not belong to the chosen product.")

        warehouse = cleaned.get("warehouse")
        if warehouse and product:
            dupe = InventoryItem.objects.filter(
                warehouse=warehouse, product=product, variant=variant
            )
            if self.instance.pk:
                dupe = dupe.exclude(pk=self.instance.pk)
            if dupe.exists():
                raise forms.ValidationError(
                    "A stock record already exists for this product/variant at this warehouse."
                )
        return cleaned

    def save(self, commit=True):
        # InventoryItem is not TenantScoped (project reached via warehouse);
        # skip ProjectScopedForm.save's project assignment.
        obj = forms.ModelForm.save(self, commit=False)
        if commit:
            obj.save()
            self.save_m2m()
        return obj


class PaymentProviderForm(ProjectScopedForm):
    """The gateway keys live in the model's ``credentials`` JSON blob, but a
    store owner should never see raw JSON. Expose them as plain text fields and
    pack/unpack them here. ``config`` is unused by any provider today — dropped
    from the form entirely (model keeps its ``{}`` default)."""

    # Razorpay's only two store-owner-facing keys. ``webhook_secret`` (if a
    # store ever needs one) is left in the ``credentials`` blob untouched.
    key_id = forms.CharField(
        required=False, label="Key ID",
        widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
        help_text="Razorpay: Key ID from Settings → API Keys (starts with rzp_).",
    )
    key_secret = forms.CharField(
        required=False, label="Key secret", strip=False,
        # autocomplete="new-password" invites Chrome's built-in "suggest a
        # strong password" feature to silently replace this field's value
        # with a random generated string on focus — that's a live way for a
        # real Razorpay secret to get clobbered. "off" plus the common
        # password-manager ignore hints keep this an inert text box.
        widget=forms.PasswordInput(render_value=False, attrs={
            "autocomplete": "off", "data-lpignore": "true", "data-1p-ignore": "true", "data-bwignore": "true",
        }),
        help_text="Shown once by Razorpay when you generate the key pair.",
    )

    upi_id = forms.CharField(
        required=False, label="UPI ID",
        widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false", "placeholder": "yourshop@okhdfcbank"}),
        help_text="Direct UPI only: the UPI ID customers pay to.",
    )
    payee_name = forms.CharField(
        required=False, label="Payee name", max_length=60,
        help_text="Direct UPI only: name shown in the customer's UPI app (your shop name).",
    )

    class Meta:
        model = PaymentProviderConfig
        fields = [
            "provider", "display_name", "is_enabled", "is_test_mode", "priority", "qr_image",
            "cod_advance_amount",
        ]
        labels = {"qr_image": "UPI QR image", "cod_advance_amount": "COD advance amount"}
        help_texts = {
            "qr_image": "Direct UPI only: upload your payment QR (PNG/JPG). Optional — a QR is generated from your UPI ID if left empty.",
            "cod_advance_amount": "Cash on delivery only: require this much paid online (via UPI/Razorpay) before a COD order is confirmed. Leave 0 to keep plain COD.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # provider is fixed once created (it's half of the unique key).
        if self.instance.pk:
            self.fields["provider"].disabled = True
        creds = self.instance.credentials or {}
        self.fields["key_id"].initial = creds.get("key_id", "")
        self.fields["upi_id"].initial = creds.get("upi_id", "")
        self.fields["payee_name"].initial = (self.instance.config or {}).get("payee_name", "")
        # key_secret is never echoed back (render_value=False above already
        # blanks it on redisplay even if we set initial) — leaving this blank
        # is what "keep the current secret" means in save(), below.
        self._has_existing_secret = bool(creds.get("key_secret"))
        if self._has_existing_secret:
            self.fields["key_secret"].help_text = "A key secret is already saved. Leave blank to keep it."

    def clean(self):
        cleaned = super().clean()
        provider = cleaned.get("provider")
        if provider and not self.instance.pk and self.project is not None:
            dup = PaymentProviderConfig.objects.filter(
                project=self.project, provider=provider
            ).exists()
            if dup:
                self.add_error(
                    "provider",
                    "This provider is already set up. Edit the existing entry instead.",
                )
        has_secret = bool(cleaned.get("key_secret")) or getattr(self, "_has_existing_secret", False)
        if cleaned.get("is_enabled") and provider == "razorpay" and not (
            cleaned.get("key_id") and has_secret
        ):
            self.add_error(
                "is_enabled",
                "Add the Key ID and Key secret before enabling Razorpay.",
            )
        elif provider == "razorpay" and cleaned.get("key_id") and has_secret:
            # Checkout only ever discovers a bad key_id/key_secret pair when a
            # real customer's order 401s against Razorpay. Catch that here
            # instead, but only when the pair actually changed — an
            # unrelated edit (priority, display name) shouldn't cost a live
            # API round-trip on every save.
            key_id = cleaned["key_id"].strip()
            new_secret = (cleaned.get("key_secret") or "").strip()
            existing_creds = self.instance.credentials or {}
            secret_to_check = new_secret or existing_creds.get("key_secret", "")
            changed = (
                not self.instance.pk
                or bool(new_secret)
                or key_id != existing_creds.get("key_id", "")
            )
            if changed and secret_to_check:
                self._verify_razorpay_credentials(key_id, secret_to_check)
        upi_id = (cleaned.get("upi_id") or "").strip()
        if upi_id:
            from apps.payments.providers.upi import UPI_ID_RE

            if not UPI_ID_RE.match(upi_id):
                self.add_error("upi_id", "Enter a valid UPI ID, like name@bank.")
        if cleaned.get("is_enabled") and provider == "upi" and not upi_id:
            self.add_error("is_enabled", "Add your UPI ID before enabling direct UPI.")
        cod_advance = cleaned.get("cod_advance_amount")
        if provider == "cod" and cod_advance and cod_advance > 0 and self.project is not None:
            has_online_gateway = PaymentProviderConfig.objects.filter(
                project=self.project, provider__in=["upi", "razorpay"], is_enabled=True,
            ).exists()
            if not has_online_gateway:
                self.add_error(
                    "cod_advance_amount",
                    "Enable UPI or Razorpay before requiring a COD advance payment.",
                )
        qr = cleaned.get("qr_image")
        if qr and hasattr(qr, "size") and qr.size > 2 * 1024 * 1024:
            self.add_error("qr_image", "QR image must be under 2 MB.")
        return cleaned

    def _verify_razorpay_credentials(self, key_id, key_secret):
        from types import SimpleNamespace

        from apps.payments.providers.base import ProviderError
        from apps.payments.providers.razorpay import RazorpayProvider

        probe = RazorpayProvider(SimpleNamespace(credentials={"key_id": key_id, "key_secret": key_secret}))
        try:
            probe.ping()
        except ProviderError as exc:
            self.add_error("key_secret", str(exc))

    def save(self, commit=True):
        obj = super().save(commit=False)
        creds = dict(obj.credentials or {})
        if obj.provider == "upi":
            creds["upi_id"] = (self.cleaned_data.get("upi_id") or "").strip()
            obj.config = {**(obj.config or {}), "payee_name": (self.cleaned_data.get("payee_name") or "").strip()}
        creds["key_id"] = (self.cleaned_data.get("key_id") or "").strip() or None
        if creds["key_id"] is None:
            creds.pop("key_id", None)
        # A blank key_secret means "keep the current one" (it's never echoed
        # back to the browser) — only an explicitly typed value replaces it.
        new_secret = (self.cleaned_data.get("key_secret") or "").strip()
        if new_secret:
            creds["key_secret"] = new_secret
        obj.credentials = creds
        if commit:
            obj.save()
        return obj


class CourierConfigForm(ProjectScopedForm):
    """Courier API credentials, same convention as PaymentProviderForm: raw
    keys live in the model's ``credentials`` JSON, exposed here as plain
    fields and packed/unpacked. Shiprocket needs email+password, Delhivery
    needs a single API token — both share a pickup_location field."""

    email = forms.CharField(
        required=False, label="Account email",
        widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
        help_text="Shiprocket: the email you log into shiprocket.in with.",
    )
    password = forms.CharField(
        required=False, label="Account password", strip=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
        help_text="Shiprocket: your account password (used to fetch an API token).",
    )
    api_token = forms.CharField(
        required=False, label="API token", strip=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
        help_text="Delhivery: the API token from your Delhivery partner dashboard.",
    )
    pickup_location = forms.CharField(
        required=False, label="Pickup location name",
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
        help_text="Must match a pickup location already registered with the courier. Defaults to \"Primary\".",
    )

    class Meta:
        model = CourierConfig
        fields = ["courier", "is_enabled", "is_test_mode"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # courier is fixed once created (it's half of the unique key).
        if self.instance.pk:
            self.fields["courier"].disabled = True
        creds = self.instance.credentials or {}
        self.fields["email"].initial = creds.get("email", "")
        self.fields["pickup_location"].initial = creds.get("pickup_location", "")
        # password / api_token are never echoed back — a blank field on save
        # means "keep the current one" (see save(), below).
        self._has_password = bool(creds.get("password"))
        self._has_token = bool(creds.get("api_token"))
        if self._has_password:
            self.fields["password"].help_text = "A password is already saved. Leave blank to keep it."
        if self._has_token:
            self.fields["api_token"].help_text = "A token is already saved. Leave blank to keep it."

    def clean(self):
        cleaned = super().clean()
        courier = cleaned.get("courier")
        if courier and not self.instance.pk and self.project is not None:
            dup = CourierConfig.objects.filter(project=self.project, courier=courier).exists()
            if dup:
                self.add_error(
                    "courier",
                    "This courier is already set up. Edit the existing entry instead.",
                )
        if cleaned.get("is_enabled"):
            if courier == "shiprocket" and not (
                cleaned.get("email") and (cleaned.get("password") or self._has_password)
            ):
                self.add_error("is_enabled", "Add the account email and password before enabling Shiprocket.")
            if courier == "delhivery" and not (cleaned.get("api_token") or self._has_token):
                self.add_error("is_enabled", "Add the API token before enabling Delhivery.")
        return cleaned

    def save(self, commit=True):
        obj = super().save(commit=False)
        creds = dict(obj.credentials or {})
        creds["email"] = (self.cleaned_data.get("email") or "").strip() or None
        if creds["email"] is None:
            creds.pop("email", None)
        creds["pickup_location"] = (self.cleaned_data.get("pickup_location") or "").strip() or None
        if creds["pickup_location"] is None:
            creds.pop("pickup_location", None)
        new_password = (self.cleaned_data.get("password") or "").strip()
        if new_password:
            creds["password"] = new_password
        new_token = (self.cleaned_data.get("api_token") or "").strip()
        if new_token:
            creds["api_token"] = new_token
        obj.credentials = creds
        if commit:
            obj.save()
        return obj


class ShippingZoneForm(ProjectScopedForm):
    class Meta:
        model = ShippingZone
        fields = ["name", "is_active", "priority", "countries", "states", "postal_prefixes"]
        widgets = {
            "countries": forms.Textarea(attrs={"rows": 2, "class": TEXT}),
            "states": forms.Textarea(attrs={"rows": 2, "class": TEXT}),
            "postal_prefixes": forms.Textarea(attrs={"rows": 2, "class": TEXT}),
        }
        help_texts = {
            "countries": 'JSON list, e.g. ["IN"]. Empty = any country.',
            "postal_prefixes": 'JSON list of pincode prefixes, e.g. ["56", "4000"].',
        }


class ShippingMethodForm(ProjectScopedForm):
    class Meta:
        model = ShippingMethod
        fields = [
            "zone", "name", "carrier", "rate_type",
            "base_rate", "per_kg_rate", "free_over",
            "min_subtotal", "max_subtotal", "max_weight",
            "cod_available", "cod_fee",
            "min_days", "max_days", "is_active", "priority",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["zone"].queryset = ShippingZone.objects.filter(project=self.project)


class CustomerGroupForm(ProjectScopedForm):
    class Meta:
        model = CustomerGroup
        fields = ["name", "slug", "description", "discount_percent", "is_default"]


class CustomerForm(ProjectScopedForm):
    class Meta:
        model = Customer
        fields = [
            "first_name", "last_name", "phone", "group",
            "marketing_opt_in", "notes",
        ]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3, "class": TEXT})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["group"].queryset = CustomerGroup.objects.filter(project=self.project)
        self.fields["group"].required = False


class CouponForm(ProjectScopedForm):
    class Meta:
        model = Coupon
        fields = [
            "code", "description",
            "discount_type", "value", "max_discount", "min_order_amount",
            "buy_quantity", "get_quantity", "get_discount_percent",
            "applies_to", "products", "categories", "customer_groups",
            "first_order_only",
            "usage_limit", "usage_limit_per_customer",
            "starts_at", "expires_at", "is_active",
        ]
        widgets = {
            "starts_at": forms.DateTimeInput(attrs={"type": "datetime-local", "class": TEXT}),
            "expires_at": forms.DateTimeInput(attrs={"type": "datetime-local", "class": TEXT}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["products"].queryset = Product.objects.filter(project=self.project)
        self.fields["categories"].queryset = Category.objects.filter(project=self.project)
        self.fields["customer_groups"].queryset = CustomerGroup.objects.filter(project=self.project)
        for f in ("products", "categories", "customer_groups"):
            self.fields[f].required = False


class StockAdjustForm(forms.Form):
    new_quantity = forms.IntegerField(min_value=0, widget=forms.NumberInput(attrs={"class": TEXT}))
    low_stock_threshold = forms.IntegerField(
        min_value=0, required=False, widget=forms.NumberInput(attrs={"class": TEXT})
    )
    note = forms.CharField(
        max_length=255, required=False, widget=forms.TextInput(attrs={"class": TEXT})
    )


# --- CMS -----------------------------------------------------------

class PageForm(ProjectScopedForm):
    class Meta:
        model = Page
        fields = [
            "kind", "title", "slug", "excerpt", "body",
            "status", "published_at", "show_in_sitemap", "template_key",
            "seo_title", "seo_description", "seo_keywords",
        ]
        widgets = {
            "body": forms.Textarea(attrs={"rows": 12, "class": TEXT}),
            "excerpt": forms.Textarea(attrs={"rows": 2, "class": TEXT}),
            "published_at": forms.DateTimeInput(attrs={"type": "datetime-local", "class": TEXT}),
        }


class BannerForm(ProjectScopedForm):
    class Meta:
        model = Banner
        fields = [
            "name", "placement", "image", "mobile_image",
            "heading", "subheading", "cta_label", "cta_url",
            "text_hidden", "hide_cta", "hide_overlay", "video_url", "mobile_video_url",
            "category", "starts_at", "ends_at", "priority", "is_active",
        ]
        widgets = {
            "starts_at": forms.DateTimeInput(attrs={"type": "datetime-local", "class": TEXT}),
            "ends_at": forms.DateTimeInput(attrs={"type": "datetime-local", "class": TEXT}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.filter(project=self.project)
        self.fields["category"].required = False
        self.fields["placement"].help_text = (
            "Where this banner shows on the storefront — "
            "hero: top of the home page · promo: full-width strip on the home page · "
            "category: top of that category's product listing (set the category below) · "
            "product: strip on every product page · popup: modal on the first home visit · "
            "announcement: the scrolling bar at the very top."
        )
        self.fields["category"].help_text = "Required when placement is “Category”."
        self.fields["video_url"].help_text = (
            "Hero placement only — paste a YouTube link to autoplay a muted, "
            "looping video behind the text instead of the image above."
        )
        self.fields["mobile_video_url"].help_text = (
            "Optional — a different YouTube link for phone screens. Leave blank "
            "to play the video above on mobile too."
        )

    def _clean_youtube_url(self, field):
        from apps.cms.models import _extract_youtube_id

        url = self.cleaned_data.get(field, "").strip()
        if url and not _extract_youtube_id(url):
            raise forms.ValidationError("Couldn't find a YouTube video id in that link.")
        return url

    def clean_video_url(self):
        return self._clean_youtube_url("video_url")

    def clean_mobile_video_url(self):
        return self._clean_youtube_url("mobile_video_url")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("placement") == BannerPlacement.CATEGORY and not cleaned.get("category"):
            self.add_error("category", "Choose a category for a category-placement banner.")
        return cleaned


class UGCVideoForm(ProjectScopedForm):
    class Meta:
        model = UGCVideo
        fields = ["youtube_url", "caption", "link_url", "priority", "is_active"]
        # Bad-URL validation lives on UGCVideo.clean() (invalid links can't
        # yield a youtube_id) — ModelForm._post_clean() runs it automatically.


class BudgetBandForm(ProjectScopedForm):
    class Meta:
        model = BudgetBand
        fields = ["label", "image", "min_price", "max_price", "order", "is_active"]
        help_texts = {
            "min_price": "Leave blank for no lower bound (e.g. blank + 499 = “Under ₹499”).",
            "max_price": "Leave blank for no upper bound (e.g. 5000 + blank = “₹5000 & above”).",
        }

    def clean(self):
        cleaned = super().clean()
        lo, hi = cleaned.get("min_price"), cleaned.get("max_price")
        if lo is not None and hi is not None and lo > hi:
            self.add_error("max_price", "Highest price must be above the lowest.")
        return cleaned


class BenefitItemForm(ProjectScopedForm):
    class Meta:
        model = BenefitItem
        fields = ["kind", "icon", "title", "description", "order", "is_active"]


class InstagramItemForm(ProjectScopedForm):
    class Meta:
        model = InstagramItem
        fields = ["image", "source_url", "caption", "link_url", "order", "is_active"]


class InstagramFetchForm(forms.Form):
    urls = forms.CharField(
        label="Instagram post URLs",
        widget=forms.Textarea(attrs={"class": TEXT, "rows": 5,
                                     "placeholder": "https://www.instagram.com/p/XXXXXXXXXXX/\nhttps://www.instagram.com/p/YYYYYYYYYYY/"}),
        help_text="One public post URL per line. We pull each post's image.",
    )

    def clean_urls(self):
        lines = [u.strip() for u in (self.cleaned_data["urls"] or "").splitlines() if u.strip()]
        if not lines:
            raise forms.ValidationError("Paste at least one URL.")
        return lines[:20]


class FAQForm(ProjectScopedForm):
    class Meta:
        model = FAQ
        fields = ["group", "question", "answer", "order", "is_active"]
        widgets = {"answer": forms.Textarea(attrs={"rows": 4, "class": TEXT})}


class ContentBlockForm(ProjectScopedForm):
    class Meta:
        model = ContentBlock
        fields = ["key", "name", "block_type", "is_active"]


class MenuForm(ProjectScopedForm):
    class Meta:
        model = Menu
        fields = ["name", "location", "is_active"]


class MenuItemEditForm(forms.ModelForm):
    """Slim inline edit — the link target is chosen when the item is added; here
    the merchant just tweaks the label / URL / new-tab flag."""

    class Meta:
        model = MenuItem
        fields = ["label", "url", "open_in_new_tab", "is_active"]
        widgets = {
            "label": forms.TextInput(attrs={"class": TEXT}),
            "url": forms.TextInput(attrs={"class": TEXT, "placeholder": "https://…"}),
            "open_in_new_tab": forms.CheckboxInput(attrs={"class": CHECK}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECK}),
        }

    def clean_url(self):
        return (self.cleaned_data.get("url") or "").strip()


class ThemeSettingsForm(ProjectScopedForm):
    class Meta:
        model = ThemeSettings
        fields = [
            "skin",
            "primary_color", "secondary_color", "accent_color",
            "font_body", "font_heading",
            "header_layout", "footer_layout", "button_style", "product_card_style",
            "category_above_hero", "show_category_headings", "hide_featured_eyebrow",
            "category_mobile_slider",
            "heading_align", "heading_size", "heading_font", "products_per_row", "products_shown",
            "custom_css",
        ]
        widgets = {
            "primary_color": forms.TextInput(attrs={"type": "color"}),
            "secondary_color": forms.TextInput(attrs={"type": "color"}),
            "accent_color": forms.TextInput(attrs={"type": "color"}),
            "category_above_hero": forms.CheckboxInput(attrs={"class": CHECK}),
            "show_category_headings": forms.CheckboxInput(attrs={"class": CHECK}),
            "category_mobile_slider": forms.CheckboxInput(attrs={"class": CHECK}),
            "hide_featured_eyebrow": forms.CheckboxInput(attrs={"class": CHECK}),
            "custom_css": forms.Textarea(attrs={"rows": 6, "class": TEXT, "spellcheck": "false"}),
        }
        help_texts = {
            "skin": "The storefront template bundle. Ask an admin to unlock more.",
            "category_above_hero": "Botanica 3.0 only — also show the “Shop by category” row above the hero.",
            "show_category_headings": "Botanica 3.0 only — show the text heading over the category rows (off = tiles only).",
            "category_mobile_slider": "Mobile only — show “Shop by category” as a swipeable slider instead of a wrapping grid. Desktop/tablet stay a grid either way.",
            "hide_featured_eyebrow": "Botanica skins only — hide the small “Best sellers” label above the Featured heading. To re-center it instead, use “Heading align” above.",
            "heading_align": "Alignment for every section heading storewide (Shop by category, New arrivals, testimonials, etc).",
            "heading_size": "“Medium” keeps each heading's own default size — pick another to resize them all.",
            "heading_font": "Uses one of the two fonts your skin already loads — no extra page weight.",
            "products_per_row": "Desktop only — phones and tablets always show fewer per row regardless.",
            "products_shown": "Total products loaded into Featured/New arrivals/Best sellers. The first row (see Products per row) is visible; the rest slide into view.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.cms.skins import allowed_skins_for

        field = self.fields["skin"]
        if self.project is not None:
            field.queryset = allowed_skins_for(self.project)
        field.empty_label = "Default"


class PlatformUserCreateForm(forms.Form):
    """Platform admin mints a standalone account (no store required)."""

    email = forms.EmailField()
    first_name = forms.CharField(required=False)
    last_name = forms.CharField(required=False)
    platform_role = forms.ChoiceField(
        choices=PlatformRole.choices, initial=PlatformRole.NONE, required=False,
        help_text="Platform Owner / Manager get Mission Control access. "
                  "“None” = a plain account you can assign to a store later.",
    )
    new_password1 = forms.CharField(label="Password", widget=forms.PasswordInput, strip=False)
    new_password2 = forms.CharField(label="Confirm password", widget=forms.PasswordInput, strip=False)

    def clean_email(self):
        email = (self.cleaned_data["email"] or "").strip().lower()
        if get_user_model().objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("A user with that email already exists.")
        return email

    def clean(self):
        cleaned = super().clean()
        p1, p2 = cleaned.get("new_password1"), cleaned.get("new_password2")
        if p1 and p2 and p1 != p2:
            self.add_error("new_password2", "The two passwords don’t match.")
        elif p1:
            try:
                validate_password(p1)
            except forms.ValidationError as exc:
                self.add_error("new_password1", exc)
        return cleaned


class UserRoleChangeForm(forms.Form):
    """Platform admin promotes/demotes an existing account's platform role."""

    platform_role = forms.ChoiceField(
        choices=PlatformRole.choices, label="Platform role",
        help_text="Digital Growth Consultant (DGC) can create stores and earn "
                  "commission on the ones assigned to them.",
    )


class StoreManagerAssignForm(forms.Form):
    """Platform admin (re)assigns which DGC a store's commission credits to."""

    manager = forms.ModelChoiceField(
        required=False, label="DGC / marketing partner",
        queryset=get_user_model().objects.filter(
            profile__platform_role=PlatformRole.MANAGER, is_active=True
        ).order_by("email"),
        help_text="Leave blank for a direct signup with no DGC credited.",
    )


class AdminSetPasswordForm(SetPasswordForm):
    """Platform admin sets a new password for another user. Django's
    SetPasswordForm runs the configured password validators."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", TEXT)


class StoreProfileForm(ProjectScopedForm):
    store_name = forms.CharField(
        max_length=120, min_length=2,
        widget=forms.TextInput(attrs={"class": TEXT}),
        help_text="Shown in the browser tab title and the storefront header (falls back to this when there's no logo).",
    )

    class Meta:
        model = StoreProfile
        fields = [
            "logo", "favicon", "tagline",
            "support_email", "support_phone", "whatsapp",
            "address", "gstin",
            "instagram_url", "facebook_url", "youtube_url", "x_url",
            "copyright_text", "show_payment_icons",
            "default_materials_care", "default_shipping_returns",
        ]
        widgets = {
            "address": forms.Textarea(attrs={"rows": 3, "class": TEXT}),
            "tagline": forms.TextInput(attrs={"class": TEXT}),
            "default_materials_care": forms.Textarea(attrs={"rows": 3, "class": TEXT}),
            "default_shipping_returns": forms.Textarea(attrs={"rows": 3, "class": TEXT}),
        }
        help_texts = {
            "logo": "PNG or SVG with a transparent background works best. "
                    "Shown in the storefront header; falls back to the store name.",
            "favicon": "Small square image — the icon shown in the browser tab. Falls back to the logo if not set.",
        }

    field_order = ["store_name", "logo", "favicon"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.project is not None:
            self.fields["store_name"].initial = self.project.name

    def save(self, commit=True):
        obj = super().save(commit=commit)
        if self.project is not None:
            self.project.name = self.cleaned_data["store_name"].strip()
            if commit:
                self.project.save(update_fields=["name"])
        return obj


class SkinUploadForm(forms.Form):
    label = forms.CharField(
        max_length=120, required=False,
        widget=forms.TextInput(attrs={"class": TEXT, "placeholder": "e.g. Midnight"}),
        help_text="Optional — defaults to the name in theme.json.",
    )
    bundle = forms.FileField(
        help_text="A .zip of the converted skin folder (templates + assets/). Max 10 MB.",
    )

    def clean_bundle(self):
        f = self.cleaned_data["bundle"]
        if not f.name.lower().endswith(".zip"):
            raise forms.ValidationError("Upload a .zip file.")
        if f.size > 10 * 1024 * 1024:
            raise forms.ValidationError("Bundle is over 10 MB.")
        return f


class SkinForm(forms.ModelForm):
    """Platform-level. Not project-scoped."""

    class Meta:
        model = Skin
        fields = ["slug", "label", "description", "preview_image",
                  "is_active", "capabilities"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3, "class": TEXT}),
            "capabilities": forms.Textarea(attrs={"rows": 3, "class": TEXT, "spellcheck": "false"}),
        }
        help_texts = {
            "slug": "Folder name under templates/shopfront/skins/. Deploy the "
                    "templates before a store can use it.",
            "capabilities": "Optional JSON, e.g. {\"variants\": true}.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            w = field.widget
            if isinstance(w, forms.CheckboxInput):
                w.attrs.setdefault("class", CHECK)
            elif not w.attrs.get("class"):
                w.attrs["class"] = TEXT
        if self.instance.pk:
            self.fields["slug"].disabled = True


# --- SEO -----------------------------------------------------------

class SeoSettingsForm(ProjectScopedForm):
    class Meta:
        model = SeoSettings
        fields = [
            "title_suffix", "default_description", "default_og_image", "default_robots",
            "twitter_handle", "google_site_verification", "facebook_app_id", "sitemap_enabled",
        ]
        widgets = {"default_description": forms.Textarea(attrs={"rows": 2, "class": TEXT})}


def _normalize_storefront_path(value):
    """``request.path`` is always "/leading/and/trailing/" (Django's
    ``APPEND_SLASH``) -- a path override or redirect a merchant types in free
    text has to match that exactly to ever be looked up, or it's a silent
    no-op. Leaves an absolute URL (a redirect's ``to_path`` pointing off-site)
    alone."""
    value = (value or "").strip()
    if not value or value.startswith(("http://", "https://")):
        return value
    if not value.startswith("/"):
        value = "/" + value
    if "?" not in value and not value.endswith("/"):
        value += "/"
    return value


class SeoMetaForm(ProjectScopedForm):
    class Meta:
        model = SeoMeta
        fields = [
            "path", "title", "description", "canonical",
            "og_title", "og_description", "og_image", "robots",
        ]
        widgets = {"description": forms.Textarea(attrs={"rows": 2, "class": TEXT})}

    def clean_path(self):
        return _normalize_storefront_path(self.cleaned_data["path"])


class RedirectForm(ProjectScopedForm):
    class Meta:
        model = Redirect
        fields = ["from_path", "to_path", "is_permanent", "is_active"]

    def clean_from_path(self):
        return _normalize_storefront_path(self.cleaned_data["from_path"])

    def clean_to_path(self):
        return _normalize_storefront_path(self.cleaned_data["to_path"])

    def clean(self):
        cleaned = super().clean()
        frm, to = cleaned.get("from_path"), cleaned.get("to_path")
        if frm and to and frm == to:
            raise forms.ValidationError("A redirect can't point at itself.")
        return cleaned


# --- Phase 11 ----------------------------------------------------

class WebhookEndpointForm(ProjectScopedForm):
    events_text = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 3, "class": TEXT}),
        help_text="One event key per line (e.g. order.created). Blank = all events.",
    )

    class Meta:
        model = WebhookEndpoint
        fields = ["url", "description", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["events_text"].initial = "\n".join(self.instance.events or [])

    def clean_url(self):
        from apps.webhooks.services import WebhookURLError, validate_endpoint_url

        url = self.cleaned_data["url"]
        try:
            validate_endpoint_url(url)
        except WebhookURLError as exc:
            raise forms.ValidationError(str(exc))
        return url

    def save(self, commit=True):
        obj = super().save(commit=False)
        raw = self.cleaned_data.get("events_text", "")
        obj.events = [line.strip() for line in raw.splitlines() if line.strip()]
        if commit:
            obj.save()
        return obj


class NotificationSettingsForm(ProjectScopedForm):
    class Meta:
        model = NotificationSettings
        fields = ["from_email", "from_name", "reply_to",
                  "email_provider", "sms_provider"]


class NotificationTemplateForm(ProjectScopedForm):
    class Meta:
        model = NotificationTemplate
        fields = ["event", "channel", "subject", "body",
                  "wa_template_name", "wa_language", "is_active"]
        widgets = {"body": forms.Textarea(attrs={"rows": 8, "class": TEXT})}
        help_texts = {
            "body": "Email/SMS: the message text ({name}, {order_number}, "
                    "{total}, {currency}, {carrier}, {tracking}…). WhatsApp: one "
                    "line per template body placeholder {{1}}, {{2}}… — each a "
                    "template using the same {…} fields.",
            "wa_template_name": "WhatsApp only. The exact name of the template "
                                "approved in your Meta Business account.",
            "wa_language": "WhatsApp only. e.g. en_US, en, hi.",
        }


class B2BImportForm(forms.Form):
    markup_pct = forms.DecimalField(
        min_value=Decimal("0"), max_digits=6, decimal_places=2, initial=Decimal("20"),
        label="Your markup %",
        help_text="Your selling price = wholesale price + this markup.",
    )


class B2BShipForm(forms.Form):
    tracking_number = forms.CharField(required=False, max_length=120)
    courier = forms.CharField(required=False, max_length=120)


class B2BMarkPaidForm(forms.Form):
    payout_ref = forms.CharField(
        required=False, max_length=120, label="Reference / note",
        help_text="e.g. a UPI/bank transfer reference, for your own records.",
    )


class MediaUploadForm(forms.Form):
    file = forms.FileField()
    folder = forms.CharField(required=False, widget=forms.TextInput(attrs={"class": TEXT}))
    alt = forms.CharField(required=False, widget=forms.TextInput(attrs={"class": TEXT}))
    title = forms.CharField(required=False, widget=forms.TextInput(attrs={"class": TEXT}))


class ProductImportForm(forms.Form):
    file = forms.FileField(
        label="CSV or Excel file",
        help_text="A .csv (also from Google Sheets: File → Download → CSV) or .xlsx file.",
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,.xlsx,.xlsm,text/csv"}),
    )
    default_status = forms.ChoiceField(
        label="Status for new products",
        choices=[("draft", "Draft — review before publishing"),
                 ("active", "Active — publish immediately")],
        initial="draft",
        widget=forms.Select(attrs={"class": TEXT}),
    )

    def clean_file(self):
        f = self.cleaned_data["file"]
        name = (f.name or "").lower()
        if not name.endswith((".csv", ".xlsx", ".xlsm", ".tsv", ".txt")):
            raise forms.ValidationError("Upload a .csv or .xlsx file.")
        if f.size and f.size > 10 * 1024 * 1024:
            raise forms.ValidationError("File is larger than 10 MB.")
        return f
