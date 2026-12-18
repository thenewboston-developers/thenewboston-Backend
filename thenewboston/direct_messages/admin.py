from django.contrib import admin

from .models import Conversation, DirectMessage, DirectMessageBlock


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = ('id', 'user_one', 'user_two', 'last_message_date', 'created_date')
    list_select_related = ('user_one', 'user_two')
    raw_id_fields = ('initiator', 'last_message', 'user_one', 'user_two')
    readonly_fields = ('created_date', 'modified_date')
    search_fields = ('user_one__username', 'user_two__username')


@admin.register(DirectMessage)
class DirectMessageAdmin(admin.ModelAdmin):
    # The list names who wrote to whom and when. The text is only on the page of a message.
    list_display = ('id', 'conversation', 'sender', 'created_date')
    list_select_related = ('conversation', 'sender')
    raw_id_fields = ('conversation', 'sender')
    readonly_fields = ('created_date', 'modified_date')
    search_fields = ('sender__username',)


@admin.register(DirectMessageBlock)
class DirectMessageBlockAdmin(admin.ModelAdmin):
    list_display = ('id', 'blocker', 'blocked', 'created_date')
    list_select_related = ('blocker', 'blocked')
    raw_id_fields = ('blocker', 'blocked')
    readonly_fields = ('created_date', 'modified_date')
    search_fields = ('blocker__username', 'blocked__username')
