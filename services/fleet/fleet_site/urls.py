from django.contrib.auth.views import LogoutView
from django.http import HttpResponse
from django.urls import include, path
from django.views.generic import RedirectView

from .login import ThrottledLogin

urlpatterns = [
    path('', RedirectView.as_view(pattern_name='fleet:page')),
    path('healthz', lambda request: HttpResponse('ok', content_type='text/plain')),
    path('login/', ThrottledLogin.as_view(), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),
    path('fleet/', include('deepgis_xr.apps.fleet.urls')),
    path('inventory/', include('deepgis_xr.apps.inventory.urls')),
]
