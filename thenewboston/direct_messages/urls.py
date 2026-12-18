from django.urls import path

from .views import (
    ConversationBlockView,
    ConversationListView,
    ConversationMessagesView,
    ConversationMessageView,
    ConversationReadView,
    ConversationUnreadCountView,
)

# A conversation is named by the member it is with: two members have one conversation, whether it has begun or not
urlpatterns = [
    path('conversations', ConversationListView.as_view()),
    path('conversations/unread-count', ConversationUnreadCountView.as_view()),
    path('conversations/<int:user_id>/block', ConversationBlockView.as_view()),
    path('conversations/<int:user_id>/messages', ConversationMessagesView.as_view()),
    path('conversations/<int:user_id>/messages/<int:message_id>', ConversationMessageView.as_view()),
    path('conversations/<int:user_id>/read', ConversationReadView.as_view()),
]
