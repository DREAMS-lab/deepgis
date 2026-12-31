"""Login with a limit on wrong passwords. One process serves the page, so a plain deque is enough."""
import time
from collections import deque

from django.contrib.auth.views import LoginView
from django.http import HttpResponse

WINDOW_SEC, MAX_FAILURES = 60, 8
failures = deque(maxlen=MAX_FAILURES)


class ThrottledLogin(LoginView):
    template_name = 'login.html'
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        if len(failures) == MAX_FAILURES and time.monotonic() - failures[0] < WINDOW_SEC:
            return HttpResponse('Too many wrong passwords. Wait a minute.', status=429, content_type='text/plain')
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        failures.append(time.monotonic())
        return super().form_invalid(form)
