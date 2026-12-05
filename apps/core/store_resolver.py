"""Cached Host -> store resolution.

Every request looks up two things that change rarely but would otherwise cost
3-5 DB queries per hit:

* which project serves this ``Host`` (verified custom ``Domain`` or a project's
  ``primary_domain``), and whether that host is the store's *own* dedicated
  domain (drives serving the storefront at ``/`` — see ``StorefrontHostMiddleware``);
* which storefront skin that project renders with.

Both are cached in the shared cache (Redis in production). ``apps.core.signals``
busts the relevant key when a Domain, Project, ThemeSettings or Skin changes.
"""

import re

from django.core.cache import cache

# Same sanitizer apps.shopfront.theme_context uses for the sandboxed-skin
# custom_css contract — reused here rather than reinvented so both paths make
# the same security call about what a merchant's custom CSS may contain.
_CSS_STRIP = re.compile(r"[<>]")

_TTL = 600
_NEG = "\x00"  # sentinel so a "nothing here" answer is cached too

_HOST_KEY = "storebind:v2:{}"
_SKIN_KEY = "skinbind:v2:{}"


# ---- host -> (project_id, is_dedicated_domain) -----------------------------

def binding_for_host(host):
    """``(project_id | None, is_dedicated_domain: bool)`` for ``host``."""
    if not host:
        return (None, False)
    key = _HOST_KEY.format(host)
    hit = cache.get(key)
    if hit is not None:
        return (None, False) if hit == _NEG else tuple(hit)
    val = _lookup_host(host)
    cache.set(key, _NEG if val == (None, False) else list(val), _TTL)
    return val


def _lookup_host(host):
    from apps.projects.models import Domain, Project

    pid = (
        Domain.objects.filter(host=host, is_verified=True)
        .values_list("project_id", flat=True)
        .first()
    )
    if pid:
        return (pid, True)
    pid = (
        Project.objects.filter(primary_domain=host)
        .values_list("id", flat=True)
        .first()
    )
    if pid:
        return (pid, True)
    return (None, False)


def bust_host(host):
    if host:
        cache.delete(_HOST_KEY.format(host))


# ---- project -> skin ------------------------------------------------------

def skin_binding_for_project(project):
    """``(slug: str, skin_id | None, is_sandboxed: bool)`` for ``project``."""
    if project is None:
        return ("default", None, False)
    key = _SKIN_KEY.format(project.pk)
    hit = cache.get(key)
    if hit is not None:
        return tuple(hit)
    from apps.cms.skins import skin_for_project

    skin = skin_for_project(project)
    val = (
        (skin.slug, skin.pk, bool(skin.is_sandboxed))
        if skin is not None
        else ("default", None, False)
    )
    cache.set(key, list(val), _TTL)
    return val


def bust_project_skin(project_id):
    if project_id:
        cache.delete(_SKIN_KEY.format(project_id))


# ---- project -> storefront "chrome" (nav / footer / banners) --------------
#
# base_context() builds these on every storefront page. They are store-wide and
# change only when the owner edits categories, pages, banners, the theme colour
# or a shipping method — all of which bust the key via apps.core.signals.

_CHROME_KEY = "storechrome:v2:{}"


def store_chrome(project):
    if project is None:
        return None
    key = _CHROME_KEY.format(project.pk)
    hit = cache.get(key)
    if hit is not None:
        return hit
    val = _build_chrome(project)
    cache.set(key, val, 300)
    return val


def _serialize_menu_items(menu):
    """The active MAIN menu as a nested list of plain dicts (URL-resolution is
    deferred to request time in ``apps.shopfront.context``). ``None`` when the
    store has no usable main menu — the storefront then falls back to
    categories."""
    if menu is None:
        return None
    items = list(menu.items.all())  # prefetched: is_active, ordered
    by_parent = {}
    for it in items:
        by_parent.setdefault(it.parent_id, []).append(it)

    def node(it):
        d = {"id": it.id, "label": it.label, "link_type": it.link_type,
             "url": it.url or "", "slug": "", "new_tab": it.open_in_new_tab,
             "children": [node(c) for c in by_parent.get(it.id, [])]}
        if it.link_type == "page" and it.page_id:
            d["slug"] = it.page.slug
        elif it.link_type == "category" and it.category_id:
            d["slug"] = it.category.slug
        return d

    top = [node(it) for it in by_parent.get(None, [])]
    return top or None


