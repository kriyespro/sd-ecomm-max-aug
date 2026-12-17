"""Store backup / restore — download one store's storefront content as a
portable .zip and load it onto any other store.

WHAT'S ALWAYS INCLUDED: catalogue (categories, brands, product types,
products, product images, variants), CMS (pages, FAQs, banners, budget
bands, Instagram items, Shorts, content blocks, menus), the theme +
store profile (name, logo, favicon), and SEO settings (title suffix,
default description/social-preview image, robots, Twitter/Facebook/
Google verification, org schema). This half is cross-store portable by
design — a platform
admin or a store's DGC can dump one store and load it onto a different one
(a template store, a fresh reset) without ever touching that target store's
own orders/customers/money.

WHAT'S NEVER INCLUDED: carts, reviews, inventory levels, coupons, shipping,
payment credentials, domains, the subscription, the team.

WHAT'S OPTIONALLY INCLUDED (``include_sensitive=True``): customers, customer
addresses, customer groups, orders, order line items, order status history,
payments and refunds — a store's own transaction history. Only the OWNER-
facing backup screen (apps.control.backup_views) asks for this; the platform
admin / DGC screen (apps.control.store_views) never does, since cross-store
copying of one store's real customer/order/payment records into another
would be a data leak, not a template. To keep that boundary even if a caller
mixes this up, ``restore_store(..., include_sensitive=True)`` only actually
restores the sensitive half when the archive's own ``source_project_id``
matches the target store's own pk — i.e. only ever "restore my own earlier
backup onto myself," never "load someone else's transaction history here."
An archive with no sensitive data in it (e.g. a DGC's, or an older backup)
restores its catalog/CMS/theme half exactly as before either way.

Restore is destructive: the target store's content (whichever set applies)
is wiped first, then rebuilt from the archive.
"""

from __future__ import annotations

import io
import json
import logging
import posixpath
import zipfile
from datetime import datetime, timezone as dt_timezone

from django.apps import apps
from django.core.files.base import ContentFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction

logger = logging.getLogger(__name__)


from contextlib import contextmanager


@contextmanager
def _consistent_read():
    """Every query inside one ``_dump_store_into`` call (the product list,
    then each related model in turn) must see a single, unmoving snapshot
    of the data -- otherwise a store edited *while* a slow dump is running
    (one query after another, not one single read) can produce a manifest
    where, say, a ProductImage added after the product list was already
    read ends up with a ``product`` id that's nowhere in that same
    manifest. Restoring that row then violates a NOT NULL constraint --
    and previously rolled back the *entire* restore over that one orphaned
    row (see _restore_store_from's own per-row fallback for the other half
    of this fix). Postgres' REPEATABLE READ isolation takes its snapshot
    at the transaction's first query and holds it for every later query in
    that same transaction, which is exactly what one dump needs. SQLite
    (tests) has no such statement -- a single-process test run has no
    concurrent writer to race against, so plain atomic() there is already
    enough."""
    with transaction.atomic():
        if connection.vendor == "postgresql":
            connection.cursor().execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield

FORMAT_VERSION = 1
MAX_PRODUCTS = 5000
MAX_ORDERS = 20000
MAX_ARCHIVE_UNCOMPRESSED = 600 * 1024 * 1024   # 600 MB
MAX_MANIFEST_BYTES = 64 * 1024 * 1024           # 64 MB

