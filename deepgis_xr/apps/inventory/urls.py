from django.urls import path

from . import views

app_name = 'inventory'
urlpatterns = [
    path('', views.page, name='page'),
    path('api/', views.overview, name='overview'),
    path('api/items/', views.add_item, name='add_item'),
    path('api/scenes/', views.add_scene, name='add_scene'),
    path('api/events/', views.log_event, name='log_event'),
    path('api/runs/', views.add_run, name='add_run'),
    path('api/runs/<slug:slug>/findings/', views.record_findings, name='findings'),
    path('api/runs/<slug:slug>/open/', views.open_run, name='open_run'),
    path('api/scenes/<slug:slug>/state/', views.scene_state, name='state'),
    path('api/scenes/<slug:slug>/changes/', views.scene_changes, name='changes'),
    path('api/scenes/<slug:slug>/events/', views.scene_events, name='events'),
]