def _build_chrome(project):
    from django.db.models import Count, Min, Prefetch, Q

    from apps.categories.models import Category
    from apps.cms.models import (
        BenefitItem,
        BenefitItemKind,
        BudgetBand,
        InstagramItem,
        Menu,
        MenuItem,
        Page,
        StoreProfile,
        ThemeSettings,
    )
    from apps.shipping.models import ShippingMethod

    # Nothing stops a store from having more than one active Menu at
    # location="main" (e.g. a leftover/decoy one from an abandoned edit).
    # Menu's default ordering is ["location", "name"], so .first() used to
    # pick whichever sorted first alphabetically by name -- an empty decoy
    # menu could silently beat the real one, killing the whole custom nav
    # (and any dropdowns in it) in favour of the bare-category fallback in
    # apps.shopfront.context.primary_nav. Order by item count instead so the
    # menu that actually has items always wins; "id" breaks a genuine tie
    # deterministically (earliest created).
    main_menu = (
        Menu.objects.filter(project=project, location="main", is_active=True)
        .annotate(_item_count=Count("items", filter=Q(items__is_active=True)))
        .order_by("-_item_count", "id")
        .prefetch_related(
            Prefetch(
                "items",
                queryset=MenuItem.objects.filter(is_active=True)
                .select_related("page", "category")
                .order_by("order", "id"),
            )
        )
        .first()
    )

    theme = (
        ThemeSettings.objects.filter(project=project)
        .only("primary_color", "secondary_color", "accent_color", "custom_css",
              "font_body", "font_heading", "project_id", "category_above_hero",
              "show_category_headings", "heading_align", "heading_size", "heading_font",
              "homepage_sections", "products_per_row", "products_shown", "section_titles",
              "hide_featured_eyebrow", "category_mobile_slider")
        .first()
    )
    profile = StoreProfile.objects.filter(project=project).first()
    # All live banners, grouped by placement. "announcement" / "popup" /
    # "product" take the first live one; "promo" stacks; "hero" keeps the first
    # (other skins) *and* the full ordered list as ``hero_slides`` (a skin can
    # run it as a slider); "category" is keyed by the category slug.
    singles = {}
    promo = []
    hero_slides = []
    category_banners = {}
    for b in (
        project.banners.filter(is_active=True)
        .select_related("category")
        .order_by("priority", "id")
    ):
        if not b.is_live:
            continue
        if b.placement == "promo":
            promo.append(b)
        elif b.placement == "hero":
            hero_slides.append(b)
            singles.setdefault("hero", b)
        elif b.placement == "category":
            if b.category and b.category.slug not in category_banners:
                category_banners[b.category.slug] = b
        elif b.placement not in singles:
            singles[b.placement] = b
    banners = singles
    return {
        "accent": theme.primary_color if theme else "#b08d57",
        "secondary_color": theme.secondary_color if theme else "#ffffff",
        "accent_color": theme.accent_color if theme else "#2563eb",
        "custom_css": _CSS_STRIP.sub("", theme.custom_css) if (theme and theme.custom_css) else "",
        "font_body": theme.font_body if theme else "",
        "font_body_url": (theme.font_body if theme else "").replace(" ", "+"),
        "font_heading": theme.font_heading if theme else "",
        "font_heading_url": (theme.font_heading if theme else "").replace(" ", "+"),
        "profile": profile,
        "store_logo": profile.logo.url if (profile and profile.logo) else "",
        "store_favicon": (
            profile.favicon.url if (profile and profile.favicon)
            else profile.logo.url if (profile and profile.logo) else ""
        ),
        "demo": bool((project.feature_flags or {}).get("demo_seeded")),
        "categories": list(
            Category.objects.filter(project=project, is_active=True)[:10]
        ),
        "main_menu": _serialize_menu_items(main_menu),
        "budget_bands": list(
            BudgetBand.objects.filter(project=project, is_active=True)
            .order_by("order", "id")[:8]
        ),
        "benefit_items": list(
            BenefitItem.objects.filter(project=project, is_active=True, kind=BenefitItemKind.WHY)
            .order_by("order", "id")[:6]
        ),
        "trust_badges": list(
            BenefitItem.objects.filter(project=project, is_active=True, kind=BenefitItemKind.TRUST)
            .order_by("order", "id")[:6]
        ),
        "instagram_items": list(
            InstagramItem.objects.filter(project=project, is_active=True)
            .order_by("order", "id")[:12]
        ),
        "footer_pages": [
            p
            for p in Page.objects.filter(project=project).only(
                "title", "slug", "status", "published_at", "kind"
            )
            if p.is_live
        ],
        "announcement": banners.get("announcement"),
        "hero_banner": banners.get("hero"),
        "hero_slides": hero_slides,
        "promo_banners": promo,
        "category_above_hero": bool(getattr(theme, "category_above_hero", False)),
        "show_category_headings": bool(getattr(theme, "show_category_headings", False)),
        # Blank is heading_align's own "use each heading's own design" sentinel
        # (some headings are center-aligned on purpose) — must not be coerced
        # to "left" here, unlike heading_size/heading_font, whose defaults
        # ("md"/"display") already *are* the "keep original" sentinel.
        "heading_align": getattr(theme, "heading_align", "") or "",
        "heading_size": getattr(theme, "heading_size", "md") or "md",
        "heading_font": getattr(theme, "heading_font", "display") or "display",
        "homepage_sections": list(getattr(theme, "homepage_sections", None) or []),
        "products_per_row": getattr(theme, "products_per_row", 4) or 4,
        "products_shown": getattr(theme, "products_shown", 8) or 8,
        "section_titles": dict(getattr(theme, "section_titles", None) or {}),
        "hide_featured_eyebrow": bool(getattr(theme, "hide_featured_eyebrow", False)),
        "category_mobile_slider": bool(getattr(theme, "category_mobile_slider", False)),
        "category_banners": category_banners,
        "product_banner": banners.get("product"),
        "popup_banner": banners.get("popup"),
        "ugc_videos": list(
            project.ugcvideos.filter(is_active=True)
            .exclude(youtube_id="")
            .order_by("priority", "id")
        ),
        "free_ship_over": ShippingMethod.objects.filter(
            project=project, is_active=True, free_over__isnull=False
        ).aggregate(m=Min("free_over"))["m"],
    }


def bust_project_chrome(project_id):
    if project_id:
        cache.delete(_CHROME_KEY.format(project_id))