# Ordered by dependency: a row's FK targets are always created before it.
# ``fks``: {field: other-key | "SELF"} — remapped to the new ids on restore.
# ``files``: ImageField names — bytes travel in the zip under media/<token>.
# ``singleton``: exactly one row per project (update_or_create on restore).
# ``scope``: how to filter the queryset to one store when the model has no
#            ``project`` field (MenuItem lives under Menu).
_REGISTRY: list[dict] = [
    dict(key="category", model="categories.Category",
         fields=["name", "slug", "description", "is_active", "is_featured", "order",
                 "home_row", "seo_title", "seo_description", "seo_keywords"],
         fks={"parent": "SELF"}, files=["image", "banner", "icon"]),
    dict(key="brand", model="catalog.Brand",
         fields=["name", "slug", "description", "is_active"], files=["logo"]),
    dict(key="producttype", model="catalog.ProductType",
         fields=["name", "slug", "kind"]),
    dict(key="product", model="catalog.Product",
         fields=["kind", "title", "slug", "sku", "short_description", "description",
                 "price", "sale_price", "cost_price", "tax_class", "barcode", "hsn_sac",
                 "weight", "length", "width", "height", "status", "is_featured",
                 "is_new_arrival", "is_bestseller", "search_indexed",
                 "seo_title", "seo_description", "seo_keywords"],
         fks={"type": "producttype", "brand": "brand", "category": "category"}),
    dict(key="productimage", model="catalog.ProductImage",
         fields=["alt", "order", "is_primary"],
         fks={"product": "product"}, files=["image"],
         scope="product__project", no_project=True),
    dict(key="variant", model="catalog.Variant",
         fields=["name", "sku", "price", "sale_price", "cost_price", "stock", "is_active"],
         fks={"product": "product"},
         scope="product__project", no_project=True),
    dict(key="page", model="cms.Page",
         fields=["kind", "title", "slug", "excerpt", "body", "blocks", "status",
                 "show_in_sitemap", "template_key",
                 "seo_title", "seo_description", "seo_keywords"]),
    dict(key="faq", model="cms.FAQ",
         fields=["group", "question", "answer", "order", "is_active"]),
    dict(key="banner", model="cms.Banner",
         fields=["name", "placement", "heading", "subheading", "cta_label", "cta_url",
                 "priority", "is_active", "text_hidden", "hide_cta", "hide_overlay"],
         fks={"category": "category"}, files=["image", "mobile_image"]),
    dict(key="budgetband", model="cms.BudgetBand",
         fields=["label", "min_price", "max_price", "order", "is_active"],
         files=["image"]),
    dict(key="benefititem", model="cms.BenefitItem",
         fields=["kind", "icon", "title", "description", "order", "is_active"]),
    dict(key="instagramitem", model="cms.InstagramItem",
         fields=["source_url", "caption", "link_url", "order", "is_active"],
         files=["image"]),
    dict(key="ugcvideo", model="cms.UGCVideo",
         fields=["youtube_url", "youtube_id", "caption", "link_url", "priority", "is_active"]),
    dict(key="contentblock", model="cms.ContentBlock",
         fields=["key", "name", "block_type", "data", "is_active"]),
    dict(key="menu", model="cms.Menu",
         fields=["name", "location", "is_active"]),
    dict(key="menuitem", model="cms.MenuItem",
         fields=["label", "link_type", "url", "open_in_new_tab", "order", "is_active"],
         fks={"menu": "menu", "parent": "SELF", "page": "page", "category": "category"},
         scope="menu__project", no_project=True),
    dict(key="storeprofile", model="cms.StoreProfile", singleton=True,
         fields=["tagline", "support_email", "support_phone", "whatsapp",
                 "whatsapp_enquiry_enabled", "address",
                 "gstin", "instagram_url", "facebook_url", "youtube_url", "x_url",
                 "copyright_text", "show_payment_icons"],
         files=["logo", "favicon"]),
    dict(key="themesettings", model="cms.ThemeSettings", singleton=True,
         fields=["primary_color", "secondary_color", "accent_color", "font_body",
                 "font_heading", "header_layout", "footer_layout", "button_style",
                 "product_card_style", "homepage_sections", "tokens", "custom_css",
                 "category_above_hero", "show_category_headings",
                 "heading_align", "heading_size", "heading_font", "products_per_row",
                 "products_shown", "section_titles", "hide_featured_eyebrow",
                 "category_mobile_slider"]),
    dict(key="seosettings", model="seo.SeoSettings", singleton=True,
         fields=["title_suffix", "default_description", "default_robots",
                 "twitter_handle", "google_site_verification", "facebook_app_id",
                 "organization_schema", "sitemap_enabled"],
         files=["default_og_image"]),
]

