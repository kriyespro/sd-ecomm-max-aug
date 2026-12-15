"""Shopfront — a full server-rendered storefront to exercise the backend.

Jinja2 + HTMX (partial swaps) + Alpine (UI state). Views read through the app
service layer, the same code the REST API uses. Guest cart via session; customer
accounts via django.contrib.auth.
"""

import json
import uuid
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db.models import F, Q, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from .render import render, render_to_string

from apps.cart import services as cart_svc
from apps.catalog.models import Product, ProductImage, Variant
from apps.catalog.variants import storefront_axes as variant_axes
from apps.categories.models import Category
from apps.checkout import services as checkout_svc
from apps.analytics import services as analytics_svc
from apps.cms.models import Page
from apps.core.services import safe_next
from apps.coupons import services as coupons_svc
from apps.credits import services as credits_svc
from apps.customers import services as customers_svc
from apps.orders.models import Order
from apps.accounts import ratelimit as login_ratelimit
from apps.referrals import services as referrals_svc
from . import whatsapp_order as wa_order
from apps.referrals.models import CommissionStatus as ReferralCommissionStatus
from apps.reviews import services as reviews_svc
from apps.reviews.models import ReviewStatus
from apps.shipping import services as ship_svc
from apps.wishlist import services as wishlist_svc

from .context import base_context, catalog_mode_enabled, current_project, get_cart

User = get_user_model()


def _htmx(request):
    return request.headers.get("HX-Request") == "true"


# --- home ---------------------------------------------------------

class HomeView(View):
    def get(self, request):
        from apps.core.store_resolver import store_chrome
        from apps.reviews.models import Review

        project = current_project(request)
        rail_size = (store_chrome(project) or {}).get("products_shown", 8) or 8

        # Only the columns _card.jinja reads — skips the description / SEO blobs.
        base = (
            Product.objects.filter(project=project, status="active", search_indexed=True)
            .only("id", "project", "slug", "title", "price", "sale_price",
                  "is_new_arrival", "rating_avg", "rating_count")
            .prefetch_related("images", "variants")
            .order_by("-created_at")
        )

        def _rail(qs):
            rows = list(qs[:rail_size])
            return rows or list(base[:rail_size])

        featured = _rail(base.filter(is_featured=True))
        new_arrivals = _rail(base.filter(is_new_arrival=True))

        # tile grid: active categories with a live product, each with one
        # representative image. ``home_row`` buckets each into the below-hero
        # row (default), the above-hero row, both, or neither.
        cats = list(
            Category.objects.filter(
                project=project, is_active=True,
                products__status="active", products__search_indexed=True,
            )
            .exclude(home_row="none")
            .only("id", "name", "slug", "image", "home_row")
            .distinct().order_by("order", "name")[:40]
        )
        # One query for a representative photo per image-less category, instead
        # of one query per tile.
        need_img = [c.id for c in cats if not c.image]
        borrowed = {}
        if need_img:
            for cid, img in (
                ProductImage.objects.filter(
                    product__project=project, product__category_id__in=need_img,
                    product__status="active", product__search_indexed=True,
                )
                .order_by("product__category_id", "-is_primary", "-product__created_at")
                .values_list("product__category_id", "image")
            ):
                borrowed.setdefault(cid, img)

        tiles = []          # below the hero — used by every skin
        tiles_top = []      # above the hero — Botanica 3.0
        for cat in cats:
            if cat.image:
                tile_img = cat.image.url
            elif borrowed.get(cat.id):
                tile_img = default_storage.url(borrowed[cat.id])
            else:
                tile_img = None
            tile = {"category": cat, "image": tile_img}
            if cat.home_row in ("below", "both"):
                tiles.append(tile)
            if cat.home_row in ("top", "both"):
                tiles_top.append(tile)
        # No further cap here — each skin's home.jinja shows the first 8 and
        # puts any rest on a horizontal-scroll slider (see category_row()).

        testimonials = list(
            Review.objects.filter(project=project, status=ReviewStatus.APPROVED)
            .exclude(body="").select_related("product")
            .order_by("-rating", "-created_at")[:3]
        )

        ctx = base_context(
            request, project,
            featured=featured, new_arrivals=new_arrivals,
            cat_tiles=tiles, cat_tiles_top=tiles_top, testimonials=testimonials,
            stock_map=_stock_map(featured + new_arrivals),
        )
        request._seo = {"type": "home"}
        return render(request, "shopfront/home.jinja", ctx)


# --- catalog -----------------------------------------------------

class ShopView(View):
    per_page = 12

    def get(self, request):
        project = current_project(request)
        qs = (
            Product.objects.filter(project=project, status="active", search_indexed=True)
            .only("id", "project", "slug", "title", "price", "sale_price",
                  "is_new_arrival", "rating_avg", "rating_count")
            .prefetch_related("images", "variants")
        )
        f = request.GET
        cat = f.get("category", "").strip()
        if cat:
            qs = qs.filter(category__slug=cat)
        q = f.get("q", "").strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(short_description__icontains=q))
        for key, lookup in (("min", "price__gte"), ("max", "price__lte")):
            raw = f.get(key, "").strip()
            if raw:
                try:
                    qs = qs.filter(**{lookup: Decimal(raw)})
                except Exception:  # noqa: BLE001
                    pass
        sort = f.get("sort", "new")
        qs = {
            "new": qs.order_by("-created_at"),
            "price_asc": qs.order_by("price"),
            "price_desc": qs.order_by("-price"),
            "rating": qs.order_by("-rating_avg", "-rating_count"),
            "name": qs.order_by("title"),
        }.get(sort, qs.order_by("-created_at"))

        page = Paginator(qs, self.per_page).get_page(f.get("page"))
        category_obj = (
            Category.objects.filter(project=project, slug=cat, is_active=True).first()
            if cat else None
        )
        ctx = base_context(
            request, project,
            page_obj=page, products=page.object_list,
            active_category=cat, category=category_obj, query=q, sort=sort,
            price_min=f.get("min", ""), price_max=f.get("max", ""),
            all_categories=Category.objects.filter(project=project, is_active=True),
            result_count=page.paginator.count,
            stock_map=_stock_map(page.object_list),
        )
        if _htmx(request):
            return render(request, "shopfront/partials/_grid.jinja", {**ctx, "is_fragment": True})

        filtered = bool(q or f.get("min") or f.get("max") or f.get("page") or sort not in ("", "new"))
        if category_obj is not None:
            request._seo = {
                "type": "category", "obj": category_obj, "noindex": filtered,
                "crumbs": [("Home", "/"), ("Shop", "/shop/"),
                           (category_obj.name, f"/c/{category_obj.slug}/")],
            }
        else:
            request._seo = {"type": "shop", "noindex": filtered}
        return render(request, "shopfront/shop.jinja", ctx)


