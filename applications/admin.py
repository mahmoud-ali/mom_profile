import json

from django import forms
from django.contrib import admin, messages
from django.contrib.admin import RelatedOnlyFieldListFilter
from django.contrib.admin.widgets import AutocompleteSelect
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import path, reverse

from roles.roles import scoped_company_types
from roles.scoping import CompanyTypeScopedAdminMixin

from companies.models import Agreement, FinancialPosition, TechnicalPosition

from .forms import build_application_form
from .kpis import compute_kpis, format_duration
from .models import (
    Application,
    ApplicationAttachment,
    ApplicationDetail,
    ApplicationDetailField,
    ApplicationField,
    ApplicationType,
    EVENT_LABELS_BY_CATEGORY,
    WorkingHoursSchedule,
    valid_event_labels,
)
from .workflow import (
    ENTRY_FIELD_NAMES,
    ApplicationStatus,
    FINAL_DECISION_STATUSES,
    Recommendation,
    can_edit_committee_attachment,
    entry_fields_for,
    is_editable,
)

admin.site.title = "منصة خدمات الشركات"
admin.site.site_title = "منصة خدمات الشركات"
admin.site.site_header = "منصة خدمات الشركات"
admin.site.site_url = None

class UsedApplicationTypeFilter(RelatedOnlyFieldListFilter):
    """Related-only app_type filter: shows only types that have applications.

    RelatedOnlyFieldListFilter hides itself when there is a single used type
    (len(choices) + 0 > 1); keep it visible whenever at least one type is
    used so the filter is always available.
    """

    def has_output(self):
        return len(self.lookup_choices) >= 1


