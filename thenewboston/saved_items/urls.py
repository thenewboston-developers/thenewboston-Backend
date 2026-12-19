from django.urls import path

from . import views

urlpatterns = [
    path('saved-items', views.SavedItemsView.as_view()),
    path('saved-items/keys', views.SavedItemKeysView.as_view()),
    path('saved-items/<str:kind>/<int:target_id>', views.SavedItemView.as_view()),
]