class CategoryView(ShopView):
    """Canonical per-category URL — ``/c/<slug>/`` — reusing the shop listing."""

    def get(self, request, slug):
        project = current_project(request)
        # Unlike the generic ``/shop/?category=`` filter (a legitimate "no
        # results" state), an unknown slug on the canonical ``/c/<slug>/`` URL
        # used to fall through to the same 200 empty-grid page — a soft-404
        # (stale link, typo, deleted category) that search engines would
        # crawl and could index as thin content.
        if not Category.objects.filter(project=project, slug=slug, is_active=True).exists():
            raise Http404
        request.GET = request.GET.copy()
        request.GET["category"] = slug
        return super().get(request)


# --- product -----------------------------------------------------

def _available(product):
    agg = product.inventory_items.aggregate(a=Sum(F("quantity") - F("reserved")))
    return agg["a"]


def _stock_map(products):
    """``{product_id: available_qty}`` for a list/queryset of products, in
    one query — the bulk form of ``_available()`` for a card grid (so a
    skin's card can show a cheap, N+1-free "Sold out" state instead of
    hitting inventory per card). A product absent from the dict has no
    ``InventoryItem`` rows at all, i.e. stock isn't tracked for it — same
    "untracked = always available" convention as the PDP's ``avail``."""
    from apps.inventory.models import InventoryItem

    ids = [p.id for p in products]
    if not ids:
        return {}
    rows = (
        InventoryItem.objects.filter(product_id__in=ids)
        .values("product_id")
        .annotate(avail=Sum(F("quantity") - F("reserved")))
    )
    return {r["product_id"]: r["avail"] for r in rows}


