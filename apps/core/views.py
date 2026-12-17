from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog
from apps.core.services import record_audit

# Marketing-partner commission band + the sales gate to reach the top rate.
PARTNER_COMMISSION_MIN = 20
PARTNER_COMMISSION_MAX = 30
PARTNER_SALES_TO_QUALIFY = 3

# Fallback theme names when the Skin table is empty (fresh install) — these are
# the built-in skin folders under templates/shopfront/skins/.
_BUILTIN_SKINS = [
    "Default", "Kapiva", "Coral", "Marble", "Noir", "Ornza", "Grove",
    "Sunbaked", "Cobalt", "Bloom", "Neon", "Mono", "Impact", "Linen",
]


def _jsonld(data, **kwargs):
    """``json.dumps`` for embedding inside a ``<script>`` tag. ``</`` closes the
    tag early regardless of what JSON key/value it appears in (e.g. a
    reflected ``Host`` header in a URL field) -- the standard escape is to
    break it up so the browser's HTML parser never sees a real close tag."""
    import json

    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, **kwargs).replace("</", "<\\/")


def root(request):
    """Site root.

    - ``Host`` resolves to a store (verified custom domain or a project's
      ``primary_domain``) -> send visitors to the storefront under ``/app/``
      (the skin middleware keys off that prefix).
    - Otherwise -> the platform marketing landing page.
    """
    if getattr(request, "project", None):
        return redirect("/app/")
    from apps.core.brand import brand_for_request
    from apps.core.middleware import trusted_base_url

    brand = brand_for_request(request)
    base = trusted_base_url(request)
    org = {"@context": "https://schema.org", "@type": "Organization", "name": brand.name, "url": base + "/"}
    if brand.logo:
        org["logo"] = brand.logo if brand.logo.startswith("http") else base + brand.logo
    ctx = _landing_context()
    ctx["home_jsonld"] = _jsonld([
        {"@context": "https://schema.org", "@type": "WebSite", "name": brand.name, "url": base + "/"},
        org,
    ])
    return render(request, brand.landing_template, ctx)


def not_found(request, exception=None):
    """404 handler. A dead/mistyped link that matches no URL pattern at all
    -- on a store's storefront, on the platform marketing site, on a custom
    domain -- bounces visitors back to that host's home instead of showing
    a bare error page. Admin/control paths fall through to Django's default
    404 so staff still see a real error while debugging a broken route.

    Only a genuine routing miss (``Resolver404``) redirects. A view that
    deliberately raises ``Http404`` as part of its own logic -- an unpublished
    blog draft, an ad-landing page not served on a store host, a webhook
    disabled by its own feature flag -- must still 404 for real; those aren't
    dead links, they're access-control checks other tests and callers depend
    on seeing as a real 404.

    Before either of those: a store's own ``Redirect`` rows (``/admin/seo/
    redirects/``) take priority over both. A merchant creating one there is
    explicitly saying "this path should go there now" -- that covers a
    renamed product/category slug raising its own Http404, not just a
    routing miss, so it's checked ahead of the ``Resolver404`` branch too."""
    from django.urls.exceptions import Resolver404

    project = getattr(request, "project", None)
    if project and not request.path.startswith(("/admin/", "/sd/")):
        from django.db.models import F

        from apps.seo.models import Redirect
        from apps.seo.services import resolve_redirect

        redirect_row = resolve_redirect(project, request.path)
        if redirect_row is not None:
            Redirect.objects.filter(pk=redirect_row.pk).update(hits=F("hits") + 1)
            return redirect(redirect_row.to_path, permanent=redirect_row.is_permanent)

    if isinstance(exception, Resolver404) and not request.path.startswith(("/admin/", "/sd/")):
        if getattr(request, "project", None):
            # Dedicated custom domains serve the storefront at "/"
            # (StorefrontHostMiddleware swaps request.urlconf); everywhere
            # else -- including an owner previewing on the platform host --
            # it's under "/app/".
            home = "/" if getattr(request, "storefront_host", False) else "/app/"
        else:
            home = "/"
        return redirect(home)
    from django.views.defaults import page_not_found

    return page_not_found(request, exception)


