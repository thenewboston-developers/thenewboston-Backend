from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from . import services
from .models import Account, Card, GameTransfer, Listing, Match, Player, WalletEvent


class GrantForm(forms.Form):
    amount = forms.IntegerField(
        min_value=1, max_value=services.MAX_COINS, help_text='Coins to mint and grant to this player.'
    )
    reason = forms.CharField(max_length=250, initial='Manual admin grant')


@admin.register(Player)
class PlayerAdmin(admin.ModelAdmin):
    list_display = ['user', 'account', 'created_at', 'grant_link']
    search_fields = ['user__username', 'account__account_number']
    readonly_fields = ['user', 'account', 'created_at', 'deck', 'grant_link']
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='Mint coins')
    def grant_link(self, obj):
        return format_html('<a href="{}">Grant coins</a>', reverse('admin:hearthfront_player_grant', args=[obj.pk]))

    def get_urls(self):
        return [
            path('<int:player_id>/grant/', self.admin_site.admin_view(self.grant_view), name='hearthfront_player_grant')
        ] + super().get_urls()

    def grant_view(self, request, player_id):
        player = self.get_object(request, player_id)
        if not player or not self.has_change_permission(request, player):
            raise PermissionDenied
        form = GrantForm(request.POST or None)
        if request.method == 'POST' and form.is_valid():
            try:
                services.grant_coins(
                    player.user.username,
                    form.cleaned_data['amount'],
                    actor=request.user,
                    reason=form.cleaned_data['reason'],
                )
            except services.GameError as exc:
                form.add_error(None, str(exc))
            else:
                self.message_user(
                    request,
                    f'Granted {form.cleaned_data["amount"]} coins to {player.user.username}.',
                    messages.SUCCESS,
                )
                return redirect('admin:hearthfront_player_change', player.pk)
        return render(
            request,
            'admin/hearthfront/grant_coins.html',
            {
                **self.admin_site.each_context(request),
                'title': f'Grant coins to {player.user.username}',
                'form': form,
                'player': player,
                'opts': self.model._meta,
            },
        )


class AuditAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WalletEvent)
class WalletEventAdmin(AuditAdmin):
    list_display = ['created_at', 'player', 'amount', 'kind', 'actor', 'description']
    list_filter = ['kind']
    search_fields = ['player__user__username', 'description']


@admin.register(Card)
class CardAdmin(AuditAdmin):
    list_display = ['definition_id', 'owner', 'starter', 'health', 'xp', 'matches', 'destroyed_at']
    list_filter = ['starter', 'definition_id']
    search_fields = ['owner__user__username']


@admin.register(Listing)
class ListingAdmin(AuditAdmin):
    list_display = ['card', 'seller', 'buyer', 'price', 'status']
    list_filter = ['status']


@admin.register(Match)
class MatchAdmin(AuditAdmin):
    list_display = ['id', 'player', 'status', 'created_at', 'finished_at']
    exclude = ['ai_plan']
    list_filter = ['status']


@admin.register(Account)
class AccountAdmin(AuditAdmin):
    list_display = ['account_number', 'balance']
    search_fields = ['account_number', 'player__user__username']


@admin.register(GameTransfer)
class GameTransferAdmin(AuditAdmin):
    list_display = ['created_at', 'sender', 'recipient', 'amount', 'transaction_fee']
    search_fields = ['sender__player__user__username', 'recipient__player__user__username', 'id']