def _rating_breakdown(reviews_qs):
    counts = {5: 0, 4: 0, 3: 0, 2: 0, 1: 0}
    total = 0
    for r in reviews_qs.values_list("rating", flat=True):
        counts[r] = counts.get(r, 0) + 1
        total += 1
    return [
        {"stars": s, "count": counts[s], "pct": (counts[s] * 100 // total) if total else 0}
        for s in (5, 4, 3, 2, 1)
    ], total


class ProductView(View):
    def get(self, request, slug):
        from datetime import timedelta

        from django.utils import timezone

        from apps.shipping.models import ShippingMethod

        project = current_project(request)
        product = get_object_or_404(
            Product.objects.select_related("brand", "category").prefetch_related(
                "images", "variants__attribute_values__attribute", "variants__images"
            ),
            project=project, slug=slug, status="active",
        )
        related = list(
            Product.objects.filter(project=project, status="active", category=product.category)
            .exclude(pk=product.pk)
            .select_related("brand", "category").prefetch_related("images", "variants")[:5]
        )

        # recently viewed (session) — only maintained once the visitor already
        # has a session, so a fresh anonymous PDP hit stays cookie-free / edge
        # cacheable.
        recent = [slug]
        if request.session.session_key:
            recent += [s for s in request.session.get("recent_slugs", []) if s != slug]
            request.session["recent_slugs"] = recent[:10]
            request.session.modified = True
        rv_slugs = recent[1:7]
        rv_map = {
            p.slug: p for p in Product.objects.filter(
                project=project, slug__in=rv_slugs, status="active"
            ).select_related("brand", "category").prefetch_related("images", "variants")
        }
        recently_viewed = [rv_map[s] for s in rv_slugs if s in rv_map]

        # delivery estimate from the cheapest active method
        method = (
            ShippingMethod.objects.filter(project=project, is_active=True)
            .order_by("base_rate").first()
        )
        delivery = None
        if method:
            now = timezone.localdate()
            delivery = {
                "min": now + timedelta(days=method.min_days),
                "max": now + timedelta(days=method.max_days),
                "label": method.estimate_label(),
                "free_over": method.free_over,
            }

        reviews_qs = product.reviews.filter(status=ReviewStatus.APPROVED)
        breakdown, review_total = _rating_breakdown(reviews_qs)

        active_variants = [v for v in product.variants.all() if v.is_active]

        # The product itself may carry no photos of its own (seller only
        # shot each Size/Colour combo) — fall back to the first combo that
        # has any, so the page never shows a bare placeholder when real
        # photos exist, just under the wrong owner.
        own_images = list(product.images.all())
        fallback_gallery = []
        if not own_images:
            for v in active_variants:
                gallery = [im.image.url for im in v.images.all()]
                if gallery:
                    fallback_gallery = gallery
                    break

        ctx = base_context(
            request, project,
            product=product,
            # reuse the prefetched variants instead of re-querying
            variants=active_variants,
            variant_options=variant_axes(active_variants),
            fallback_gallery=fallback_gallery,
            reviews=reviews_qs,
            rating_breakdown=breakdown,
            review_total=review_total,
            related=related,
            recently_viewed=recently_viewed,
            delivery=delivery,
            available=_available(product),
        )
        request._tracking = ("ViewContent", {
            "content_ids": [product.sku or str(product.pk)],
            "content_name": product.title,
            "content_type": "product",
            "value": float(product.sale_price or product.price or 0),
            "currency": project.currency,
        })
        _crumbs = [("Home", "/"), ("Shop", "/shop/")]
        if product.category_id:
            _crumbs.append((product.category.name, f"/c/{product.category.slug}/"))
        _crumbs.append((product.title, f"/p/{product.slug}/"))
        _seo_image = own_images[0].image.url if own_images else (fallback_gallery[0] if fallback_gallery else "")
        request._seo = {
            "type": "product", "obj": product, "crumbs": _crumbs,
            "available": ctx.get("available"),
            "image": _seo_image,
            "catalog_mode": catalog_mode_enabled(project),
        }
        return render(request, "shopfront/product.jinja", ctx)


class QuickView(View):
    def get(self, request, slug):
        project = current_project(request)
        product = get_object_or_404(
            Product.objects.select_related("category", "brand").prefetch_related("images", "variants"),
            project=project, slug=slug, status="active",
        )
        return render(request, "shopfront/partials/_quickview.jinja", base_context(
            request, project, product=product,
            variants=list(product.variants.filter(is_active=True)),
            available=_available(product),
        ))


class SearchSuggestView(View):
    def get(self, request):
        project = current_project(request)
        q = request.GET.get("q", "").strip()
        results = []
        if len(q) >= 2:
            results = list(
                Product.objects.filter(project=project, status="active", search_indexed=True)
                .filter(Q(title__icontains=q) | Q(sku__icontains=q))
                .prefetch_related("images")[:6]
            )
        return render(request, "shopfront/partials/_suggest.jinja",
                      base_context(request, project, suggestions=results, query=q))


class ReviewSubmitView(View):
    def post(self, request, slug):
        project = current_project(request)
        product = get_object_or_404(Product, project=project, slug=slug)
        try:
            reviews_svc.submit_review(
                project=project, product=product,
                author_name=request.POST.get("author_name", "").strip(),
                author_email=request.POST.get("author_email", "").strip(),
                rating=int(request.POST.get("rating") or 0),
                title=request.POST.get("title", "").strip(),
                body=request.POST.get("body", "").strip(),
            )
            ok, msg = True, "Thanks — your review is awaiting moderation."
        except (reviews_svc.ReviewError, ValueError) as exc:
            ok, msg = False, str(exc)
        reviews_qs = product.reviews.filter(status=ReviewStatus.APPROVED)
        breakdown, total = _rating_breakdown(reviews_qs)
        ctx = base_context(
            request, project, product=product,
            reviews=reviews_qs, rating_breakdown=breakdown, review_total=total,
            review_ok=ok, review_msg=msg,
        )
        return render(request, "shopfront/partials/_reviews.jinja", ctx)


# --- cart --------------------------------------------------------

class CartView(View):
    def get(self, request):
        project = current_project(request)
        return render(request, "shopfront/cart.jinja", base_context(request, project))


class CartAddView(View):
    def post(self, request):
        project = current_project(request)
        if catalog_mode_enabled(project):
            raise Http404
        cart = get_cart(request, project, create=True)
        product = get_object_or_404(Product, project=project, slug=request.POST.get("product"), status="active")
        variant = None
        if request.POST.get("variant"):
            variant = get_object_or_404(Variant, product=product, pk=request.POST["variant"])
        qty = max(1, int(request.POST.get("quantity") or 1))
        cart_svc.add_to_cart(cart=cart, product=product, variant=variant, quantity=qty)
        # Never edge-cached (cart mutations always hit origin), so this is a
        # reliable server-side count -- no beacon needed for this step.
        analytics_svc.record_event(project, "add_to_cart")
        if request.POST.get("buy_now"):
            resp = HttpResponse(status=204)
            resp["HX-Redirect"] = reverse("shopfront:checkout")
            return resp
        request._tracking = ("AddToCart", {
            "content_ids": [(variant.sku if (variant and variant.sku) else None)
                             or product.sku or str(product.pk)],
            "content_name": product.title,
            "content_type": "product",
            "value": float(product.sale_price or product.price or 0) * qty,
            "currency": project.currency,
        })
        resp = render(request, "shopfront/partials/_cart_fragments.jinja",
                      base_context(request, project))
        resp["HX-Trigger"] = json.dumps({
            "toast": {"msg": f"Added — {product.title}", "kind": "success"},
            "cart-open": True,
        })
        return resp


def _cart_mutation_response(request, project):
    ctx = base_context(request, project)
    which = request.POST.get("view", "page")
    tmpl = "shopfront/partials/_cart_drawer.jinja" if which == "drawer" else "shopfront/partials/_cart_page.jinja"
    body = render_to_string(tmpl, ctx, request)
    badge = render_to_string("shopfront/partials/_cart_fragments.jinja", ctx, request)
    return HttpResponse(body + badge)


class CartUpdateView(View):
    def post(self, request):
        project = current_project(request)
        cart = get_cart(request, project, create=True)
        item = cart.items.filter(pk=request.POST.get("item")).first()
        if item is not None:
            cart_svc.set_quantity(cart=cart, item=item, quantity=int(request.POST.get("quantity") or 0))
        return _cart_mutation_response(request, project)


class CartRemoveView(View):
    def post(self, request):
        project = current_project(request)
        cart = get_cart(request, project, create=True)
        item = cart.items.filter(pk=request.POST.get("item")).first()
        if item is not None:
            cart_svc.remove_item(cart=cart, item=item)
        return _cart_mutation_response(request, project)


class CartDrawerView(View):
    def get(self, request):
        project = current_project(request)
        return render(request, "shopfront/partials/_cart_drawer.jinja", base_context(request, project))


# --- checkout ---------------------------------------------------

def _address(post):
    return {k: post.get(k, "").strip() for k in
            ("name", "line1", "line2", "city", "state", "postal_code", "country", "phone")}


def _checkout_payment_providers(project):
    """Radio options for the checkout payment section: every gateway the store
    has enabled, plus COD unless it was explicitly switched off. ``manual`` is
    staff-only and never shown."""
    from apps.payments import services as payments

    out = []
    for cfg in payments.enabled_provider_configs(project):
        if cfg.provider == "manual":
            continue
        out.append({"key": cfg.provider, "label": cfg.label})
    # Online gateways first, Cash on delivery last.
    out.sort(key=lambda p: p["key"] == "cod")
    wa = wa_order.ordering_profile(project)
    if wa:
        option = {"key": wa_order.WHATSAPP_METHOD, "label": "Order on WhatsApp"}
        # WhatsApp-only store: it is the single option. Otherwise it sits last.
        out = [option] if wa.whatsapp_only else out + [option]
    return out


def _available_credit(request, project):
    """This shopper's current store-credit balance, or 0 for a guest (no
    account to look one up against before the order — and thus the
    Customer row — exists)."""
    if not request.user.is_authenticated:
        return Decimal("0")
    from apps.customers.models import Customer

    account = Customer.objects.filter(
        project=project, email__iexact=request.user.email,
    ).values_list("credit_account__balance", flat=True).first()
    return account or Decimal("0")


class CheckoutView(View):
    def get(self, request):
        project = current_project(request)
        if catalog_mode_enabled(project):
            raise Http404
        ctx = base_context(request, project)
        cart = ctx["cart"]
        if not cart.items.exists():
            return redirect("shopfront:cart")
        ctx["payment_providers"] = _checkout_payment_providers(project)
        ctx["available_credit"] = _available_credit(request, project)
        from apps.payments import services as payments_svc
        _, ctx["cod_advance_amount"] = payments_svc.cod_advance_plan(project)
        # "/checkout" is in _PRIVATE_PATHS (never edge-cached), so this is a
        # reliable server-side count -- no beacon needed for this step.
        analytics_svc.record_event(project, "checkout_started")
        request._tracking = ("InitiateCheckout", {
            "value": float(cart.subtotal or 0),
            "currency": project.currency,
            "num_items": cart.item_count,
            "content_ids": [
                (i.product.sku or str(i.product_id)) for i in cart.items.all()
            ],
        })
        return render(request, "shopfront/checkout.jinja", ctx)

    def post(self, request):
        project = current_project(request)
        if catalog_mode_enabled(project):
            raise Http404
        cart = get_cart(request, project, create=True)
        if not cart.items.exists():
            return redirect("shopfront:cart")
        address = _address(request.POST)
        coupon = request.POST.get("coupon_code", "").strip()
        use_store_credit = request.POST.get("use_store_credit") == "1"
        method_id = request.POST.get("shipping_method", "").strip()

        # validate the coupon up-front so a bad code never leaves an order behind
        if coupon:
            try:
                coupons_svc.validate_coupon(
                    project=project, code=coupon, subtotal=cart.subtotal,
                    customer_email=request.POST.get("email", "").strip(),
                )
            except coupons_svc.CouponError as exc:
                messages.error(request, str(exc))
                return redirect("shopfront:checkout")

        method_key = (request.POST.get("payment_method") or "cod").strip()
        wa_profile = wa_order.ordering_profile(project)
        if wa_profile and wa_profile.whatsapp_only:
            method_key = wa_order.WHATSAPP_METHOD
        use_whatsapp = method_key == wa_order.WHATSAPP_METHOD
        if use_whatsapp and not wa_profile:
            messages.error(request, "That payment method is not available.")
            return redirect("shopfront:checkout")
        # A gateway (Razorpay) needs the final amount — shipping included — before
        # its remote order is created, so create the order first with no payment,
        # price shipping onto it, then initiate the gateway payment.
        gateway = method_key not in ("cod", "manual", "upi") and not use_whatsapp
        cod_advance_provider, cod_advance_amount = (None, None)
        cod_advance_offline = False
        if method_key == "cod" and not use_whatsapp:
            from apps.payments import services as payments_svc
            from apps.payments.models import Provider as PayProvider
            cod_advance_provider, cod_advance_amount = payments_svc.cod_advance_plan(project)
            if cod_advance_provider == PayProvider.UPI:
                # Direct UPI is never client-verified -- a staff member
                # confirms it arrived, same as plain UPI checkout today.
                # No client widget, so this skips the gateway/checkout_pay path.
                cod_advance_offline = True
            elif cod_advance_provider:
                # A COD advance via a real gateway is collected exactly like a
                # normal gateway payment (small amount, online) -- reuse that
                # whole response path below.
                gateway = True

        shipping_method = None
        if method_id:
            shipping_method = (
                project.shippingmethods.filter(pk=method_id).first()
                if hasattr(project, "shippingmethods") else None
            )
            if shipping_method is None:
                from apps.shipping.models import ShippingMethod
                shipping_method = ShippingMethod.objects.filter(project=project, pk=method_id).first()

        try:
            order, payment_ctx = checkout_svc.complete_checkout(
                project=project, cart=cart,
                email=request.POST.get("email", "").strip(),
                phone=address["phone"], shipping_address=address,
                customer_note=request.POST.get("customer_note", "").strip(),
                coupon_code=coupon or None,
                payment_method=None if (gateway or use_whatsapp or cod_advance_offline) else method_key,
                cod=(method_key == "cod" and not use_whatsapp),
                user=request.user if request.user.is_authenticated else None,
                shipping_method=shipping_method,
                use_store_credit=use_store_credit,
            )
        except checkout_svc.CheckoutError as exc:
            messages.error(request, str(exc))
            return redirect("shopfront:checkout")

        referrals_svc.attribute_order(order, request.COOKIES.get(_REF_COOKIE))
        if use_whatsapp:
            # No payment row: the seller confirms the order and agrees payment
            # over WhatsApp. (Orders without payments are never auto-cancelled.)
            Order.objects.filter(pk=order.pk).update(admin_note="Placed via WhatsApp checkout")

        placed = request.session.get("shopfront_orders", [])
        request.session["shopfront_orders"] = list({*placed, order.number})
        request.session.modified = True

        if cod_advance_offline:
            from apps.payments import services as payments

            order.refresh_from_db()
            # A coupon/store-credit applied after the advance was quoted can
            # drop grand_total below the store's configured advance -- never
            # collect more online than the order is actually worth.
            advance = min(cod_advance_amount, order.grand_total)
            order.cod_balance_due = order.grand_total - advance
            order.save(update_fields=["cod_balance_due", "updated_at"])
            payments.record_offline_payment(
                order=order, provider_key="upi", amount=advance,
                actor=request.user if request.user.is_authenticated else None,
            )
            return redirect("shopfront:order", number=order.number)

        if gateway:
            from apps.payments import services as payments

            order.refresh_from_db()
            provider_key = cod_advance_provider or method_key
            amount = None
            if cod_advance_provider:
                amount = min(cod_advance_amount, order.grand_total)
                order.cod_balance_due = order.grand_total - amount
                order.save(update_fields=["cod_balance_due", "updated_at"])
            try:
                payment, client_params = payments.initiate_payment(
                    order=order, provider_key=provider_key, amount=amount,
                    actor=request.user if request.user.is_authenticated else None,
                )
            except payments.PaymentError as exc:
                messages.error(
                    request,
                    f"{exc} Order {order.number} was placed — you can pay for it from the order page.",
                )
                return redirect("shopfront:order", number=order.number)
            ctx = base_context(request, project)
            ctx.update(
                order=order,
                pay=client_params,
                payment_id=payment.pk,
                order_url=reverse("shopfront:order", kwargs={"number": order.number}),
                verify_url=reverse("payments:verify"),
            )
            return render(request, "shopfront/checkout_pay.jinja", ctx)

        if use_whatsapp:
            return redirect(reverse("shopfront:order", kwargs={"number": order.number}) + "?wa=1")
        return redirect("shopfront:order", number=order.number)


class ShippingQuoteView(View):
    def post(self, request):
        project = current_project(request)
        cart = get_cart(request, project, create=True)
        a = _address(request.POST)
        methods = ship_svc.available_methods(
            project=project,
            address={"country": a["country"] or "IN", "state": a["state"], "postal_code": a["postal_code"]},
            subtotal=cart.subtotal, weight=Decimal("0"),
            cod=(request.POST.get("payment_method") == "cod"),
        )
        return render(request, "shopfront/partials/_shipping_methods.jinja",
                      base_context(request, project, shipping_methods=methods))


class CouponPreviewView(View):
    def post(self, request):
        project = current_project(request)
        cart = get_cart(request, project, create=True)
        code = request.POST.get("coupon_code", "").strip()
        discount, msg, ok = Decimal("0"), "", False
        if code:
            try:
                coupon = coupons_svc.validate_coupon(
                    project=project, code=code, subtotal=cart.subtotal,
                    customer_email=(request.user.email if request.user.is_authenticated else ""),
                )
                discount = coupons_svc.quote_discount(
                    coupon, order_items=list(cart.items.select_related("product")),
                    subtotal=cart.subtotal,
                )
                ok, msg = True, f"Coupon applied — you save {discount}"
            except coupons_svc.CouponError as exc:
                msg = str(exc)
        ctx = base_context(request, project, coupon_code=code, coupon_ok=ok,
                           coupon_msg=msg, coupon_discount=discount)
        return render(request, "shopfront/partials/_checkout_summary.jinja", ctx)


def _order_access_allowed(request, project, number):
    allowed = number in request.session.get("shopfront_orders", [])
    if request.user.is_authenticated:
        allowed = allowed or Order.objects.filter(
            project=project, number=number, email__iexact=request.user.email
        ).exists()
    return allowed


class OrderView(View):
    def get(self, request, number):
        project = current_project(request)
        if not _order_access_allowed(request, project, number):
            raise Http404
        order = get_object_or_404(Order.objects.prefetch_related("items"), project=project, number=number)
        order.can_retry_payment = (
            order.status == "pending" and order.payment_status != "paid"
            and order.payments.exclude(provider__in=("cod", "manual", "upi")).exists()
        )
        # Not cached onto `order` -- that name collides with the reverse
        # OneToOneField accessor ReturnRequest.order defines on this model.
        existing_return_request = getattr(order, "return_request", None)
        can_request_return = False
        if order.status == "delivered" and existing_return_request is None:
            from django.utils import timezone

            from apps.returns import services as returns_svc

            delivered = returns_svc.delivered_at(order)
            can_request_return = (
                delivered is not None
                and timezone.now() - delivered <= timezone.timedelta(days=returns_svc.RETURN_WINDOW_DAYS)
            )
        upi = _upi_panel(project, order)
        upi_state = _upi_state(order)
        request._tracking = ("Purchase", {
            "value": float(order.grand_total or 0),
            "currency": order.currency,
            "num_items": sum(i.quantity for i in order.items.all()),
            "content_ids": [(i.sku or str(i.product_id)) for i in order.items.all()],
            "content_type": "product",
            "order_id": order.number,
        }, order.number)
        ctx = base_context(request, project, order=order, upi=upi, upi_state=upi_state,
                           return_request=existing_return_request, can_request_return=can_request_return,
                           **_order_page_extras(order))
        # Offer the hand-off while the order has no payment attempt (WhatsApp
        # orders are saved payment-less); ?wa=1 means "just placed, open it".
        wa_profile = wa_order.ordering_profile(project)
        if wa_profile and order.status == "pending" and not order.payments.exists():
            ctx["wa_order_url"] = wa_order.build_link(wa_profile, order, project.name)
            ctx["wa_auto_open"] = request.GET.get("wa") == "1"
        return render(request, "shopfront/order.jinja", ctx)


def _upi_panel(project, order):
    """Everything the order page needs to show "pay by UPI": the owner's UPI ID,
    their uploaded QR (or one generated from the UPI link), a tap-to-pay link
    and the payment awaiting a reference. ``None`` unless a UPI payment is
    still pending on this order."""
    if order.payment_status == "paid":
        return None
    payment = order.payments.filter(provider="upi", status="pending").order_by("-created_at").first()
    if payment is None:
        return None
    from apps.payments import services as payments

    try:
        provider, config = payments.get_provider(project, "upi")
    except payments.PaymentError:
        return None
    if not provider.upi_id:
        return None
    link = provider.intent_url(amount=order.grand_total, order_number=order.number, currency=order.currency)
    qr_url = config.qr_image.url if config.qr_image else ""
    qr_svg = "" if qr_url else _qr_data_uri(link)
    return {
        "payment": payment,
        "upi_id": provider.upi_id,
        "payee_name": provider.payee_name,
        "link": link,
        "qr_url": qr_url,
        "qr_svg": qr_svg,
        "utr": payment.provider_payment_id,
    }


_TIMELINE_LABEL = {"status": "Order {}", "payment": "Payment {}", "fulfillment": "Delivery {}"}


def _order_page_extras(order):
    """Customer-facing pieces of the thank-you page: payment method, and the
    status timeline (newest first). Staff ``note`` events are internal — never
    shown to the shopper."""
    payment = order.payments.order_by("-created_at").first()
    timeline = []
    for e in order.events.exclude(kind="note").order_by("-created_at", "-id"):
        fmt = _TIMELINE_LABEL.get(e.kind)
        if not fmt or not e.to_value:
            continue
        timeline.append({"label": fmt.format(e.to_value.replace("_", " ")).capitalize(), "at": e.created_at})
    return {
        "pay_provider": payment.provider if payment else "",
        "pay_method": payment.get_provider_display() if payment else "",
        "timeline": timeline,
    }


def _upi_state(order):
    """Banner state for the order page: ``pending`` (orange) until the owner
    captures the payment, then ``paid`` (green). ``None`` for non-UPI orders."""
    payment = order.payments.filter(provider="upi").exclude(status__in=("failed", "cancelled")).order_by("-created_at").first()
    if payment is None:
        return None
    if payment.status in ("paid", "partially_refunded", "refunded"):
        return {"state": "paid", "utr": payment.provider_payment_id}
    if payment.status == "pending":
        return {"state": "pending", "utr": payment.provider_payment_id}
    return None


def _qr_data_uri(text):
    import base64
    import io

    try:
        import qrcode
        import qrcode.image.svg

        buf = io.BytesIO()
        qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2).save(buf)
        return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:  # noqa: BLE001 - QR is a convenience; UPI ID + link still work
        return ""


class OrderUpiReferenceView(View):
    """Shopper submits the UTR after paying by UPI. Stored for the owner to
    verify and capture — never settles the order itself."""

    def post(self, request, number):
        project = current_project(request)
        if not _order_access_allowed(request, project, number):
            raise Http404
        order = get_object_or_404(Order, project=project, number=number)
        payment = order.payments.filter(provider="upi", status="pending").order_by("-created_at").first()
        if payment is None:
            messages.error(request, "No UPI payment is waiting on this order.")
            return redirect("shopfront:order", number=number)
        from apps.payments import services as payments

        try:
            payments.submit_upi_reference(payment=payment, utr=request.POST.get("utr", ""))
            messages.success(request, "Thanks — we'll confirm your payment shortly.")
        except payments.PaymentError as exc:
            messages.error(request, str(exc))
        return redirect("shopfront:order", number=number)


class OrderPayRetryView(View):
    """A gateway attempt failed (or the shopper closed the checkout modal)
    right after ``place_order`` created the order — the checkout flow's own
    error message says "you can pay for it from the order page", so that page
    needs an actual way to do that instead of just a static receipt."""

    def post(self, request, number):
        project = current_project(request)
        if not _order_access_allowed(request, project, number):
            raise Http404
        order = get_object_or_404(Order, project=project, number=number)

        gateway_keys = [
            p["key"] for p in _checkout_payment_providers(project)
            if p["key"] not in ("cod", "manual", "upi")
        ]
        can_retry = (
            order.status == "pending" and order.payment_status != "paid"
            and order.payments.exclude(provider__in=("cod", "manual", "upi")).exists()
        )
        if not can_retry or not gateway_keys:
            messages.error(request, "This order can no longer be paid online.")
            return redirect("shopfront:order", number=number)

        from apps.payments import services as payments

        try:
            payment, client_params = payments.initiate_payment(
                order=order, provider_key=gateway_keys[0],
                actor=request.user if request.user.is_authenticated else None,
            )
        except payments.PaymentError as exc:
            messages.error(request, str(exc))
            return redirect("shopfront:order", number=number)

        ctx = base_context(request, project)
        ctx.update(
            order=order, pay=client_params, payment_id=payment.pk,
            order_url=reverse("shopfront:order", kwargs={"number": order.number}),
            verify_url=reverse("payments:verify"),
        )
        return render(request, "shopfront/checkout_pay.jinja", ctx)


# --- account ---------------------------------------------------

class AccountView(View):
    def get(self, request):
        project = current_project(request)
        ctx = base_context(request, project)
        ctx["referral_program"] = referrals_svc.active_program(project)
        if request.user.is_authenticated:
            ctx["orders"] = Order.objects.filter(
                project=project, email__iexact=request.user.email
            ).order_by("-created_at")[:20]
            customer = customers_svc.get_or_create_customer(
                project=project, email=request.user.email, user=request.user
            )
            wl = wishlist_svc.get_or_create_wishlist(project=project, customer=customer)
            ctx["wishlist_items"] = [
                w.product for w in wl.items
                .select_related("product", "product__brand", "product__category")
                .prefetch_related("product__images")
            ]
            account = getattr(customer, "credit_account", None)
            ctx["credit_balance"] = account.balance if account else Decimal("0")
            if account:
                ctx["credit_entries"] = account.entries.all()[:20]
            ctx["loyalty_tier"] = credits_svc.tier_for(project, customer)
            ctx["loyalty_next_tier"] = credits_svc.next_tier_for(project, customer)
        return render(request, "shopfront/account.jinja", ctx)


class GiftCardRedeemView(View):
    def post(self, request):
        if not request.user.is_authenticated:
            return redirect("shopfront:login")
        project = current_project(request)
        customer = customers_svc.get_or_create_customer(
            project=project, email=request.user.email, user=request.user
        )
        try:
            value = credits_svc.redeem_gift_card(
                project=project, customer=customer, code=request.POST.get("code", ""),
            )
        except credits_svc.CreditError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f"{value} store credit added to your account.")
        return redirect("shopfront:account")