def pricing(request):
    """Standalone ``/pricing/`` page — previously only an in-page ``#pricing``
    anchor on the landing page, so it had no title/description/canonical of
    its own and wasn't independently indexable or shareable."""
    if getattr(request, "project", None):
        return redirect("/app/")
    from apps.core.brand import brand_for_request
    from apps.core.middleware import trusted_base_url

    ctx = _landing_context()
    brand = brand_for_request(request)
    base = trusted_base_url(request)
    ctx["pricing_jsonld"] = _jsonld({
        "@context": "https://schema.org",
        "@type": "Service",
        "name": f"{brand.name} subscription plans",
        "provider": {"@type": "Organization", "name": brand.name, "url": base + "/"},
        "offers": [
            {
                "@type": "Offer",
                "name": p.name,
                "price": str(p.price_monthly),
                "priceCurrency": "INR",
                "url": base + "/pricing/",
            }
            for p in ctx["plans"]
        ],
    })
    return render(request, "marketing/pricing.jinja", ctx)


LEGAL_UPDATED = "1 October 2026"


def legal_page(request, kind):
    """Public /privacy/ and /terms/ — required by Google/Meta ad review and
    linked from the marketing + ad landing pages. Platform host only."""
    from django.conf import settings
    from django.http import Http404

    if kind not in ("privacy", "terms"):
        raise Http404
    if getattr(request, "project", None):
        return redirect("/app/")
    try:
        from apps.billing.models import BillingSettings

        trial_days = BillingSettings.load().self_signup_trial_days
    except Exception:  # noqa: BLE001
        trial_days = 7
    from apps.core.brand import brand_for_request

    brand = brand_for_request(request)
    return render(request, f"legal/{kind}.jinja", {
        "active": kind,
        "entity": brand.legal_entity,
        "contact_email": brand.contact_email,
        "updated": LEGAL_UPDATED,
        "trial_days": trial_days,
        "now_year": timezone.now().year,
        "meta": (
            f"How {brand.name} collects, uses and protects your data."
            if kind == "privacy" else
            f"The terms for using the {brand.name} online store platform."
        ),
    })


def _faq_jsonld(faq):
    """FAQPage structured data, safe to drop inside a <script> tag."""
    return _jsonld({
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {"@type": "Question", "name": q,
             "acceptedAnswer": {"@type": "Answer", "text": a}}
            for q, a in faq
        ],
    })


def ad_landing(request, slug):
    """Paid-traffic landing page (see ``apps.core.landing_pages``). Platform
    host only; a store's own domain has no business serving it. Reads no
    session/cookie so it stays CDN-cacheable."""
    from django.http import Http404

    from apps.billing.models import BillingSettings, Plan

    from .landing_pages import COMMON_FEATURES, PAGES, STEPS, cta_params, signup_href

    page = PAGES.get(slug)
    if page is None:
        raise Http404
    if getattr(request, "project", None):
        return redirect("/app/")
    from apps.core.brand import brand_for_request

    brand = brand_for_request(request)
    if not brand.is_default:
        page = _rebrand(page, brand.name)
    cheapest = (
        Plan.objects.filter(is_active=True, is_public=True, price_monthly__gt=0)
        .order_by("price_monthly").first()
    )
    try:
        trial_days = BillingSettings.load().self_signup_trial_days
    except Exception:  # noqa: BLE001 — never 500 an ad landing page
        trial_days = 7
    from .models import testimonials_for

    ctx = _landing_context()
    # Real, consented quotes from the admin editor; the hard-coded
    # ``page["testimonials"]`` (if any) stays as a fallback.
    quotes = testimonials_for(slug)
    if quotes:
        page = {**page, "testimonials": quotes}
    ctx.update({
        "page": page,
        "slug": slug,
        "cta_href": signup_href(reverse("accounts:signup"), request.GET, slug),
        "cta_action": reverse("accounts:signup"),
        "cta_params": cta_params(request.GET, slug),
        "faq_jsonld": _faq_jsonld(page["faq"]),
        "trial_days": trial_days,
        "from_price": int(cheapest.price_monthly) if cheapest else None,
        "features": COMMON_FEATURES if brand.is_default else _rebrand(COMMON_FEATURES, brand.name),
        "steps": STEPS,
    })
    return render(request, brand.ad_template, ctx)


def _rebrand(obj, name):
    """Copy of the (str / tuple / list / dict) copy ``obj`` with the default
    platform name swapped for ``name`` — lets one set of ad-page copy serve
    every brand."""
    if isinstance(obj, str):
        return obj.replace("shopinaday", name)
    if isinstance(obj, tuple):
        return tuple(_rebrand(x, name) for x in obj)
    if isinstance(obj, list):
        return [_rebrand(x, name) for x in obj]
    if isinstance(obj, dict):
        return {k: _rebrand(v, name) for k, v in obj.items()}
    return obj


