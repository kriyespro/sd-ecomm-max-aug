"""Control-panel CMS: pages, banners, FAQs, content blocks, menus, theme.

Scoped to the active project; mutations audited. Menus get a small nested-item
editor; everything else is straight CRUD.
"""

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views.generic import (
    CreateView,
    DeleteView,
    ListView,
    TemplateView,
    UpdateView,
    View,
)

from apps.cms.models import (
    FAQ,
    Banner,
    BenefitItem,
    BudgetBand,
    ContentBlock,
    InstagramItem,
    Menu,
    MenuItem,
    Page,
    StoreProfile,
    ThemeSettings,
    UGCVideo,
)
from apps.categories.models import Category
from apps.core.models import AuditLog
from apps.core.services import record_audit, safe_next

from .forms import (
    BannerForm,
    BenefitItemForm,
    BudgetBandForm,
    ContentBlockForm,
    FAQForm,
    InstagramFetchForm,
    InstagramItemForm,
    MenuForm,
    MenuItemEditForm,
    PageForm,
    StoreProfileForm,
    ThemeSettingsForm,
    UGCVideoForm,
)
from .mixins import ActiveProjectMixin


class _ScopedList(ActiveProjectMixin, ListView):
    model = None

    def get_queryset(self):
        return self.model.objects.filter(project=self.active_project)


class _ScopedForm(ActiveProjectMixin):
    model = None

    def get_queryset(self):
        return self.model.objects.filter(project=self.active_project)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["project"] = self.active_project
        return kwargs

    def form_valid(self, form):
        response = super().form_valid(form)
        record_audit(
            actor=self.request.user, project=self.active_project,
            action=AuditLog.Action.CREATE if isinstance(self, CreateView) else AuditLog.Action.UPDATE,
            target=self.object, request=self.request,
        )
        messages.success(self.request, f"{self.model._meta.verbose_name.title()} saved.")
        return response


class _ScopedDelete(ActiveProjectMixin, DeleteView):
    model = None
    template_name = "control/catalog/confirm_delete.jinja"

    def get_queryset(self):
        return self.model.objects.filter(project=self.active_project)


# --- Pages ---------------------------------------------------------

class PageListView(_ScopedList):
    model = Page
    template_name = "control/cms/page_list.jinja"
    context_object_name = "pages"


class _PageForm(_ScopedForm):
    model = Page
    form_class = PageForm
    template_name = "control/_object_form.jinja"
    success_url = reverse_lazy("control:cms_pages")


class PageCreateView(_PageForm, CreateView):
    pass


class PageUpdateView(_PageForm, UpdateView):
    pass


class PageDeleteView(_ScopedDelete):
    model = Page
    success_url = reverse_lazy("control:cms_pages")


# --- Banners ------------------------------------------------------

class BannerListView(_ScopedList):
    model = Banner
    template_name = "control/cms/banner_list.jinja"
    context_object_name = "banners"


class _BannerForm(_ScopedForm):
    model = Banner
    form_class = BannerForm
    template_name = "control/cms/banner_form.jinja"
    success_url = reverse_lazy("control:cms_banners")


class BannerCreateView(_BannerForm, CreateView):
    pass


class BannerUpdateView(_BannerForm, UpdateView):
    pass


class BannerDeleteView(_ScopedDelete):
    model = Banner
    success_url = reverse_lazy("control:cms_banners")


# --- UGC / Shorts videos -------------------------------------------

class UGCVideoListView(_ScopedList):
    model = UGCVideo
    template_name = "control/cms/ugc_video_list.jinja"
    context_object_name = "videos"


class _UGCVideoForm(_ScopedForm):
    model = UGCVideo
    form_class = UGCVideoForm
    template_name = "control/_object_form.jinja"
    success_url = reverse_lazy("control:cms_ugc_videos")

    def form_valid(self, form):
        if not form.instance.pk:
            form.instance.added_by = self.request.user
        return super().form_valid(form)


class UGCVideoCreateView(_UGCVideoForm, CreateView):
    pass