class ApplicationTypeForm(forms.ModelForm):
    """Renders event_label as a dropdown of the selected category's event types."""

    class Meta:
        model = ApplicationType
        fields = "__all__"

    class Media:
        js = ("js/application_type_event.js",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Always render ALL categories' options so the JS can rebuild the list
        # when the category changes (works on the add page too, where no
        # category is selected yet). "other" appears in every category; dedupe.
        all_choices = [
            (value, label)
            for labels in EVENT_LABELS_BY_CATEGORY.values()
            for value, label in labels
        ]
        choices = [("", "—")] + list(dict.fromkeys(all_choices))
        current = self.instance.event_label if self.instance else ""
        if current and current not in [value for value, _ in choices]:
            choices.append((current, current))  # keep legacy values editable
        self.fields["event_label"] = forms.ChoiceField(
            label="نوع الحدث التاريخي", required=False, choices=choices
        )
        self.fields["event_label"].widget.attrs["data-event-labels"] = json.dumps(
            {category_value: list(labels) for category_value, labels in EVENT_LABELS_BY_CATEGORY.items()}
        )


@admin.register(ApplicationType)
class ApplicationTypeAdmin(admin.ModelAdmin):
    form = ApplicationTypeForm
    list_display = (
        "arabic_name",
        "company_type",
        "model_name",
        "event_category",
        "event_label",
    )
    list_filter = ("company_type", "event_category")
    search_fields = ("arabic_name", "verbose_name", "model_name")
    fieldsets = (
        (None, {"fields": ("company_type", "model_name", "verbose_name", "arabic_name")}),
        ("الاستمارة", {"fields": ("attachments", "form_fields", "field_specs", "field_layout")}),
        ("التفاصيل", {"fields": ("detail_models", "detail_fields", "detail_specs")}),
        ("القيود", {"fields": ("contract_types",)}),
        ("الحدث التاريخي (عند الاعتماد)", {"fields": ("event_category", "event_label")}),
    )


@admin.register(WorkingHoursSchedule)
class WorkingHoursScheduleAdmin(admin.ModelAdmin):
    list_display = ("name", "start_date", "end_date", "work_start", "work_end", "working_weekdays")


class CommitteeRecommendationForm(forms.Form):
    """Small decision form for the committee slideshow.

    The slideshow only ever advances a «قيد المعالجة» application to
    «توصية اللجنة», so it needs just the committee decision + its notes; the
    rest of the workflow (who/when) is recorded by transition_application().
    """

    committee_recommendation = forms.ChoiceField(
        label="توصية اللجنة",
        choices=Recommendation.choices,
        required=True,
    )
    committee_recommendation_notes = forms.CharField(
        label="ملاحظات توصية اللجنة",
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
    )
    committee_attachment = forms.FileField(
        label="مرفق اللجنة",
        required=False,
    )


@admin.register(Application)
class ApplicationAdmin(CompanyTypeScopedAdminMixin, admin.ModelAdmin):
    """Type-driven application entry.

    The change page renders the header plus the form generated from the
    ApplicationType (form fields, attachments, detail rows). Generic
    label/value editors are replaced by this generated form.
    """

    list_display = ("agreement", "app_type", "status", "submitted_at", "reviewed_by")
    # app_type filter shows only types that actually have applications
    # (scope-aware: based on get_queryset, so scoped roles see their types only).
    list_filter = (
        "status",
        "agreement__company__company_type",
        ("app_type", UsedApplicationTypeFilter),
    )
    search_fields = ("agreement__company__name_ar", "agreement__company__name_en", "notes")
    readonly_fields = (
        "submitted_at",
        "reviewed_at",
        "submitted_by",
        "reviewed_by",
        "transition_history",
    )
    fields = ("agreement", "app_type", "status", "notes")

    def transition_history(self, obj):
        if obj is None or not obj.pk:
            return "—"
        labels = dict(ApplicationStatus.choices)
        rows = []
        for t in obj.transitions.select_related("user").order_by("timestamp", "id"):
            from_label = "الإنشاء" if t.from_status is None else labels.get(t.from_status, t.from_status)
            to_label = labels.get(t.to_status, t.to_status)
            actor = t.user.username if t.user else "—"
            rows.append(
                f"<tr><td>{t.timestamp:%Y-%m-%d %H:%M}</td>"
                f"<td>{from_label} ← {to_label}</td>"
                f"<td>{actor}</td>"
                f"<td>{format_duration(t.duration_seconds)}</td></tr>"
            )
        if not rows:
            return "—"
        body = "".join(rows)
        from django.utils.html import format_html

        return format_html(
            '<table class="transition-history" style="width:100%;border-collapse:collapse">'
            "<thead><tr><th>الوقت</th><th>التحول</th><th>المستخدم</th><th>المدة في الحالة</th></tr></thead>"
            f"<tbody>{body}</tbody></table>"
        )

    transition_history.short_description = "تحولات الحالة والمدة"

    # ------------------------------------------------ draft-only delete (scoped)

    def has_delete_permission(self, request, obj=None):
        """technical_data_entry may delete DRAFT applications of its own types only.

        obj is None (bulk "delete selected") is disabled for every non-superuser.
        """
        if request.user.is_superuser:
            return True
        if not request.user.has_perm("applications.delete_application"):
            return False
        if obj is None:
            return False  # no bulk delete for non-superusers
        if obj.status != ApplicationStatus.DRAFT:
            return False
        scope = scoped_company_types(request.user)
        return scope is None or obj.agreement.company.company_type in scope

    def delete_queryset(self, request, queryset):
        # Restrict bulk deletion to DRAFT (+ scope) for non-superusers only;
        # superusers keep the full bulk delete.
        if not request.user.is_superuser:
            from roles.roles import company_scope_q

            queryset = queryset.filter(status=ApplicationStatus.DRAFT)
            q = company_scope_q(request.user, Application)
            if q is not None:
                queryset = queryset.filter(q)
        return super().delete_queryset(request, queryset)

    def get_deleted_objects(self, objs, request):
        # Deleting a DRAFT discards the draft's own cascade rows (transitions,
        # attachments, fields, details). Django's default checks delete
        # permission on every related model, which would block the scoped
        # technical_data_entry role; only the Application delete permission
        # (already enforced by has_delete_permission) should matter here.
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        if not request.user.is_superuser:
            perms_needed.clear()
        return deleted_objects, model_count, perms_needed, protected

    class Media:
        js = ("js/application_app_type.js",)

    # ------------------------------------------------------------ dynamic form

    def get_form(self, request, obj=None, change=False, **kwargs):
        app_type = obj.app_type if obj is not None else None
        form = build_application_form(app_type, instance=obj)
        form.current_user = request.user
        form.current_obj = obj
        # This custom form bypasses modelform_factory, so ModelAdmin's
        # formfield_for_foreignkey is never called for the agreement field;
        # apply the scoped-company-type filter and the searchable autocomplete
        # widget here explicitly. The class is freshly built per request, so
        # mutating base_fields is safe.
        from roles.roles import company_scope_q

        q = company_scope_q(request.user, Agreement)
        if q is not None and "agreement" in form.base_fields:
            form.base_fields["agreement"].queryset = Agreement.objects.filter(q)
        if "agreement" in form.base_fields:
            # Pass the ForeignKey itself (like formfield_for_foreignkey does):
            # AutocompleteMixin reads field.model (source model) and field.name
            # to build the autocomplete endpoint params.
            form.base_fields["agreement"].widget = AutocompleteSelect(
                Application._meta.get_field("agreement"),
                self.admin_site,
            )
        if "app_type" in form.base_fields:
            form.base_fields["app_type"].widget = AutocompleteSelect(
                Application._meta.get_field("app_type"),
                self.admin_site,
            )
        return form

    def get_fieldsets(self, request, obj=None):
        # Header fields plus the readonly workflow/audit panels; dynamic
        # sections render via the custom template. The workflow data fields
        # (committee/undersecretary recommendations, minister's decision) are
        # editable + mandatory only at the stage where they must be entered;
        # once a value is recorded it stays visible as read-only (disabled)
        # on every later stage so it never looks lost.
        entry = []
        if obj is not None and obj.pk:
            shown = set(entry_fields_for(obj.status, request.user))
            for name in ENTRY_FIELD_NAMES:
                if getattr(obj, name, ""):
                    shown.add(name)
            entry = [name for name in ENTRY_FIELD_NAMES if name in shown]
        fields = ("agreement", "app_type", "status", "notes", *entry)
        fields = (*fields, *self.get_readonly_fields(request, obj))
        return [(None, {"fields": fields})]

    def save_model(self, request, obj, form, change):
        new_status = form.cleaned_data.get("status", obj.status)
        if not change:
            if new_status != ApplicationStatus.DRAFT:
                raise PermissionDenied("يجب إنشاء الطلب كمسودة أولاً ثم تأكيده لاحقاً.")
            obj.status = ApplicationStatus.DRAFT
            obj.save()
            self._save_dynamic(obj, form)
            return
        # The form already applied the posted status to the instance, so the
        # state machine must see the ORIGINAL status to detect the move.
        current_status = Application.objects.get(pk=obj.pk).status
        transition_to = request.POST.get("_transition_to")
        if transition_to:
            target = transition_to
        elif request.POST.get("_submit_app") and current_status == ApplicationStatus.DRAFT:
            target = ApplicationStatus.SUBMITTED
        else:
            target = new_status
        if is_editable(current_status):
            # Draft: normal editing + optional submission.
            if target != current_status:
                obj.status = current_status
                obj.transition_status(target, request.user)
            obj.save()
            self._save_dynamic(obj, form)
        elif (
            request.POST.get("_save_committee_attachment")
            and can_edit_committee_attachment(current_status, request.user)
        ):
            # Save only the committee attachment on a frozen pre-undersecretary
            # application without advancing status or altering frozen fields.
            db_obj = Application.objects.get(pk=obj.pk)
            uploaded = form.cleaned_data.get("committee_attachment")
            db_obj.committee_attachment = None if uploaded is False else uploaded
            db_obj.save(update_fields=["committee_attachment", "updated_at"])
            obj.committee_attachment = db_obj.committee_attachment
        elif target != current_status:
            # Frozen application: only a real status move may persist — the
            # dynamic data is never rewritten here (skipping _save_dynamic
            # keeps the submitted values, attachments and details intact).
            obj.status = current_status
            recommendation, notes, minister_decision, committee_attachment = None, "", "", None
            if (
                can_edit_committee_attachment(current_status, request.user)
                and "committee_attachment" in form.changed_data
            ):
                uploaded = form.cleaned_data.get("committee_attachment")
                obj.committee_attachment = None if uploaded is False else uploaded
                committee_attachment = uploaded
            if target == ApplicationStatus.COMMITTEE_RECOMMENDATION:
                recommendation = form.cleaned_data.get("committee_recommendation")
                notes = form.cleaned_data.get("committee_recommendation_notes") or ""
                if committee_attachment is None:
                    committee_attachment = form.cleaned_data.get("committee_attachment")
            elif target == ApplicationStatus.UNDERSECRETARY_RECOMMENDATION:
                recommendation = form.cleaned_data.get("undersecretary_recommendation")
                notes = (
                    form.cleaned_data.get("undersecretary_recommendation_notes") or ""
                )
            elif target in FINAL_DECISION_STATUSES:
                minister_decision = form.cleaned_data.get("minister_decision") or ""
            obj.transition_status(
                target,
                request.user,
                recommendation=recommendation,
                notes=notes,
                minister_decision=minister_decision,
                committee_attachment=committee_attachment,
            )
            obj.save()
        # else: no transition on a frozen application -> posted edits are discarded.

    def _save_dynamic(self, obj, form):
        at = obj.app_type
        # Form values -> ApplicationField rows (labels locked to the type).
        for i, label in enumerate(at.form_fields):
            value = form.cleaned_data.get(f"f_{i}") or ""
            ApplicationField.objects.update_or_create(
                application=obj, label=label, defaults={"value": value}
            )
        obj.fields.exclude(label__in=at.form_fields).delete()
        # Attachments -> ApplicationAttachment rows (labels locked to the type).
        for i, label in enumerate(at.attachments):
            uploaded = form.cleaned_data.get(f"a_{i}")
            if uploaded:
                ApplicationAttachment.objects.update_or_create(
                    application=obj, label=label, defaults={"file": uploaded}
                )
        # Detail rows -> ApplicationDetail + ApplicationDetailField (delete + recreate).
        row_keys = sorted({int(k.split("_")[1]) for k in form.fields if k.startswith("dt_")})
        obj.details.all().delete()
        for row in row_keys:
            category = form.cleaned_data.get(f"dt_{row}_cat") or ""
            cells = [
                (col_label, form.cleaned_data.get(f"dt_{row}_{c}") or "")
                for c, col_label in enumerate(at.detail_fields)
            ]
            if not category and not any(value for _, value in cells):
                continue  # empty row
            detail = ApplicationDetail.objects.create(application=obj, category=category, order=row)
            for col_label, value in cells:
                if value:
                    ApplicationDetailField.objects.create(detail=detail, label=col_label, value=value)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        # Generic admin save buttons: always on the add page and for drafts,
        # hidden once the application leaves the draft (transition buttons
        # only). Must be set for the add page too (obj is None there).
        context["show_save_buttons"] = add or (
            obj is not None and obj.status == ApplicationStatus.DRAFT
        )
        context["show_save_committee_attachment"] = bool(
            change
            and obj is not None
            and request.user.is_superuser
            and not is_editable(obj.status)
            and can_edit_committee_attachment(obj.status, request.user)
        )
        if obj is not None:
            form = context["adminform"].form
            at = obj.app_type
            context["app_type"] = at
            context["dynamic_fields"] = [(label, f"f_{i}") for i, label in enumerate(at.form_fields)]
            context["attachment_fields"] = [
                (label, f"a_{i}") for i, label in enumerate(at.attachments)
            ]
            # Layout: column count + titled groups (order follows the group lists).
            layout = at.field_layout or {}
            columns = max(int(layout.get("columns", 1) or 1), 1)
            names_by_label = dict(context["dynamic_fields"])
            grouped_labels = set()
            field_groups = []
            for group in layout.get("groups") or []:
                gfields = []
                for label in group.get("fields") or []:
                    name = names_by_label.get(label)
                    if name:
                        gfields.append((label, name))
                        grouped_labels.add(label)
                if gfields:
                    field_groups.append(
                        {
                            "title": group.get("title", ""),
                            "fields": gfields,
                            "columns": max(int(group.get("columns", columns) or columns), 1),
                        }
                    )
            context["field_groups"] = field_groups
            context["ungrouped_fields"] = [
                (label, name) for label, name in context["dynamic_fields"] if label not in grouped_labels
            ]
            context["field_columns"] = columns
            context["attachment_columns"] = max(
                int(layout.get("attachment_columns", 1) or 1), 1
            )
            context["existing_attachments"] = {a.label: a for a in obj.attachments.all()}
            context["committee_attachment"] = (
                obj.committee_attachment if obj.committee_attachment else None
            )
            context["detail_rows"] = []
            row_keys = sorted({int(k.split("_")[1]) for k in form.fields if k.startswith("dt_")})
            for row in row_keys:
                cols = []
                for c, col_label in enumerate(at.detail_fields):
                    key = f"dt_{row}_{c}"
                    if key in form.fields:
                        cols.append((col_label, form[key]))
                cat_field = form[f"dt_{row}_cat"] if f"dt_{row}_cat" in form.fields else None
                context["detail_rows"].append({"row": row, "cat": cat_field, "cols": cols})
            # Transition buttons: one per status this user may move the
            # application to. After the draft the generic admin save buttons
            # are hidden — the transition buttons are the only way forward.
            labels = dict(ApplicationStatus.choices)
            context["transition_buttons"] = []
            if change:
                for target in sorted(obj.allowed_next_statuses(request.user)):
                    if target == obj.status:
                        continue
                    label = labels.get(target, target)
                    if target == ApplicationStatus.SUBMITTED:
                        label = "تأكيد الطلب"
                    context["transition_buttons"].append((target, label))
        return super().render_change_form(
            request, context, add=add, change=change, form_url=form_url, obj=obj
        )

    def response_add(self, request, obj, post_url_continue=None):
        # After creating the draft header, go to the change page to fill the form.
        url = reverse("admin:applications_application_change", args=[obj.pk])
        return HttpResponseRedirect(url)

    def response_change(self, request, obj):
        if request.POST.get("_save_committee_attachment") and can_edit_committee_attachment(
            obj.status, request.user
        ):
            messages.success(request, "تم حفظ مرفق اللجنة بنجاح.")
            return HttpResponseRedirect(request.path)
        return super().response_change(request, obj)

    # ------------------------------------------------------- transition KPIs

    def get_urls(self):
        urls = super().get_urls()
        info = self.opts.app_label, self.opts.model_name
        custom = [
            path(
                "kpis/",
                self.admin_site.admin_view(self.kpis_view),
                name="%s_%s_kpis" % info,
            ),
            path(
                "committee-slideshow/",
                self.admin_site.admin_view(self.committee_slideshow_view),
                name="%s_%s_committee_slideshow" % info,
            ),
        ]
        return custom + urls

    # ------------------------------------------------------ committee slideshow

    def _committee_slideshow_qs(self):
        """The «قيد المعالجة» applications in deterministic review order."""
        return Application.objects.filter(
            status=ApplicationStatus.UNDER_PROCESSING
        ).order_by("submitted_at", "pk")

    def committee_slideshow_view(self, request):
        """One-at-a-time review of «قيد المعالجة» applications for the committee.

        Each slide shows the application (dynamic form fields, attachments,
        detail rows) plus its full agreement profile, and a small form to record
        «توصية اللجنة» + «ملاحظات توصية اللجنة». Submitting advances the
        application to «توصية اللجنة» via the central workflow and then shows
        the next remaining application.
        """
        user = request.user
        if not (
            user.is_superuser or user.has_perm("applications.can_committee_recommend")
        ):
            raise PermissionDenied("ليست لديك صلاحية تقديم توصية اللجنة.")
        base_url = reverse("admin:applications_application_committee_slideshow")
        ids = list(self._committee_slideshow_qs().values_list("pk", flat=True))
        count = len(ids)

        raw_index = (
            request.GET.get("index", "0")
            if request.method == "GET"
            else request.POST.get("index", "0")
        )
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = 0

        if count == 0:
            return render(
                request,
                "admin/applications/application/committee_slideshow.html",
                {
                    **self.admin_site.each_context(request),
                    "title": "عرض تقديمي للجنة — الطلبات قيد المعالجة",
                    "count": 0,
                    "index": 0,
                    "current": None,
                    "form": CommitteeRecommendationForm(),
                },
            )

        index = max(0, min(index, count - 1))
        form = CommitteeRecommendationForm()
        current_pk = ids[index]

        if request.method == "POST":
            form = CommitteeRecommendationForm(request.POST, request.FILES)
            raw_pk = request.POST.get("app_pk", "")
            posted = None
            if str(raw_pk).isdigit():
                posted = Application.objects.filter(
                    pk=int(raw_pk), status=ApplicationStatus.UNDER_PROCESSING
                ).first()
            if posted is not None and form.is_valid():
                try:
                    posted.transition_status(
                        ApplicationStatus.COMMITTEE_RECOMMENDATION,
                        user,
                        recommendation=form.cleaned_data["committee_recommendation"],
                        notes=form.cleaned_data["committee_recommendation_notes"] or "",
                        committee_attachment=form.cleaned_data.get("committee_attachment"),
                    )
                    # transition_application mutates the instance in memory only;
                    # persist the status + committee recommendation fields.
                    posted.save()
                except PermissionDenied as exc:
                    messages.error(request, str(exc))
                    current_pk = posted.pk
                else:
                    messages.success(request, f"تم حفظ توصية اللجنة: {posted}")
                    # The decided application leaves the snapshot, so the same
                    # index now points at the next remaining application.
                    return HttpResponseRedirect(f"{base_url}?index={index}")
            else:
                if posted is not None:
                    current_pk = posted.pk
                elif str(raw_pk).isdigit():
                    messages.warning(request, "هذا الطلب لم يعد قيد المعالجة.")

        current = (
            Application.objects.select_related("agreement__company", "app_type")
            .prefetch_related(
                "fields",
                "attachments",
                "details__fields",
                "agreement__company__nationalities",
                "agreement__minerals",
                "agreement__legal_events",
                "agreement__financial_events",
                "agreement__technical_events",
            )
            .get(pk=current_pk)
        )

        agreement = current.agreement
        company = agreement.company
        financial = FinancialPosition.objects.filter(agreement=agreement).first()
        technical = TechnicalPosition.objects.filter(agreement=agreement).first()

        details = []
        for d in current.details.all().order_by("order", "id"):
            details.append(
                {"category": d.category, "cells": [(f.label, f.value) for f in d.fields.all()]}
            )

        context = {
            **self.admin_site.each_context(request),
            "title": "عرض تقديمي للجنة — الطلبات قيد المعالجة",
            "index": index,
            "count": count,
            "has_prev": index > 0,
            "has_next": index < count - 1,
            "prev_index": index - 1,
            "next_index": index + 1,
            "current": current,
            "app_type": current.app_type,
            "company": company,
            "agreement": agreement,
            "financial": financial,
            "technical": technical,
            "legal_events": list(agreement.legal_events.all()),
            "financial_events": list(agreement.financial_events.all()),
            "technical_events": list(agreement.technical_events.all()),
            "app_fields": list(current.fields.all()),
            "attachments": list(current.attachments.all()),
            "details": details,
            "form": form,
        }
        return render(
            request, "admin/applications/application/committee_slideshow.html", context
        )

    def kpis_view(self, request):
        user = request.user
        if not (user.is_superuser or user.has_perm("applications.can_review")):
            raise PermissionDenied("ليست لديك صلاحية الاطلاع على مؤشرات الأداء.")
        raw = request.GET.get("days", "")
        days = int(raw) if raw.isdigit() else None
        context = {
            **self.admin_site.each_context(request),
            "kpis": compute_kpis(days=days),
            "days": days,
            "title": "مؤشرات أداء الطلبات",
        }
        return render(request, "admin/applications/application/kpis.html", context)
