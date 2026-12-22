from django.urls import path

from . import interaction_views, views

urlpatterns = [
    path('rooms', views.RoomsView.as_view()),
    path('rooms/channels', views.ChannelsView.as_view()),
    path('rooms/post-options', views.PostOptionsView.as_view()),
    path('rooms/<int:room_id>', views.RoomDetailView.as_view()),
    path('rooms/<int:room_id>/images', views.RoomImagesView.as_view()),
    path('rooms/<int:room_id>/join', views.JoinChannelView.as_view()),
    path('rooms/<int:room_id>/leave', views.LeaveRoomView.as_view()),
    path('rooms/<int:room_id>/members', views.AddMembersView.as_view()),
    path('rooms/<int:room_id>/members/<int:user_id>', views.RemoveMemberView.as_view()),
    path('rooms/<int:room_id>/popular', views.PopularRoomMessagesView.as_view()),
    path('rooms/<int:room_id>/messages', views.RoomMessagesView.as_view()),
    path('rooms/<int:room_id>/messages/<int:message_id>', views.RoomMessageView.as_view()),
    path('rooms/<int:room_id>/messages/<int:message_id>/comments', interaction_views.RoomCommentsView.as_view()),
    path(
        'rooms/<int:room_id>/messages/<int:message_id>/comments/<int:comment_id>',
        interaction_views.RoomCommentView.as_view(),
    ),
    path('rooms/<int:room_id>/messages/<int:message_id>/like', interaction_views.RoomLikeView.as_view()),
    path('rooms/<int:room_id>/messages/<int:message_id>/likes', interaction_views.RoomLikesView.as_view()),
    path('rooms/<int:room_id>/messages/<int:message_id>/reactions', interaction_views.RoomReactionView.as_view()),
    path('rooms/<int:room_id>/messages/<int:message_id>/report', views.MessageReportView.as_view()),
    path('rooms/<int:room_id>/messages/<int:message_id>/reports', views.MessageReportsView.as_view()),
    path('rooms/<int:room_id>/moderation', views.ModerationView.as_view()),
    path('rooms/<int:room_id>/moderators/<int:user_id>', views.ModeratorView.as_view()),
    path('rooms/<int:room_id>/read', views.ReadRoomView.as_view()),
    path('rooms/<int:room_id>/restrictions', views.RestrictionsView.as_view()),
    path('rooms/<int:room_id>/restrictions/<int:user_id>', views.RestrictionView.as_view()),
]