class UGCVideoUpdateView(_UGCVideoForm, UpdateView):
    pass


class UGCVideoDeleteView(_ScopedDelete):
    model = UGCVideo
    success_url = reverse_lazy("control:cms_ugc_videos")


# --- Budget bands ("Shop by budget") ------------------------------

class BudgetBandListView(_ScopedList):
    model = BudgetBand
    template_name = "control/cms/budget_band_list.jinja"
    context_object_name = "bands"

    def get_queryset(self):
        return super().get_queryset().order_by("order", "id")


class _BudgetBandForm(_ScopedForm):
    model = BudgetBand
    form_class = BudgetBandForm
    template_name = "control/_object_form.jinja"
    success_url = reverse_lazy("control:cms_budget_bands")


class BudgetBandCreateView(_BudgetBandForm, CreateView):
    pass


class BudgetBandUpdateView(_BudgetBandForm, UpdateView):
    pass


class BudgetBandDeleteView(_ScopedDelete):
    model = BudgetBand
    success_url = reverse_lazy("control:cms_budget_bands")


# --- Benefit items ("Why it works") -------------------------------

class BenefitItemListView(_ScopedList):
    model = BenefitItem
    template_name = "control/cms/benefit_item_list.jinja"
    context_object_name = "items"

    def _kind(self):
        from apps.cms.models import BenefitItemKind

        raw = (self.request.GET.get("kind") or "").strip()
        return raw if raw in dict(BenefitItemKind.choices) else BenefitItemKind.WHY

    def get_queryset(self):
        return super().get_queryset().filter(kind=self._kind()).order_by("order", "id")

    def get_context_data(self, **kwargs):
        from apps.cms.models import BenefitItemKind

        ctx = super().get_context_data(**kwargs)
        theme = ThemeSettings.objects.filter(project=self.active_project).first()
        ctx["heading_value"] = (theme.section_titles or {}).get("benefits", "") if theme else ""
        ctx["kind"] = self._kind()
        ctx["kind_choices"] = BenefitItemKind.choices
        return ctx


class BenefitsHeadingUpdateView(ActiveProjectMixin, View):
    """The "Why it works" main heading — same storage as the Theme settings
    "Section titles" panel (ThemeSettings.section_titles['benefits']), just
    editable right here where the tiles themselves are managed."""

    def post(self, request, *args, **kwargs):
        theme, _ = ThemeSettings.objects.get_or_create(project=self.active_project)
        titles = dict(theme.section_titles or {})
        val = request.POST.get("heading", "").strip()
        if val:
            titles["benefits"] = val
        else:
            titles.pop("benefits", None)
        theme.section_titles = titles
        theme.save(update_fields=["section_titles", "updated_at"])
        record_audit(actor=request.user, project=self.active_project,
                     action=AuditLog.Action.UPDATE, target=theme,
                     changes={"section_titles.benefits": val}, request=request)
        messages.success(request, "Heading saved.")
        return redirect("control:cms_benefit_items")


class _BenefitItemForm(_ScopedForm):
    model = BenefitItem
    form_class = BenefitItemForm
    template_name = "control/_object_form.jinja"

    def get_success_url(self):
        base = reverse_lazy("control:cms_benefit_items")
        return f"{base}?kind={self.object.kind}"


class BenefitItemCreateView(_BenefitItemForm, CreateView):
    def get_initial(self):
        from apps.cms.models import BenefitItemKind

        initial = super().get_initial()
        raw = (self.request.GET.get("kind") or "").strip()
        if raw in dict(BenefitItemKind.choices):
            initial["kind"] = raw
        return initial


class BenefitItemUpdateView(_BenefitItemForm, UpdateView):
    pass


class BenefitItemDeleteView(_ScopedDelete):
    model = BenefitItem
    success_url = reverse_lazy("control:cms_benefit_items")


# --- Instagram feed --------------------------------------------

class InstagramListView(_ScopedList):
    model = InstagramItem
    template_name = "control/cms/instagram_list.jinja"
    context_object_name = "items"

    def get_queryset(self):
        return super().get_queryset().order_by("order", "id")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["fetch_form"] = InstagramFetchForm()
        return ctx