class ReturnRequestView(View):
    def post(self, request, number):
        project = current_project(request)
        if not _order_access_allowed(request, project, number):
            raise Http404
        order = get_object_or_404(Order, project=project, number=number)
        customer = None
        if request.user.is_authenticated:
            customer = customers_svc.get_or_create_customer(
                project=project, email=request.user.email, user=request.user
            )
        from apps.returns import services as returns_svc

        try:
            returns_svc.request_return(
                order=order, customer=customer, kind=request.POST.get("kind", "return"),
                reason=request.POST.get("reason", ""), note=request.POST.get("note", ""),
            )
        except returns_svc.ReturnError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Your request has been sent to the store.")
        return redirect("shopfront:order", number=number)


class ReferralDashboardView(View):
    """A signed-in customer's own referral dashboard -- code, link, clicks,
    orders and commission by status. Shows a "become a referrer" CTA
    instead when the program is on but they haven't joined yet, or a plain
    notice when the store hasn't turned the program on at all."""

    def get(self, request):
        project = current_project(request)
        ctx = base_context(request, project)
        ctx["referral_program"] = referrals_svc.active_program(project)
        if request.user.is_authenticated:
            referrer = referrals_svc.referrer_for(project, request.user)
            ctx["referrer"] = referrer
            if referrer is not None:
                commissions = referrer.commissions.all()
                ctx["clicks"] = referrer.clicks.count()
                ctx["orders"] = commissions.count()
                ctx["sales"] = commissions.aggregate(s=Sum("order_amount"))["s"] or 0
                ctx["commission_total"] = commissions.aggregate(s=Sum("commission_amount"))["s"] or 0
                ctx["pending"] = commissions.filter(
                    status=ReferralCommissionStatus.PENDING
                ).aggregate(s=Sum("commission_amount"))["s"] or 0
                ctx["approved"] = commissions.filter(
                    status=ReferralCommissionStatus.APPROVED
                ).aggregate(s=Sum("commission_amount"))["s"] or 0
                ctx["paid"] = commissions.filter(
                    status=ReferralCommissionStatus.PAID
                ).aggregate(s=Sum("commission_amount"))["s"] or 0
                ctx["recent_commissions"] = (
                    commissions.select_related("order").order_by("-created_at")[:20]
                )
        return render(request, "shopfront/referrals.jinja", ctx)


