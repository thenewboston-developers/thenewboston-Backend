from django.urls import path

from . import views

urlpatterns = [
    path('rooms', views.RoomsView.as_view()),
    path('rooms/channels', views.ChannelsView.as_view()),
    path('rooms/post-options', views.PostOptionsView.as_view()),
    path('rooms/<int:room_id>', views.RoomDetailView.as_view()),
    path('rooms/<int:room_id>/join', views.JoinChannelView.as_view()),
    path('rooms/<int:room_id>/leave', views.LeaveRoomView.as_view()),
    path('rooms/<int:room_id>/members', views.AddMembersView.as_view()),
    path('rooms/<int:room_id>/members/<int:user_id>', views.RemoveMemberView.as_view()),
    path('rooms/<int:room_id>/messages', views.RoomMessagesView.as_view()),
    path('rooms/<int:room_id>/messages/<int:message_id>', views.RoomMessageView.as_view()),
    path('rooms/<int:room_id>/read', views.ReadRoomView.as_view()),
]