class _InstagramForm(_ScopedForm):
    model = InstagramItem
    form_class = InstagramItemForm
    template_name = "control/_object_form.jinja"
    success_url = reverse_lazy("control:cms_instagram")

    def form_valid(self, form):
        if not form.instance.pk:
            form.instance.added_by = self.request.user
        return super().form_valid(form)


class InstagramCreateView(_InstagramForm, CreateView):
    pass


class InstagramUpdateView(_InstagramForm, UpdateView):
    pass


class InstagramDeleteView(_ScopedDelete):
    model = InstagramItem
    success_url = reverse_lazy("control:cms_instagram")


class InstagramFetchView(ActiveProjectMixin, View):
    """Pull images from pasted public Instagram post URLs."""

    def post(self, request, *args, **kwargs):
        from apps.cms import instagram as ig

        form = InstagramFetchForm(request.POST)
        if not form.is_valid():
            messages.error(request, form.errors.get("urls", ["Bad input."])[0])
            return redirect("control:cms_instagram")

        start = (
            InstagramItem.objects.filter(project=self.active_project)
            .order_by("-order").values_list("order", flat=True).first()
        ) or 0
        added, failed = 0, []
        for i, url in enumerate(form.cleaned_data["urls"], start=1):
            if InstagramItem.objects.filter(
                project=self.active_project, source_url__icontains=url.rstrip("/").rsplit("/", 1)[-1]
            ).exists():
                continue
            try:
                content, source = ig.fetch_post_image(url)
            except ig.InstagramError as exc:
                failed.append(f"{url} — {exc}")
                continue
            item = InstagramItem(
                project=self.active_project, source_url=source,
                order=start + i, added_by=request.user,
            )
            item.image.save(content.name, content, save=True)
            added += 1

        if added:
            record_audit(actor=request.user, project=self.active_project,
                         action=AuditLog.Action.UPDATE, target=self.active_project,
                         changes={"instagram_fetched": added}, request=request)
            messages.success(request, f"Pulled {added} image(s) from Instagram.")
        for msg in failed[:8]:
            messages.warning(request, f"Skipped: {msg}")
        if not added and not failed:
            messages.info(request, "Those posts are already in your feed.")
        return redirect("control:cms_instagram")


# --- FAQs --------------------------------------------------------

class FAQListView(_ScopedList):
    model = FAQ
    template_name = "control/cms/faq_list.jinja"
    context_object_name = "faqs"


class _FAQForm(_ScopedForm):
    model = FAQ
    form_class = FAQForm
    template_name = "control/_object_form.jinja"
    success_url = reverse_lazy("control:cms_faqs")


class FAQCreateView(_FAQForm, CreateView):
    pass


class FAQUpdateView(_FAQForm, UpdateView):
    pass


class FAQDeleteView(_ScopedDelete):
    model = FAQ
    success_url = reverse_lazy("control:cms_faqs")


# --- Content blocks --------------------------------------------

class ContentBlockListView(_ScopedList):
    model = ContentBlock
    template_name = "control/cms/block_list.jinja"
    context_object_name = "blocks"


class _BlockForm(_ScopedForm):
    model = ContentBlock
    form_class = ContentBlockForm
    template_name = "control/_object_form.jinja"
    success_url = reverse_lazy("control:cms_blocks")


class ContentBlockCreateView(_BlockForm, CreateView):
    pass


class ContentBlockUpdateView(_BlockForm, UpdateView):
    pass


class ContentBlockDeleteView(_ScopedDelete):
    model = ContentBlock
    success_url = reverse_lazy("control:cms_blocks")


# --- Menus + items -------------------------------------------

class MenuListView(_ScopedList):
    model = Menu
    template_name = "control/cms/menu_list.jinja"
    context_object_name = "menus"

    def get_queryset(self):
        from django.db.models import Count

        return super().get_queryset().annotate(item_count=Count("items"))


