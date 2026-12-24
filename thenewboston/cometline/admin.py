from django.contrib import admin

from thenewboston.game_rewards.admin import ReadOnlyLedgerAdmin

from .models import CometPurchase, DailySky, Flight, SkyResult


@admin.register(DailySky)
class DailySkyAdmin(ReadOnlyLedgerAdmin):
    list_display = ('date', 'name', 'seed')


@admin.register(Flight)
class FlightAdmin(ReadOnlyLedgerAdmin):
    list_display = ('id', 'sky', 'user', 'score', 'stars', 'coins', 'coins_paid', 'created_date')
    list_select_related = ('sky', 'user')


@admin.register(SkyResult)
class SkyResultAdmin(ReadOnlyLedgerAdmin):
    list_display = ('id', 'sky', 'user', 'best_score', 'flights', 'coins_paid')
    list_select_related = ('sky', 'user')


@admin.register(CometPurchase)
class CometPurchaseAdmin(ReadOnlyLedgerAdmin):
    list_display = ('id', 'user', 'comet', 'price', 'created_date')
    list_select_related = ('user',)
