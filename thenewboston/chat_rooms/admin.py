from django.contrib import admin

from .models import Membership, MessageReport, ModerationAction, Room, RoomMessage, RoomMessageImage, RoomRestriction


@admin.register(Room)
class RoomAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'kind', 'owner', 'created_date')
    list_filter = ('kind',)
    raw_id_fields = ('owner',)
    readonly_fields = ('avatar', 'description')
    search_fields = ('name',)


@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    list_display = ('id', 'room', 'user', 'role', 'created_date')
    list_filter = ('role',)
    raw_id_fields = ('room', 'user')
    search_fields = ('room__name', 'user__username')


@admin.register(RoomMessage)
class RoomMessageAdmin(admin.ModelAdmin):
    # The list names who wrote where and when. The text is only on the page of a message, as a group is private.
    list_display = ('id', 'room', 'sender', 'created_date')
    raw_id_fields = ('room', 'sender')
    search_fields = ('room__name', 'sender__username')


@admin.register(RoomMessageImage)
class RoomMessageImageAdmin(admin.ModelAdmin):
    list_display = ('id', 'room', 'uploader', 'message', 'image', 'created_date')
    raw_id_fields = ('message', 'room', 'uploader')
    search_fields = ('room__name', 'uploader__username')


@admin.register(RoomRestriction)
class RoomRestrictionAdmin(admin.ModelAdmin):
    list_display = ('id', 'room', 'user', 'kind', 'expires_date', 'created_by', 'created_date')
    list_filter = ('kind',)
    raw_id_fields = ('created_by', 'room', 'user')
    search_fields = ('room__name', 'user__username')


@admin.register(MessageReport)
class MessageReportAdmin(admin.ModelAdmin):
    list_display = ('id', 'message', 'reporter', 'reason', 'is_open', 'created_date')
    list_filter = ('is_open', 'reason')
    raw_id_fields = ('message', 'reporter')
    search_fields = ('details', 'reporter__username')


@admin.register(ModerationAction)
class ModerationActionAdmin(admin.ModelAdmin):
    list_display = ('id', 'room', 'moderator', 'kind', 'target', 'detail', 'created_date')
    list_filter = ('kind',)
    raw_id_fields = ('moderator', 'room', 'target')
    search_fields = ('detail', 'moderator__username', 'room__name', 'target__username')