class ReferralJoinView(View):
    def post(self, request):
        project = current_project(request)
        if not request.user.is_authenticated:
            return redirect("shopfront:login")
        if referrals_svc.active_program(project) is not None:
            referrals_svc.become_referrer(project, request.user)
        return redirect("shopfront:referrals")


def _storefront_username(email, project):
    """Internal, never-shown username for a per-store shopper login — lets the
    same email address hold an independent account (and password) at every
    store, instead of one login shared platform-wide."""
    return f"{email.strip().lower()}::store{project.pk}"


def _resolve_storefront_user(email, project):
    """The account to authenticate against email+project: this store's own
    scoped account if one exists, else the pre-existing (legacy, unscoped)
    global account — accounts created before per-store signup shipped keep
    working everywhere they always did. Returns ``None`` if neither exists."""
    email = (email or "").strip().lower()
    scoped = User.objects.filter(username=_storefront_username(email, project)).first()
    if scoped is not None:
        return scoped
    return User.objects.filter(username__iexact=email).first()


class LoginView(View):
    def post(self, request):
        email = request.POST.get("email", "").strip()
        if login_ratelimit.is_locked(request, email):
            messages.error(request, login_ratelimit.LOCK_MESSAGE)
            return redirect(safe_next(request, request.POST.get("next"), "shopfront:account"))
        project = current_project(request)
        candidate = _resolve_storefront_user(email, project)
        username = candidate.username if candidate is not None else email
        user = authenticate(request, username=username, password=request.POST.get("password", ""))
        if user is None:
            login_ratelimit.record_failure(request, email)
            messages.error(request, "Invalid email or password.")
        else:
            login_ratelimit.clear(request, email)
            session_key = request.session.session_key
            login(request, user)
            cart_svc.merge_session_cart_into_user(
                project=project, user=user, session_key=session_key,
            )
            messages.success(request, "Signed in.")
        return redirect(safe_next(request, request.POST.get("next"), "shopfront:account"))