class _MenuForm(_ScopedForm):
    model = Menu
    form_class = MenuForm
    template_name = "control/_object_form.jinja"
    success_url = reverse_lazy("control:cms_menus")


class MenuCreateView(_MenuForm, CreateView):
    pass


class MenuUpdateView(_MenuForm, UpdateView):
    pass


class MenuDeleteView(_ScopedDelete):
    model = Menu
    success_url = reverse_lazy("control:cms_menus")


class _MenuScopedView(ActiveProjectMixin, View):
    def _menu(self):
        menu = get_object_or_404(Menu, pk=self.kwargs["pk"])
        if menu.project_id != self.active_project.pk:
            raise Http404
        return menu

    def _item(self, menu):
        return get_object_or_404(MenuItem, pk=self.kwargs["item_pk"], menu=menu)

    def _next_order(self, menu, parent_id):
        last = (
            menu.items.filter(parent_id=parent_id)
            .order_by("-order", "-id").values_list("order", flat=True).first()
        )
        return (last or 0) + 1


def _renumber(menu, parent_id):
    """Rewrite ``order`` to 1..n for one sibling group so up/down stays sane."""
    sibs = list(menu.items.filter(parent_id=parent_id).order_by("order", "id"))
    for i, s in enumerate(sibs, start=1):
        if s.order != i:
            # .save(), not .update() -- the storefront nav cache only busts
            # off MenuItem's post_save signal (apps.core.signals), which a
            # queryset .update() skips, leaving the live site's menu stale.
            s.order = i
            s.save(update_fields=["order"])


class MenuDetailView(ActiveProjectMixin, TemplateView):
    template_name = "control/cms/menu_detail.jinja"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        menu = get_object_or_404(Menu, pk=self.kwargs["pk"], project=self.active_project)

        items = list(
            menu.items.select_related("page", "category").order_by("order", "id")
        )
        by_parent = {}
        for it in items:
            by_parent.setdefault(it.parent_id, []).append(it)
        for it in items:
            it.child_items = by_parent.get(it.id, [])

        used_pages = {it.page_id for it in items if it.page_id}
        used_cats = {it.category_id for it in items if it.category_id}

        ctx["menu"] = menu
        ctx["tree"] = by_parent.get(None, [])
        ctx["top_items"] = by_parent.get(None, [])
        ctx["pages"] = [
            p for p in Page.objects.filter(project=self.active_project)
            .only("title", "slug", "status", "published_at", "kind")
            if p.is_live and p.id not in used_pages
        ]
        ctx["categories"] = [
            c for c in Category.objects.filter(project=self.active_project, is_active=True)
            if c.id not in used_cats
        ]
        ctx["edit_form"] = MenuItemEditForm()
        return ctx


class MenuQuickAddView(_MenuScopedView):
    """Add one or more items in a single click — pages, categories or a link."""

    def post(self, request, *args, **kwargs):
        menu = self._menu()
        kind = request.POST.get("kind", "")
        parent_id = request.POST.get("parent") or None
        if parent_id:
            parent = MenuItem.objects.filter(
                pk=parent_id, menu=menu, parent__isnull=True
            ).first()
            parent_id = parent.pk if parent else None

        added = 0
        order = self._next_order(menu, parent_id)

        if kind == "pages":
            pages = Page.objects.filter(
                project=self.active_project, pk__in=request.POST.getlist("page_ids"),
            )
            for p in pages:
                MenuItem.objects.create(
                    menu=menu, parent_id=parent_id, label=p.title,
                    link_type="page", page=p, order=order,
                )
                order += 1
                added += 1
        elif kind == "categories":
            cats = Category.objects.filter(
                project=self.active_project, pk__in=request.POST.getlist("category_ids"),
            )
            for c in cats:
                MenuItem.objects.create(
                    menu=menu, parent_id=parent_id, label=c.name,
                    link_type="category", category=c, order=order,
                )
                order += 1
                added += 1
        elif kind == "link":
            label = (request.POST.get("label") or "").strip()
            url = (request.POST.get("url") or "").strip()
            if label and url:
                MenuItem.objects.create(
                    menu=menu, parent_id=parent_id, label=label,
                    link_type="external" if url.startswith("http") else "url",
                    url=url, open_in_new_tab=bool(request.POST.get("open_in_new_tab")),
                    order=order,
                )
                added = 1
            else:
                messages.error(request, "A link needs both a label and a URL.")

        if added:
            record_audit(actor=request.user, project=self.active_project,
                         action=AuditLog.Action.UPDATE, target=menu, request=request)
            messages.success(request, f"Added {added} item(s).")
        return redirect("control:cms_menu_detail", pk=menu.pk)


