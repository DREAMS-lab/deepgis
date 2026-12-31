"""Fleet control page: every vehicle's status, latest pictures and a few start/stop controls. Staff only."""
import json
import logging

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render, resolve_url
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from . import debug, live, registry
from .adapters import ADAPTERS, VehicleError

log = logging.getLogger(__name__)


def staff(user):
    return user.is_authenticated and user.is_active and user.is_staff


def denied(request):
    if staff(request.user):
        return None
    return JsonResponse({'error': 'Sign in with a staff account'}, status=403 if request.user.is_authenticated else 401)


@never_cache
@ensure_csrf_cookie
@require_GET
def page(request):
    if not request.user.is_authenticated:
        return redirect(settings.LOGIN_URL)
    if not staff(request.user):
        return HttpResponse('This page is for staff accounts.', status=403, content_type='text/plain')
    return render(request, 'fleet/index.html',
                  {'logout_url': resolve_url(getattr(settings, 'FLEET_LOGOUT_URL', 'logout'))})


@never_cache
@require_GET
def vehicles_live(request):
    return denied(request) or JsonResponse({'vehicles': live.snapshot()})


@never_cache
@require_GET
def vehicle_frame(request, vid, cam):
    error = denied(request)
    if error:
        return error
    v = registry.vehicles().get(vid)
    if v is None or cam not in [c['id'] for c in v.get('cameras', [])]:
        return JsonResponse({'error': 'No such camera'}, status=404)
    try:
        return HttpResponse(live.frame(vid, cam), content_type='image/jpeg')
    except VehicleError as e:
        return JsonResponse({'error': str(e)}, status=502)


@never_cache
@require_GET
def debug_manifest(request):
    return denied(request) or JsonResponse({'debug': debug.manifest()})


@never_cache
@require_GET
def debug_image(request, image_id):
    error = denied(request)
    if error:
        return error
    data = debug.image(image_id)
    if data is None:
        return JsonResponse({'error': 'No such image'}, status=404)
    return HttpResponse(data, content_type='image/jpeg')


@never_cache
@require_POST
def vehicle_action(request, vid):
    """POST {"action": "record", "value": "start"}: one of the adapter's ACTIONS, nothing else."""
    error = denied(request)
    if error:
        return error
    v = registry.vehicles().get(vid)
    if v is None:
        return JsonResponse({'error': 'No such vehicle'}, status=404)
    adapter = ADAPTERS[v['adapter']]
    try:
        body = json.loads(request.body)
        action, value = body['action'], body['value']
        allowed = value in adapter.ACTIONS[action]
    except (ValueError, KeyError, TypeError):
        allowed = False
    if not allowed:
        return JsonResponse({'error': 'Unknown action'}, status=400)
    try:
        message = adapter.act(v, action, value)
    except VehicleError as e:
        log.warning('action %s=%s on %s by %s failed: %s', action, value, vid, request.user.pk, e)
        return JsonResponse({'error': str(e)}, status=502)
    finally:
        live.expire(vid)
    log.warning('action %s=%s on %s by %s: %s', action, value, vid, request.user.pk, message)
    return JsonResponse({'ok': True, 'message': message})