class RegisterView(View):
    # Neutral copy on every path so the form can't be used to probe which email
    # addresses already have an account.
    _NEUTRAL = ("Check your inbox — if that address is new you can sign in now; "
                "otherwise use your existing password.")

    def post(self, request):
        project = current_project(request)
        email = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")
        if login_ratelimit.signup_is_locked(request, project):
            messages.error(request, login_ratelimit.SIGNUP_LOCK_MESSAGE)
            return redirect("shopfront:account")
        if login_ratelimit.is_locked(request, email):
            messages.error(request, login_ratelimit.LOCK_MESSAGE)
            return redirect("shopfront:account")
        login_ratelimit.record_signup_attempt(request, project)

        try:
            validate_password(password)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("shopfront:account")

        # Scoped to THIS store only — a shopper who already has an account at
        # another store (or a legacy pre-scoping account) can still register
        # an independent one here; only an existing account for this exact
        # store blocks a re-registration.
        taken = User.objects.filter(username=_storefront_username(email, project)).exists()
        if taken:
            # Don't confirm or deny — and cost an attempt so bulk probing trips
            # the same brake as password guessing.
            login_ratelimit.record_failure(request, email)
            messages.success(request, self._NEUTRAL)
            return redirect("shopfront:account")

        user = User.objects.create_user(
            username=_storefront_username(email, project), email=email, password=password,
            first_name=request.POST.get("first_name", "").strip(),
            last_name=request.POST.get("last_name", "").strip(),
        )
        customers_svc.get_or_create_customer(project=project, email=email, user=user)
        session_key = request.session.session_key
        login(request, user)
        cart_svc.merge_session_cart_into_user(project=project, user=user, session_key=session_key)
        messages.success(request, "Account created.")
        return redirect("shopfront:account")