# Opt-in only (see module docstring) — a store's own transaction history.
# Ordered by dependency, same convention as _REGISTRY, and processed with the
# same idmap so "customer"/"order"/"product"/"variant" FKs remap correctly.
# Deliberately NOT remapped (nulled on restore instead, by simply never being
# declared below): Customer.user, Order.user, Order.warehouse,
# OrderStatusEvent.actor, Refund.actor — every one is a link to something
# outside this registry (a live auth account, a warehouse/inventory row),
# and relinking a restored record to a *different* live object than the one
# it originally pointed to would be its own, worse kind of data mixup.
_SENSITIVE_REGISTRY: list[dict] = [
    dict(key="customergroup", model="customers.CustomerGroup",
         fields=["name", "slug", "description", "discount_percent", "is_default"]),
    dict(key="customer", model="customers.Customer",
         fields=["email", "first_name", "last_name", "phone", "tags", "segment",
                 "is_active", "is_blocked", "marketing_opt_in", "notes",
                 "orders_count", "total_spent", "last_order_at"],
         fks={"group": "customergroup"}),
    dict(key="customeraddress", model="customers.CustomerAddress",
         fields=["label", "name", "line1", "line2", "city", "state", "postal_code",
                 "country", "phone", "is_default_shipping", "is_default_billing"],
         fks={"customer": "customer"}, scope="customer__project", no_project=True),
    dict(key="order", model="orders.Order",
         fields=["number", "email", "phone", "status", "payment_status",
                 "fulfillment_status", "shipping_status", "billing_address",
                 "shipping_address", "currency", "subtotal", "discount_total",
                 "tax_total", "shipping_total", "grand_total", "coupon_code",
                 "shipping_method", "tracking_number", "courier", "customer_note",
                 "admin_note", "is_archived", "archived_at", "placed_at"],
         fks={"customer": "customer"}),
    dict(key="orderitem", model="orders.OrderItem",
         fields=["product_title", "variant_name", "sku", "unit_price", "quantity",
                 "line_total", "fulfilled_quantity"],
         fks={"order": "order", "product": "product", "variant": "variant"},
         scope="order__project", no_project=True),
    dict(key="orderstatusevent", model="orders.OrderStatusEvent",
         fields=["kind", "from_value", "to_value", "note"],
         fks={"order": "order"}, scope="order__project", no_project=True),
    dict(key="payment", model="payments.Payment",
         fields=["provider", "status", "amount", "amount_refunded", "currency",
                 "provider_order_id", "provider_payment_id", "provider_signature",
                 "idempotency_key", "error_code", "error_message", "meta",
                 "captured_at", "failed_at"],
         fks={"order": "order"}),
    dict(key="refund", model="payments.Refund",
         fields=["amount", "status", "reason", "provider_refund_id", "meta"],
         fks={"payment": "payment"}, scope="payment__project", no_project=True),
]


class BackupError(Exception):
    pass


def _model(entry):
    return apps.get_model(entry["model"])


def _queryset(entry, project):
    Model = _model(entry)
    scope = entry.get("scope", "project")
    qs = Model.objects.filter(**{scope: project})
    if entry["key"] == "product":
        # Trashed products don't belong in a backup/template — the restore
        # side never carries trashed_at, so a trashed row would come back
        # live in the target store, silently inflating its plan usage.
        qs = qs.filter(trashed_at__isnull=True)
    return qs


# --- dump ---------------------------------------------------------------

def _dump_store_into(zf: zipfile.ZipFile, project, prefix: str = "",
                     *, include_sensitive: bool = False) -> dict:
    """Write ``{prefix}manifest.json`` + ``{prefix}media/...`` into an open zip.
    Returns per-model counts."""
    manifest = {
        "format": FORMAT_VERSION,
        "source_project": project.name,
        "source_project_id": project.pk,
        "include_sensitive": include_sensitive,
        "created_at": datetime.now(dt_timezone.utc).isoformat(),
        "data": {},
    }
    counts = {}
    registry = _REGISTRY + _SENSITIVE_REGISTRY if include_sensitive else _REGISTRY
    for entry in registry:
        rows = []
        for obj in _queryset(entry, project).order_by("pk").iterator():
            row = {"_id": obj.pk}
            for f in entry["fields"]:
                row[f] = getattr(obj, f)
            for fk in entry.get("fks", {}):
                row[fk] = getattr(obj, f"{fk}_id")
            for name in entry.get("files", []):
                ff = getattr(obj, name)
                if not ff:
                    continue
                token = f"{entry['key']}/{obj.pk}/{name}/{posixpath.basename(ff.name)}"
                try:
                    ff.open("rb")
                    zf.writestr(f"{prefix}media/{token}", ff.read())
                    row[f"__file__{name}"] = token
                except Exception as exc:  # noqa: BLE001
                    logger.warning("backup: could not read %s: %s", ff.name, exc)
                finally:
                    try:
                        ff.close()
                    except Exception:  # noqa: BLE001
                        pass
            rows.append(row)
        manifest["data"][entry["key"]] = rows
        counts[entry["key"]] = len(rows)
    zf.writestr(f"{prefix}manifest.json", json.dumps(manifest, cls=DjangoJSONEncoder))
    return counts