def _landing_context():
    from django.utils import timezone

    from apps.billing.models import Plan

    plans = list(
        Plan.objects.filter(is_active=True, is_public=True).order_by(
            "sort_order", "price_monthly"
        )
    )
    # Highlight a "most popular" tier — the middle one when there are 3+.
    popular_code = plans[len(plans) // 2].code if len(plans) >= 3 else ""

    return {
        "plans": plans,
        "popular_code": popular_code,
        "stats": _landing_stats(),
        "skins": _landing_skins(),
        "live_stores": _landing_live_stores(),
        "now_year": timezone.now().year,
    }


def _landing_stats():
    try:
        from apps.catalog.models import Product, ProductStatus
        from apps.projects.models import Project

        return {
            "stores": Project.objects.count(),
            "products": Product.objects.filter(status=ProductStatus.ACTIVE).count(),
            "themes": _skin_count(),
        }
    except Exception:  # noqa: BLE001 — the landing page must never 500 over a stat
        return {}


def _skin_count():
    try:
        from apps.cms.models import Skin

        return Skin.objects.filter(is_active=True).count() or len(_BUILTIN_SKINS)
    except Exception:  # noqa: BLE001
        return len(_BUILTIN_SKINS)


def _landing_live_stores(limit=12):
    try:
        from django.db.models import Q
        from apps.projects.models import Project

        qs = (
            Project.objects.filter(
                showcase_status=Project.ShowcaseStatus.APPROVED,
                status=Project.Status.ACTIVE,
            )
            # reachable somehow: a primary_domain, OR any verified Domain
            # (covers stores that live on a *.<platform> subdomain).
            .filter(Q(primary_domain__gt="") | Q(domains__is_verified=True))
            .distinct()
            .prefetch_related("domains")
            .order_by("-showcase_reviewed_at", "-updated_at")
        )
        stores = [p for p in qs[: limit * 2] if p.public_url][:limit]

        from apps.cms.models import StoreProfile

        logos = {
            profile.project_id: profile.logo.url
            for profile in StoreProfile.objects.filter(
                project_id__in=[s.pk for s in stores], logo__gt=""
            )
        }
        for s in stores:
            s.showcase_logo_url = logos.get(s.pk, "")
        return stores
    except Exception:  # noqa: BLE001 — the landing page must never 500 over this
        return []


def _landing_skins():
    try:
        from apps.cms.models import Skin

        names = list(
            Skin.objects.filter(is_active=True)
            .order_by("label")
            .values_list("label", flat=True)[:14]
        )
        if names:
            return names
    except Exception:  # noqa: BLE001
        pass
    return _BUILTIN_SKINS


# --- marketing partners -------------------------------------------------

def _partner_context(form=None):
    from apps.core.forms import PartnerApplicationForm

    return {
        "form": form or PartnerApplicationForm(),
        "commission_min": PARTNER_COMMISSION_MIN,
        "commission_max": PARTNER_COMMISSION_MAX,
        "sales_to_qualify": PARTNER_SALES_TO_QUALIFY,
        "now_year": timezone.now().year,
    }


def agencies(request):
    """Public B2B page: pitch the platform as a tool for freelancers, agencies
    and designers who build/manage stores for their own clients (the DGC
    role), distinct from /partners/'s referral-commission pitch."""
    if getattr(request, "project", None):
        return redirect("/app/")

    from apps.core.brand import brand_for_request

    brand = brand_for_request(request)
    return render(request, brand.agencies_template, {"now_year": timezone.now().year})


def partners(request):
    """Public marketing-partner (DGC) programme page + application form."""
    from apps.core.forms import PartnerApplicationForm

    if getattr(request, "project", None):
        # a store's own domain never serves the platform partner page
        return redirect("/app/")

    from apps.core.brand import brand_for_request

    tpl = brand_for_request(request).partners_template
    if request.method == "POST":
        form = PartnerApplicationForm(request.POST)
        if form.is_valid():
            app = form.save()
            record_audit(
                actor=request.user if request.user.is_authenticated else None,
                action=AuditLog.Action.CREATE, target=app,
                changes={"email": app.email}, request=request,
            )
            messages.success(
                request,
                "Application received. We'll email you once it's reviewed.",
            )
            return redirect(f"{reverse('partners')}#apply")
        return render(request, tpl, _partner_context(form), status=400)

    return render(request, tpl, _partner_context())