class LogoutView(View):
    def post(self, request):
        logout(request)
        messages.success(request, "Signed out.")
        return redirect("shopfront:home")


class WishlistToggleView(View):
    def post(self, request):
        project = current_project(request)
        # Optional UI-context hint a skin's own button form can set (e.g.
        # ``<input type="hidden" name="style" value="icon">`` on a product
        # card) so the swapped-back button keeps the same look it was
        # clicked in — the PDP's own include never sets it, so it keeps
        # rendering that skin's default (usually labelled) button.
        wb_style = request.POST.get("style", "")
        if not request.user.is_authenticated:
            return render(request, "shopfront/partials/_wishlist_btn.jinja",
                          base_context(request, project, wl_need_login=True,
                                       wl_slug=request.POST.get("product", ""),
                                       wb_style=wb_style))
        product = get_object_or_404(Product, project=project, slug=request.POST.get("product"))
        customer = customers_svc.get_or_create_customer(
            project=project, email=request.user.email, user=request.user
        )
        wl = wishlist_svc.get_or_create_wishlist(project=project, customer=customer)
        in_list = wl.items.filter(product=product).exists()
        if in_list:
            wishlist_svc.remove_item(wishlist=wl, product=product)
        else:
            wishlist_svc.add_item(wishlist=wl, product=product)
        return render(request, "shopfront/partials/_wishlist_btn.jinja",
                      base_context(request, project, wl_slug=product.slug, wl_active=not in_list,
                                   wb_style=wb_style))