def dump_store(project, *, include_sensitive: bool = False) -> bytes:
    """Serialise ``project``'s storefront content to a .zip byte string.
    ``include_sensitive=True`` also bundles its orders/customers/payments —
    see the module docstring for who should (and shouldn't) pass that."""
    from apps.catalog.models import Product
    from apps.orders.models import Order

    n_products = Product.objects.filter(project=project, trashed_at__isnull=True).count()
    if n_products > MAX_PRODUCTS:
        raise BackupError(
            f"This store has {n_products} products — over the {MAX_PRODUCTS} backup limit."
        )
    if include_sensitive:
        n_orders = Order.objects.filter(project=project).count()
        if n_orders > MAX_ORDERS:
            raise BackupError(
                f"This store has {n_orders} orders — over the {MAX_ORDERS} backup limit."
            )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        with _consistent_read():
            _dump_store_into(zf, project, "", include_sensitive=include_sensitive)
    return buf.getvalue()


_STORE_META_FIELDS = ("name", "slug", "currency", "country", "state", "timezone",
                      "primary_domain", "is_b2b_seller")


def dump_platform() -> bytes:
    """Every store's content in one archive: ``platform.json`` plus a
    ``stores/<id>/`` folder per store (each = a normal store backup)."""
    from apps.projects.models import Project

    buf = io.BytesIO()
    index = {
        "format": FORMAT_VERSION,
        "kind": "platform",
        "created_at": datetime.now(dt_timezone.utc).isoformat(),
        "stores": [],
    }
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for project in Project.objects.all().order_by("pk").iterator():
            meta = {"id": project.pk}
            for f in _STORE_META_FIELDS:
                meta[f] = getattr(project, f, None)
            meta["feature_flags"] = project.feature_flags or {}
            skin = getattr(getattr(project, "theme_settings", None), "skin", None)
            meta["skin"] = skin.slug if skin is not None else ""
            index["stores"].append(meta)
            with _consistent_read():
                _dump_store_into(zf, project, f"stores/{project.pk}/")
        zf.writestr("platform.json", json.dumps(index, cls=DjangoJSONEncoder))
    return buf.getvalue()


# --- restore -----------------------------------------------------------

_ALLOWED_ROOTS = ("manifest.json", "platform.json", "media/", "stores/")


def _safe_zip(zf: zipfile.ZipFile) -> None:
    total = 0
    for zi in zf.infolist():
        name = zi.filename
        if name.startswith("/") or ".." in name.split("/") or "\\" in name:
            raise BackupError("Archive contains an unsafe path.")
        if not (name in _ALLOWED_ROOTS or name.startswith(("media/", "stores/"))):
            raise BackupError(f"Unexpected file in archive: {name}")
        total += zi.file_size
        if name.endswith("manifest.json") and zi.file_size > MAX_MANIFEST_BYTES:
            raise BackupError("Archive manifest is too large.")
    if total > MAX_ARCHIVE_UNCOMPRESSED:
        raise BackupError("Archive is too large to restore.")


def _wipe(project, *, include_sensitive: bool = False) -> None:
    from apps.control.starter_content import wipe_storefront_content

    wipe_storefront_content(project)
    # Not covered by wipe_storefront_content:
    apps.get_model("catalog.ProductType").objects.filter(project=project).delete()
    if include_sensitive:
        # Cascades: Order -> OrderItem/OrderStatusEvent/Payment -> Refund,
        # Customer -> CustomerAddress (and any Wishlist -- see store_backup's
        # module docstring / the review that led here).
        apps.get_model("orders.Order").objects.filter(project=project).delete()
        apps.get_model("customers.Customer").objects.filter(project=project).delete()
        apps.get_model("customers.CustomerGroup").objects.filter(project=project).delete()


