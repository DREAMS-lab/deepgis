from django.urls import path

from . import views

app_name = 'fleet'
urlpatterns = [
    path('', views.page, name='page'),
    path('api/vehicles/live/', views.vehicles_live, name='live'),
    path('api/vehicles/<str:vid>/frame/<str:cam>.jpg', views.vehicle_frame, name='frame'),
    path('api/vehicles/<str:vid>/action/', views.vehicle_action, name='action'),
    path('api/debug/', views.debug_manifest, name='debug'),
    path('api/debug/<str:image_id>.jpg', views.debug_image, name='debug_image'),
]
