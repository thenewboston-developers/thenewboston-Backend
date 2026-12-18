"""Moderation. Bounties, escrow and receipts are read only here: money moves only through `services.py`.

Staff resolve disputes on a dedicated page that calls the same audited settlement service as an approval, and
requires the `marketplace.resolve_bountydispute` permission and a written reason.
"""

import uuid

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from rest_framework.exceptions import APIException

from . import services
from .constants import REASON_MAX_LENGTH
from .models import (
    Bounty,
    BountyApplication,
    BountyDispute,
    BountyEscrow,
    BountyEvent,
    BountyLedgerEntry,
    BountyStatus,
    BountySubmission,
    DisputeResolution,
)


class ReadOnlyAdminMixin:
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ReadOnlyInline(ReadOnlyAdminMixin, admin.TabularInline):
    extra = 0
    show_change_link = False

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]


class EscrowInline(ReadOnlyInline):
    model = BountyEscrow
    fields = ('amount', 'status', 'currency', 'funding_entry', 'settlement_entry', 'created_date', 'modified_date')


class LedgerInline(ReadOnlyInline):
    model = BountyLedgerEntry
    fields = ('entry_type', 'amount', 'wallet', 'actor', 'created_date')


class ApplicationInline(ReadOnlyInline):
    model = BountyApplication
    fields = ('applicant', 'status', 'estimated_days', 'proposal', 'experience', 'links', 'created_date', 'decided_at')


class SubmissionInline(ReadOnlyInline):
    model = BountySubmission
    fields = (
        'number',
        'pull_request_url',
        'summary',
        'deliverable_urls',
        'testing_notes',
        'revision_feedback',
        'created_date',
    )


class EventInline(ReadOnlyInline):
    model = BountyEvent
    fields = ('version', 'event_type', 'from_status', 'to_status', 'actor', 'ledger_entry', 'metadata', 'created_date')


class TimeoutPassedFilter(admin.SimpleListFilter):
    title = 'timeout'
    parameter_name = 'timeout'

    def lookups(self, request, model_admin):
        return [('passed', 'Timeout passed (the sweep is behind)')]

    def queryset(self, request, queryset):
        if self.value() == 'passed':
            return queryset.filter(timeout_at__lte=timezone.now())
        return queryset


@admin.register(Bounty)
class BountyAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    date_hierarchy = 'created_date'
    inlines = [EscrowInline, LedgerInline, ApplicationInline, SubmissionInline, EventInline]
    list_display = ('id', 'title', 'status', 'reward', 'creator', 'developer', 'timeout_at', 'created_date')
    list_filter = ('status', 'category', TimeoutPassedFilter)
    list_select_related = ('creator', 'developer')
    search_fields = ('title', 'creator__username', 'developer__username')

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in Bounty._meta.fields]


@admin.register(BountyLedgerEntry)
class BountyLedgerEntryAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('id', 'bounty', 'entry_type', 'amount', 'wallet', 'actor', 'created_date')
    list_filter = ('entry_type',)
    list_select_related = ('bounty', 'wallet__owner', 'wallet__currency', 'actor')


@admin.register(BountyEscrow)
class BountyEscrowAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('bounty', 'amount', 'status', 'created_date', 'modified_date')
    list_filter = ('status',)
    list_select_related = ('bounty',)


class ResolveDisputeForm(forms.Form):
    resolution = forms.ChoiceField(choices=DisputeResolution.choices, widget=forms.RadioSelect)
    reason = forms.CharField(
        max_length=REASON_MAX_LENGTH,
        widget=forms.Textarea(attrs={'rows': 6, 'cols': 80}),
        help_text='Required. Both parties are told the outcome and this reason.',
    )
    # Generated when the page loads, so submitting the form twice resolves the dispute once
    request_id = forms.UUIDField(widget=forms.HiddenInput)


@admin.register(BountyDispute)
class BountyDisputeAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ('bounty', 'previous_status', 'opened_by', 'created_date', 'resolution', 'resolved_at', 'resolve')
    list_filter = ('resolution', 'previous_status')
    list_select_related = ('bounty', 'opened_by')
    readonly_fields = (
        'bounty_link',
        'opened_by',
        'reason',
        'previous_status',
        'created_date',
        'resolution',
        'resolution_reason',
        'resolved_by',
        'resolved_at',
    )
    fields = readonly_fields

    @admin.display(description='Bounty')
    def bounty_link(self, obj):
        url = reverse('admin:marketplace_bounty_change', args=[obj.bounty_id])
        return format_html('<a href="{}">{}</a> (applications, submissions, escrow and history)', url, obj.bounty)

    @admin.display(description='Action')
    def resolve(self, obj):
        if obj.is_resolved:
            return '—'
        return format_html(
            '<a href="{}">Resolve</a>', reverse('admin:marketplace_bountydispute_resolve', args=[obj.pk])
        )

    def get_urls(self):
        return [
            path(
                '<int:dispute_id>/resolve/',
                self.admin_site.admin_view(self.resolve_view),
                name='marketplace_bountydispute_resolve',
            ),
        ] + super().get_urls()

    def resolve_view(self, request, dispute_id):
        if not services.can_resolve_disputes(request.user):
            raise PermissionDenied
        dispute = get_object_or_404(
            BountyDispute.objects.select_related('bounty__creator', 'bounty__developer'), pk=dispute_id
        )
        bounty = dispute.bounty
        if request.method == 'POST':
            form = ResolveDisputeForm(request.POST)
            if form.is_valid():
                try:
                    services.resolve_dispute(
                        bounty_id=bounty.pk,
                        actor=request.user,
                        resolution=form.cleaned_data['resolution'],
                        reason=form.cleaned_data['reason'],
                        request_id=form.cleaned_data['request_id'],
                    )
                except (APIException, IntegrityError) as error:
                    detail = getattr(error, 'detail', None) or str(error)
                    messages.error(request, f'The dispute was not resolved: {detail}')
                else:
                    messages.success(request, f'Dispute on "{bounty.title}" resolved.')
                    return redirect('admin:marketplace_bounty_change', bounty.pk)
        else:
            form = ResolveDisputeForm(initial={'request_id': uuid.uuid4()})
        selection = bounty.events.filter(event_type='developer_selected').first()
        context = {
            **self.admin_site.each_context(request),
            'agreed_terms': selection.metadata if selection else {},
            'bounty': bounty,
            'bounty_url': reverse('admin:marketplace_bounty_change', args=[bounty.pk]),
            'dispute': dispute,
            'escrow': getattr(bounty, 'escrow', None),
            'form': form,
            'is_disputed': bounty.status == BountyStatus.DISPUTED,
            'opts': self.model._meta,
            'submissions': bounty.submissions.all(),
            'title': f'Resolve dispute: {bounty.title}',
        }
        return TemplateResponse(request, 'admin/marketplace/bountydispute/resolve.html', context)