def _restore_store_from(zf: zipfile.ZipFile, project, prefix: str, archive: bytes,
                        actor=None, *, include_sensitive: bool = False) -> dict:
    """Core restore: wipe ``project`` and rebuild from ``{prefix}manifest.json``
    inside the already-open, already-safety-checked ``zf``. Not atomic itself —
    the caller wraps it (per-store for a platform restore)."""
    from apps.core.services import record_audit
    from apps.core.models import AuditLog

    try:
        manifest = json.loads(zf.read(f"{prefix}manifest.json").decode("utf-8"))
    except KeyError as exc:
        raise BackupError("Archive is missing a store manifest.") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise BackupError("Archive manifest is corrupt.") from exc
    if manifest.get("format") != FORMAT_VERSION:
        raise BackupError("Unsupported backup format version.")
    data = manifest.get("data", {})
    if len(data.get("product", [])) > MAX_PRODUCTS:
        raise BackupError("Backup has too many products to restore.")

    restore_sensitive = False
    if include_sensitive and manifest.get("include_sensitive"):
        # Orders/customers/payments only come back into the store they were
        # taken from. A backup from another store still restores its
        # catalogue/CMS/theme; this store's own orders/customers are kept.
        if manifest.get("source_project_id") == project.pk:
            if len(data.get("order", [])) > MAX_ORDERS:
                raise BackupError("Backup has too many orders to restore.")
            restore_sensitive = True

    _wipe(project, include_sensitive=restore_sensitive)

    idmap: dict[str, dict[int, int]] = {}
    self_links: list[tuple] = []   # (Model, new_pk, key, fk_name, old_target_id)
    pending_files: list[tuple] = []  # (Model, new_pk, field, token)
    counts: dict[str, int] = {}

    registry = _REGISTRY + _SENSITIVE_REGISTRY if restore_sensitive else _REGISTRY
    for entry in registry:
        Model = _model(entry)
        key = entry["key"]
        idmap[key] = {}
        rows = data.get(key, [])

        if entry.get("singleton"):
            row = rows[0] if rows else None
            if row is None:
                continue
            defaults = {f: row.get(f) for f in entry["fields"]}
            obj, _ = Model.objects.update_or_create(project=project, defaults=defaults)
            for name in entry.get("files", []):
                tok = row.get(f"__file__{name}")
                if tok:
                    pending_files.append((Model, obj.pk, name, tok))
            counts[key] = 1
            continue

        for row in rows:
            kwargs = {} if entry.get("no_project") else {"project": project}
            for f in entry["fields"]:
                kwargs[f] = row.get(f)
            deferred_self = None
            skip_row = False
            for fk, target in entry.get("fks", {}).items():
                old = row.get(fk)
                if old is None:
                    kwargs[f"{fk}_id"] = None
                    continue
                if target == "SELF":
                    deferred_self = (fk, old)
                    kwargs[f"{fk}_id"] = None
                else:
                    new_id = idmap.get(target, {}).get(old)
                    # A backup taken mid-edit (dump_store reads one model
                    # after another, not one atomic snapshot before this
                    # fix -- see _consistent_read) could have a row whose
                    # FK target just isn't anywhere in this same manifest.
                    # If the model requires this FK, inserting it with a
                    # null id would violate a NOT NULL constraint and --
                    # since the whole restore is one transaction -- roll
                    # back *everything* over this one orphaned row. Drop
                    # just this row instead.
                    if new_id is None and not Model._meta.get_field(fk).null:
                        logger.warning(
                            "restore: dropping %s (old id %s) -- its %s (old id %s) "
                            "wasn't restored from this backup", key, row.get("_id"), fk, old,
                        )
                        skip_row = True
                        break
                    kwargs[f"{fk}_id"] = new_id
            if skip_row:
                continue
            obj = Model(**kwargs)
            obj.save()
            idmap[key][row["_id"]] = obj.pk
            if deferred_self:
                self_links.append((Model, obj.pk, key, deferred_self[0], deferred_self[1]))
            for name in entry.get("files", []):
                tok = row.get(f"__file__{name}")
                if tok:
                    pending_files.append((Model, obj.pk, name, tok))
        counts[key] = len(idmap[key])

    for Model, new_pk, key, fk, old_target in self_links:
        new_target = idmap[key].get(old_target)
        if new_target:
            Model.objects.filter(pk=new_pk).update(**{f"{fk}_id": new_target})

    def _load_media():
        try:
            zf2 = zipfile.ZipFile(io.BytesIO(archive))
        except zipfile.BadZipFile:
            return
        for Model, new_pk, field, token in pending_files:
            try:
                raw = zf2.read(f"{prefix}media/{token}")
            except KeyError:
                continue
            obj = Model.objects.filter(pk=new_pk).first()
            if obj is None:
                continue
            try:
                getattr(obj, field).save(posixpath.basename(token), ContentFile(raw), save=True)
            except Exception as exc:  # noqa: BLE001 — a bad image must not fail the restore
                logger.warning("restore: media for %s#%s.%s failed: %s",
                               Model.__name__, new_pk, field, exc)

    transaction.on_commit(_load_media)

    try:
        from apps.core.store_resolver import bust_project_chrome

        transaction.on_commit(lambda: bust_project_chrome(project.pk))
    except Exception:  # noqa: BLE001
        pass

    if actor is not None:
        record_audit(actor=actor, project=project, action=AuditLog.Action.UPDATE,
                     target=project, changes={"restored_from": manifest.get("source_project")})

    logger.warning("store %s restored from backup (%s): %s",
                   project.pk, manifest.get("source_project"), counts)
    return counts


