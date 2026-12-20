from django.contrib import admin

from .models import Currency, FeaturedCurrency, Mint, Whitepaper


@admin.register(Currency)
class CurrencyAdmin(admin.ModelAdmin):
    # Lets a featured currency be picked by typing its ticker
    search_fields = ('ticker',)


@admin.register(FeaturedCurrency)
class FeaturedCurrencyAdmin(admin.ModelAdmin):
    autocomplete_fields = ('currency',)
    list_display = ('currency', 'position', 'is_active', 'headline')
    list_editable = ('position', 'is_active')
    list_select_related = ('currency',)


@admin.register(Mint)
class MintAdmin(admin.ModelAdmin):
    list_select_related = ('currency', 'owner')


@admin.register(Whitepaper)
class WhitepaperAdmin(admin.ModelAdmin):
    list_select_related = ('currency',)