class MenuItemUpdateView(_MenuScopedView):
    def post(self, request, *args, **kwargs):
        menu = self._menu()
        item = self._item(menu)
        form = MenuItemEditForm(request.POST, instance=item)
        if form.is_valid():
            form.save()
            messages.success(request, "Saved.")
        else:
            messages.error(request, "; ".join(f"{k}: {v[0]}" for k, v in form.errors.items()))
        return redirect("control:cms_menu_detail", pk=menu.pk)


class MenuItemMoveView(_MenuScopedView):
    """Reorder / (un)nest an item — this is how a merchant builds a dropdown."""

    def post(self, request, *args, **kwargs):
        menu = self._menu()
        item = self._item(menu)
        action = request.POST.get("action", "")

        sibs = list(
            menu.items.filter(parent_id=item.parent_id).order_by("order", "id")
        )
        idx = next((i for i, s in enumerate(sibs) if s.pk == item.pk), 0)

        if action in ("up", "down"):
            swap_with = sibs[idx - 1] if action == "up" and idx > 0 else (
                sibs[idx + 1] if action == "down" and idx < len(sibs) - 1 else None
            )
            if swap_with is not None:
                item.order, swap_with.order = swap_with.order, item.order
                # Individual .save() calls, not bulk_update() -- bulk_update()
                # skips MenuItem's post_save signal, so the storefront's
                # cached nav never busted and a reorder looked like it did
                # nothing on the live site.
                item.save(update_fields=["order"])
                swap_with.save(update_fields=["order"])
        elif action == "indent":
            # Nest under the sibling directly above — one level only.
            if item.parent_id is None and idx > 0:
                new_parent = sibs[idx - 1]
                item.parent = new_parent
                item.order = self._next_order(menu, new_parent.pk)
                # its own children can't go two deep — lift them to top level
                item.children.update(parent=None)
                item.save(update_fields=["parent", "order", "updated_at"])
                _renumber(menu, None)
        elif action == "outdent":
            if item.parent_id is not None:
                grandparent_id = item.parent.parent_id  # always None (1 level)
                old_parent_order = item.parent.order
                item.parent_id = grandparent_id
                item.save(update_fields=["parent", "updated_at"])
                _renumber(menu, grandparent_id)
                # drop it just after its old parent -- .save(), not .update(),
                # same cache-bust reason as above
                item.order = old_parent_order
                item.save(update_fields=["order"])
                _renumber(menu, grandparent_id)

        record_audit(actor=request.user, project=self.active_project,
                     action=AuditLog.Action.UPDATE, target=menu, request=request)
        return redirect("control:cms_menu_detail", pk=menu.pk)


class MenuItemDeleteView(_MenuScopedView):
    def post(self, request, *args, **kwargs):
        menu = self._menu()
        MenuItem.objects.filter(pk=kwargs["item_pk"], menu=menu).delete()
        _renumber(menu, None)
        messages.success(request, "Item removed.")
        return redirect("control:cms_menu_detail", pk=menu.pk)


# --- Theme -----------------------------------------------------