def precheck_archive(archive: bytes) -> None:
    """Cheap structural checks only -- valid zip, under the size caps, has a
    store manifest. No DB writes. Callers that queue a restore onto
    apps.control.tasks.run_store_restore_task (instead of calling
    restore_store directly -- see StoreRestoreJob's docstring for why) run
    this synchronously first, so a bad upload (not a zip, a full-platform
    backup dropped on the wrong screen, a corrupt archive) still errors back
    to the browser immediately instead of silently failing in the
    background. restore_store() below repeats these same checks -- they're
    cheap next to the actual restore, so that's fine."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise BackupError("That file is not a valid .zip archive.") from exc
    _safe_zip(zf)
    if "manifest.json" not in zf.namelist():
        if "platform.json" in zf.namelist():
            raise BackupError("That's a full-platform backup — restore it from the platform dashboard.")
        raise BackupError("Archive has no manifest.json — not a store backup.")


@transaction.atomic
def restore_store(project, archive: bytes, *, actor=None,
                  include_sensitive: bool = False) -> dict:
    """Wipe ``project``'s content, then rebuild it from a :func:`dump_store` zip.
    ``include_sensitive=True`` also restores orders/customers/payments, but
    only when the archive actually has them AND they're this same store's own
    (see the module docstring) — otherwise this behaves exactly as before."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise BackupError("That file is not a valid .zip archive.") from exc
    _safe_zip(zf)
    if "manifest.json" not in zf.namelist():
        if "platform.json" in zf.namelist():
            raise BackupError("That's a full-platform backup — restore it from the platform dashboard.")
        raise BackupError("Archive has no manifest.json — not a store backup.")
    return _restore_store_from(zf, project, "", archive, actor,
                               include_sensitive=include_sensitive)


def restore_platform(archive: bytes, *, actor=None) -> dict:
    """Restore EVERY store from a :func:`dump_platform` archive. Stores are
    matched to existing ones by slug; a missing store is created. Each store is
    its own transaction — one failure doesn't abort the rest. Returns
    ``{slug: counts | {"error": msg}}``."""
    from apps.projects.models import Project

    try:
        zf = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise BackupError("That file is not a valid .zip archive.") from exc
    _safe_zip(zf)
    try:
        index = json.loads(zf.read("platform.json").decode("utf-8"))
    except KeyError as exc:
        raise BackupError("Not a full-platform backup (no platform.json).") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise BackupError("platform.json is corrupt.") from exc
    if index.get("format") != FORMAT_VERSION or index.get("kind") != "platform":
        raise BackupError("Unsupported platform backup.")

    report: dict[str, object] = {}
    for meta in index.get("stores", []):
        slug = (meta.get("slug") or "").strip()
        sid = meta.get("id")
        label = slug or f"store-{sid}"
        if not sid:
            report[label] = {"error": "no store id in backup"}
            continue
        try:
            with transaction.atomic():
                project = Project.objects.filter(slug=slug).first() if slug else None
                if project is None:
                    project = Project.objects.create(
                        name=meta.get("name") or label,
                        slug=slug or None,
                        currency=meta.get("currency") or "INR",
                        country=meta.get("country") or "IN",
                        status=Project.Status.ACTIVE,
                    )
                counts = _restore_store_from(zf, project, f"stores/{sid}/", archive, actor)
            report[label] = counts
        except Exception as exc:  # noqa: BLE001 — record and carry on
            logger.exception("platform restore: store %s failed", label)
            report[label] = {"error": str(exc)}
    logger.warning("platform restore finished: %s stores", len(report))
    return report
