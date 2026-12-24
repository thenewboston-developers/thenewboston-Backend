from django.urls import path

from . import views

urlpatterns = [
    path('cometline/comets', views.CometsView.as_view(), name='cometline-comets'),
    path('cometline/flights', views.FlightsView.as_view(), name='cometline-flights'),
    path('cometline/records', views.RecordsView.as_view(), name='cometline-records'),
    path('cometline/today', views.TodayView.as_view(), name='cometline-today'),
]