class WishlistPageView(View):
    def get(self, request):
        project = current_project(request)
        ctx = base_context(request, project)
        if request.user.is_authenticated:
            customer = customers_svc.get_or_create_customer(
                project=project, email=request.user.email, user=request.user
            )
            wl = wishlist_svc.get_or_create_wishlist(project=project, customer=customer)
            ctx["wishlist_products"] = [
                w.product for w in wl.items.select_related("product").prefetch_related("product__images")
            ]
        return render(request, "shopfront/wishlist.jinja", ctx)


class TrackOrderView(View):
    def get(self, request):
        return render(request, "shopfront/track.jinja", base_context(request, current_project(request)))

    def post(self, request):
        project = current_project(request)
        number = request.POST.get("number", "").strip().upper()
        email = request.POST.get("email", "").strip()
        order = Order.objects.filter(
            project=project, number=number, email__iexact=email
        ).prefetch_related("items", "events").first()
        ctx = base_context(request, project, order=order,
                           tracked=True, track_number=number, track_email=email)
        return render(request, "shopfront/track.jinja", ctx)


# --- cms pages ------------------------------------------------

class PageView(View):
    def get(self, request, slug):
        project = current_project(request)
        page = Page.objects.filter(project=project, slug=slug).first()
        if page is None or not page.is_live:
            raise Http404
        if page.slug == "verify":
            return _render_verify(request, project, page_title=page.title)
        request._seo = {
            "type": "page", "obj": page,
            "crumbs": [("Home", "/"), (page.title, f"/page/{page.slug}/")],
        }
        return render(request, "shopfront/page.jinja", base_context(request, project, page=page))


# --- certificate verification --------------------------------

def _render_verify(request, project, *, code=None, page_title="Verify certificate"):
    from apps.certificates.models import lookup

    query = code or request.GET.get("code", "")
    certificate = lookup(project, query) if query else None
    searched = bool(query)
    request._seo = {"type": "page", "title": page_title,
                    "description": f"Verify a certificate issued by {project.name}.",
                    "noindex": searched}
    ctx = base_context(request, project, certificate=certificate, query=query,
                       searched=searched, page_title=page_title)
    return render(request, "shopfront/verify.jinja", ctx)


class VerifyView(View):
    def get(self, request, code=None):
        return _render_verify(request, current_project(request), code=code)


# --- analytics beacon ------------------------------------------------

_VISITOR_COOKIE = "sd_vid"
_VISITOR_COOKIE_MAX_AGE = 60 * 60 * 24  # 1 day — enough for "today"'s dedup
_REF_COOKIE = "sd_ref"


@method_decorator(csrf_exempt, name="dispatch")
class BeaconView(View):
    """Fire-and-forget POST from static/shopfront/beacon.js — see
    apps.analytics.services for why this (not a Django view on the page
    itself) is the source of truth for page/product views, "visitors
    today" and the live-visitors widget. No sensitive data, nothing to
    forge that would matter beyond nudging a vanity counter, so no CSRF."""

    http_method_names = ["post"]

    def post(self, request):
        # Not current_project() -- that 404s when nothing resolves, and a
        # beacon should always just quietly no-op instead.
        project = getattr(request, "project", None)
        if project is None:
            return HttpResponse(status=204)

        vid = request.COOKIES.get(_VISITOR_COOKIE) or uuid.uuid4().hex[:20]
        path = (request.POST.get("path") or "")[:200]
        ip = request.META.get("REMOTE_ADDR", "")

        ref_referrer = None
        if request.POST.get("kind") != "heartbeat":
            event = request.POST.get("event")
            event = event if event in ("page_view", "product_view") else "page_view"
            is_new = analytics_svc.mark_visitor_seen(project, vid)
            analytics_svc.record_page_event(project, event, path=path)
            if is_new:
                referrer = (request.POST.get("referrer") or "")[:300]
                analytics_svc.record_traffic_source(project, referrer, request.get_host())

            # Referral attribution: storefront pages are CDN-edge-cacheable,
            # so this cookie can only be set from here (a POST, never
            # cached) -- never from the cached page response itself, or it
            # could leak to a different visitor via a shared cache entry.
            # Only on the initial view, not every 25s heartbeat.
            ref_code = (request.POST.get("ref") or "")[:12]
            if ref_code:
                ref_referrer = referrals_svc.record_click(project, ref_code, landing_path=path)

        analytics_svc.touch_live_visitor(project, vid, page=path or "/", ip=ip)

        resp = HttpResponse(status=204)
        if not request.COOKIES.get(_VISITOR_COOKIE):
            resp.set_cookie(_VISITOR_COOKIE, vid, max_age=_VISITOR_COOKIE_MAX_AGE,
                            httponly=True, samesite="Lax")
        if ref_referrer is not None:
            program = referrals_svc.active_program(project)
            if program is not None:
                resp.set_cookie(
                    _REF_COOKIE, ref_referrer.code,
                    max_age=program.cookie_days * 86400,
                    httponly=True, samesite="Lax",
                )

        return resp