class ThemeSettingsView(ActiveProjectMixin, UpdateView):
    form_class = ThemeSettingsForm
    template_name = "control/cms/theme_form.jinja"
    success_url = reverse_lazy("control:cms_theme")

    def get_object(self, queryset=None):
        obj, _ = ThemeSettings.objects.get_or_create(project=self.active_project)
        return obj

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["project"] = self.active_project
        return kwargs

    def form_valid(self, form):
        from apps.cms import section_titles as section_titles_catalogue
        from apps.cms.skins import skin_for_project

        skin = skin_for_project(self.active_project)
        slug = skin.slug if skin else "default"
        titles = dict(form.instance.section_titles or {})
        for key, _default in section_titles_catalogue.titles_for_skin(slug):
            field_name = f"title__{key}"
            if field_name not in self.request.POST:
                continue
            val = self.request.POST.get(field_name, "").strip()
            if val:
                titles[key] = val
            else:
                titles.pop(key, None)
        form.instance.section_titles = titles

        response = super().form_valid(form)
        record_audit(actor=self.request.user, project=self.active_project,
                     action=AuditLog.Action.UPDATE, target=self.object, request=self.request)
        messages.success(self.request, "Theme saved.")
        return response

    def get_context_data(self, **kwargs):
        from apps.cms import homepage_sections
        from apps.cms import section_titles as section_titles_catalogue
        from apps.cms.skins import skin_for_project

        ctx = super().get_context_data(**kwargs)
        skin = skin_for_project(self.active_project)
        slug = skin.slug if skin else "default"
        order = homepage_sections.effective_order(slug, self.object.homepage_sections)
        labels = dict(homepage_sections.sections_for_skin(slug))
        ctx["section_order"] = [{"key": k, "label": labels.get(k, k)} for k in order]
        saved_titles = self.object.section_titles or {}
        ctx["title_fields"] = [
            {"key": key, "default": default, "value": saved_titles.get(key, "")}
            for key, default in section_titles_catalogue.titles_for_skin(slug)
        ]
        return ctx


class ThemeSectionMoveView(ActiveProjectMixin, View):
    """Up/down reorder for the "Homepage section order" panel on the theme
    screen — mirrors MenuItemMoveView's action-based POST, just against a
    plain list on one row instead of sibling DB rows."""

    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        from apps.cms import homepage_sections
        from apps.cms.skins import skin_for_project

        theme, _ = ThemeSettings.objects.get_or_create(project=self.active_project)
        skin = skin_for_project(self.active_project)
        slug = skin.slug if skin else "default"
        key = request.POST.get("key", "")
        direction = request.POST.get("direction", "")
        theme.homepage_sections = homepage_sections.move(
            slug, theme.homepage_sections, key, direction
        )
        theme.save(update_fields=["homepage_sections", "updated_at"])
        record_audit(actor=request.user, project=self.active_project,
                     action=AuditLog.Action.UPDATE, target=theme,
                     changes={"homepage_sections": theme.homepage_sections}, request=request)
        return redirect("control:cms_theme")


class StoreProfileView(ActiveProjectMixin, UpdateView):
    form_class = StoreProfileForm
    template_name = "control/cms/store_profile_form.jinja"
    success_url = reverse_lazy("control:cms_store_profile")

    def get_object(self, queryset=None):
        obj, _ = StoreProfile.objects.get_or_create(project=self.active_project)
        return obj

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["project"] = self.active_project
        return kwargs

    def get_context_data(self, **kwargs):
        from apps.control.models import StoreBackupSnapshot

        ctx = super().get_context_data(**kwargs)
        # Safety backups taken before a demo reset/remove — shown on the Demo
        # content card with a one-click Restore.
        ctx["safety_backups"] = list(
            StoreBackupSnapshot.objects.filter(project=self.active_project, includes_orders=False)
            .exclude(label="").order_by("-created_at")[:3]
        )
        return ctx

    def form_valid(self, form):
        response = super().form_valid(form)
        record_audit(actor=self.request.user, project=self.active_project,
                     action=AuditLog.Action.UPDATE, target=self.object, request=self.request)
        messages.success(self.request, "Store profile saved.")
        return response


def _safety_backup(request, project, label):
    """Snapshot the store before a destructive demo action. Returns the
    snapshot, or ``None`` after flashing an error — the caller must then stop
    (a wipe with no way back is never acceptable here)."""
    from apps.control import safety_backup
    from apps.control.store_backup import BackupError

    try:
        return safety_backup.take(project, label)
    except BackupError as exc:
        messages.error(request, f"Couldn't make the safety backup, so nothing was changed: {exc}")
    except Exception:  # noqa: BLE001 - storage / disk errors
        import logging

        logging.getLogger(__name__).exception("safety backup failed for project %s", project.pk)
        messages.error(request, "Couldn't make the safety backup, so nothing was changed. Please try again.")
    return None


class DemoContentRemoveView(ActiveProjectMixin, View):
    """One-click wipe of the auto-seeded demo catalogue / banners / pages.

    Deletes only the rows the seeder recorded on ``feature_flags``; anything the
    owner has added stays. POST-only. A safety backup is taken first.
    """

    def post(self, request, *args, **kwargs):
        from apps.control.starter_content import is_seeded, remove_starter_content

        nxt = safe_next(request, request.POST.get("next"), "control:product_list")
        if not is_seeded(self.active_project):
            messages.info(request, "No demo content to remove.")
            return redirect(nxt)
        if _safety_backup(request, self.active_project, "Before removing demo content") is None:
            return redirect(nxt)
        remove_starter_content(self.active_project)
        record_audit(actor=request.user, project=self.active_project,
                     action=AuditLog.Action.DELETE, target=self.active_project,
                     changes={"demo_content": "removed"}, request=request)
        messages.success(
            request,
            "Demo content removed. A backup was saved first — if anything looks wrong, "
            "restore it from Store profile → Demo content.",
        )
        return redirect(nxt)


class DemoContentImportView(ActiveProjectMixin, View):
    """Wipe this store's catalogue + CMS content and replace it with a fresh
    demo set. Destructive — gated behind a typed "DELETE" confirmation, for
    existing stores that want to start from the template. A safety backup is
    taken first so the previous catalogue can be restored.
    """

    def post(self, request, *args, **kwargs):
        from apps.control.starter_content import reset_and_seed

        if (request.POST.get("confirm") or "").strip() != "DELETE":
            messages.error(request, 'Type DELETE to confirm — nothing was changed.')
            return redirect(safe_next(request, request.POST.get("next"), "control:cms_store_profile"))

        if _safety_backup(request, self.active_project, "Before demo reset") is None:
            return redirect(safe_next(request, request.POST.get("next"), "control:cms_store_profile"))

        counts = reset_and_seed(self.active_project)
        record_audit(actor=request.user, project=self.active_project,
                     action=AuditLog.Action.DELETE, target=self.active_project,
                     changes={"demo_import": "wiped + reseeded", "removed": counts},
                     request=request)
        messages.success(
            request,
            "Store reset and demo content imported. Your previous catalogue was backed up "
            "automatically — restore it any time from Store profile → Demo content. "
            "Edit the samples, then swap in your own images.",
        )
        return redirect("control:product_list")


class DemoBackupRestoreView(ActiveProjectMixin, View):
    """Put the store back to a safety backup taken before a demo action.
    Catalogue / CMS / theme only — orders and customers are never touched."""

    def post(self, request, pk, *args, **kwargs):
        from apps.control.models import StoreBackupSnapshot

        snap = get_object_or_404(StoreBackupSnapshot, pk=pk, project=self.active_project,
                                 includes_orders=False)
        nxt = safe_next(request, request.POST.get("next"), "control:cms_store_profile")

        from .tasks import queue_store_restore

        queue_store_restore(
            self.active_project, snap.archive.read(), actor=request.user,
            include_sensitive=False, source_label=f"safety backup {snap.created_at:%d %b %Y, %H:%M}",
        )
        record_audit(actor=request.user, project=self.active_project,
                     action=AuditLog.Action.UPDATE, target=self.active_project,
                     changes={"restored_backup": snap.label, "taken": snap.created_at.isoformat()},
                     request=request)
        messages.info(request, f"Restoring your store from the backup taken "
                               f"{snap.created_at:%d %b %Y, %H:%M} UTC in the background — "
                               f"reload the page to check progress.")
        return redirect(nxt)
