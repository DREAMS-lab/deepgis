"""Scene inventory: JSON for people's phones, vehicles and analysis scripts, plus one page. Staff only."""
import json
import math
import uuid
from datetime import timedelta, timezone as tz

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_slug
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render, resolve_url
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from . import state
from .models import Event, Item, Run, Scene


class Bad(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def staff(user):
    return user.is_authenticated and user.is_active and user.is_staff


def api(view):
    @never_cache
    def wrapped(request, *args, **kwargs):
        if not staff(request.user):
            return JsonResponse({'error': 'Sign in with a staff account'}, status=403 if request.user.is_authenticated else 401)
        try:
            return JsonResponse(view(request, *args, **kwargs))
        except Bad as e:
            return JsonResponse({'error': str(e)}, status=e.status)
    return wrapped


def body(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        raise Bad('Not JSON') from None
    if not isinstance(data, dict):
        raise Bad('Expected an object')
    return data


def find(model, slug, what):
    row = model.objects.filter(slug=slug).first() if isinstance(slug, str) and slug else None
    if row is None:
        raise Bad(f'No such {what}', 404)
    return row


def when(text, default=None):
    if text in (None, ''):
        return default
    try:
        t = parse_datetime(text) if isinstance(text, str) else None
    except ValueError:
        t = None
    if t is None or t.tzinfo is None:
        raise Bad('Times need a date, a time and a zone, such as 2026-12-31T13:20:00-07:00')
    return t


def number(data, key, low=-1e6, high=1e6):
    v = data.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not low <= v <= high:
        raise Bad(f'{key} must be a number')
    return float(v)


def visible(user):
    """Events this person may see: not those of a sealed run, unless they keep its log."""
    return Event.objects.filter(Q(run=None) | Q(run__sealed=False) | Q(run__keeper=user)).select_related('item', 'scene', 'parent')


def hidden(user, scene):
    """Whether a sealed run exists here. Not how many events it holds: that alone would tell how much changed."""
    return Run.objects.filter(scene=scene, sealed=True).exclude(keeper=user).exists()


def state_at(user, scene, t):
    return state.in_scene(state.fold([e.as_dict() for e in visible(user)], t and t.timestamp()), scene.slug)


@never_cache
@ensure_csrf_cookie
@require_GET
def page(request):
    if not request.user.is_authenticated:
        return redirect(settings.LOGIN_URL)
    if not staff(request.user):
        return HttpResponse('This page is for staff accounts.', status=403, content_type='text/plain')
    return render(request, 'inventory/index.html', {'logout_url': resolve_url(getattr(settings, 'FLEET_LOGOUT_URL', 'logout'))})


@require_GET
@api
def overview(request):
    runs = [{'slug': r.slug, 'scene': r.scene.slug, 'sealed': r.sealed, 'mine': r.keeper_id == request.user.id,
             'findings': r.findings_at is not None} for r in Run.objects.select_related('scene')]
    items = [{'slug': i.slug, 'name': i.name, 'kind': i.kind, 'size_mm': i.size_mm, 'mass_g': i.mass_g, 'home': i.home,
              'model_url': i.model_url} for i in Item.objects.all()]
    now = state.fold([e.as_dict() for e in visible(request.user)])
    for i in items:
        i['scene'] = state.world(now, i['slug'])[0]
    return {'scenes': [{'slug': s.slug, 'name': s.name, 'purpose': s.purpose, 'frame': s.frame} for s in Scene.objects.all()],
            'items': items, 'runs': runs, 'actions': state.ACTIONS}


@require_GET
@api
def scene_state(request, slug):
    scene = find(Scene, slug, 'scene')
    t = when(request.GET.get('at'))
    return {'scene': slug, 'frame': scene.frame, 'at': (t or timezone.now()).isoformat(), 'items': state_at(request.user, scene, t),
            'sealed_run': hidden(request.user, scene)}


@require_GET
@api
def scene_changes(request, slug):
    scene = find(Scene, slug, 'scene')
    a, b = when(request.GET.get('from')), when(request.GET.get('to'))
    if a is None:
        raise Bad('from is needed')
    return {'scene': slug, 'changes': state.changes(state_at(request.user, scene, a), state_at(request.user, scene, b)),
            'sealed_run': hidden(request.user, scene)}


@require_GET
@api
def scene_events(request, slug):
    scene = find(Scene, slug, 'scene')
    rows = visible(request.user).filter(Q(scene=scene) | Q(run__scene=scene)).order_by('-at')[:200]
    return {'events': [{**e.as_dict(), 'at': e.at.isoformat(), 'by': e.actor.get_username(), 'note': e.note} for e in rows.select_related('actor')],
            'sealed_run': hidden(request.user, scene)}


@require_POST
@api
def add_item(request):
    d = body(request)
    slug, name = d.get('slug'), d.get('name')
    try:
        validate_slug(slug)
    except (ValidationError, TypeError):
        raise Bad('slug: letters, digits, - and _ only') from None
    if not isinstance(name, str) or not name.strip() or len(slug) > 60 or len(name) > 120:
        raise Bad('A name is needed (120 characters at most)')
    size = d.get('size_mm')
    if size is not None and (not isinstance(size, list) or len(size) != 3 or any(number({'size_mm': v}, 'size_mm', 0) is None for v in size)):
        raise Bad('size_mm must be [length, width, height]')
    try:
        with transaction.atomic():
            Item.objects.create(slug=slug, name=name.strip(), kind=str(d.get('kind') or '')[:60], size_mm=size, mass_g=number(d, 'mass_g', 0),
                                home=str(d.get('home') or '')[:120], notes=str(d.get('notes') or '')[:2000])
    except IntegrityError:
        raise Bad('That slug is taken', 409) from None
    return {'slug': slug}


@require_POST
@api
def add_scene(request):
    d = body(request)
    if d.get('purpose') not in dict(Scene.PURPOSES):
        raise Bad('purpose: experiment, sculpture or lab')
    try:
        validate_slug(d.get('slug'))
        if len(d['slug']) > 60:
            raise Bad('slug: 60 characters at most')
        with transaction.atomic():
            Scene.objects.create(slug=d['slug'], name=str(d.get('name') or d['slug'])[:120], purpose=d['purpose'], frame=str(d.get('frame') or '')[:120])
    except (ValidationError, TypeError):
        raise Bad('slug: letters, digits, - and _ only') from None
    except IntegrityError:
        raise Bad('That slug is taken', 409) from None
    return {'slug': d['slug']}


@require_POST
@api
def log_event(request):
    d, user = body(request), request.user
    try:
        eid = uuid.UUID(str(d['id'])) if d.get('id') else uuid.uuid4()
    except ValueError:
        raise Bad('id must be a UUID') from None
    old = Event.objects.filter(id=eid).first()
    if old:
        if old.actor_id != user.id:
            raise Bad('That id is taken', 409)
        return {'id': str(eid), 'repeat': True}
    action = d.get('action')
    if action not in state.ACTIONS:
        raise Bad('action: ' + ', '.join(state.ACTIONS))
    item = find(Item, d.get('item'), 'item')
    at = when(d.get('at'), timezone.now())
    if at > timezone.now() + timedelta(minutes=5):
        raise Bad('That time is in the future')
    now = state.fold([e.as_dict() for e in visible(user)], at.timestamp())
    run = find(Run, d['run'], 'run') if d.get('run') else None
    where = d.get('scene') if action == 'place' else state.world(now, d.get('parent') if action == 'join' else item.slug)[0]
    if run is None:     # forgetting to name a sealed run must not show the event to everyone
        places = {where, state.world(now, item.slug)[0]} - {None}
        run = Run.objects.filter(scene__slug__in=places, keeper=user, sealed=True, findings_at=None).first()
    if run and run.keeper_id != user.id:
        raise Bad("Only this run's keeper logs its events", 403)
    if run and run.findings_at:
        raise Bad('Findings are recorded: this run takes no more events', 409)
    scene = find(Scene, d.get('scene'), 'scene') if action == 'place' else Scene.objects.filter(slug=where).first()
    if run and scene and run.scene_id != scene.id:
        raise Bad('This run belongs to another scene')
    parent = None
    if action == 'join':
        parent = find(Item, d.get('parent'), 'parent')
        if item.slug in state._ancestors(now, parent.slug):
            raise Bad('A thing cannot be part of itself')
    if action in ('part', 'remove', 'alter', 'check') and item.slug not in now:
        raise Bad('This item has not been placed or joined at that time')
    if action == 'part' and now[item.slug]['parent'] is None:
        raise Bad('This item is not part of anything at that time')
    if action == 'place' and (number(d, 'x') is None or number(d, 'y') is None):
        raise Bad('place needs x and y')
    attrs = d.get('attrs') or {}
    if not isinstance(attrs, dict) or len(json.dumps(attrs)) > 4000 or (action == 'alter' and not attrs):
        raise Bad('attrs must be an object' + (' saying what changed' if action == 'alter' else ''))
    replaces = None
    if d.get('replaces'):
        try:
            target = visible(user).filter(id=uuid.UUID(str(d['replaces']))).first()
        except ValueError:
            target = None
        if target is None:
            raise Bad('No such event to replace', 404)
        if target.run_id and target.run_id != (run and run.id):
            raise Bad('A correction must be in the same run as the event it replaces')
        replaces = target.id
    Event.objects.create(id=eid, item=item, action=action, at=at, actor=user, scene=scene, parent=parent, run=run, attrs=attrs, replaces=replaces,
                         note=str(d.get('note') or '')[:300], sd_m=number(d, 'sd_m', 0), **{k: number(d, k) for k in ('x', 'y', 'z', 'yaw')})
    return {'id': str(eid), 'at': at.astimezone(tz.utc).isoformat()}


@require_POST
@api
def add_run(request):
    d = body(request)
    try:
        validate_slug(d.get('slug'))
        with transaction.atomic():
            Run.objects.create(slug=d['slug'][:60], scene=find(Scene, d.get('scene'), 'scene'), keeper=request.user, sealed=d.get('sealed') is True)
    except (ValidationError, TypeError):
        raise Bad('slug: letters, digits, - and _ only') from None
    except IntegrityError:
        raise Bad('That slug is taken', 409) from None
    return {'slug': d['slug']}


@require_POST
@api
def record_findings(request, slug):
    found = body(request).get('findings')
    if not isinstance(found, list):
        raise Bad('findings must be a list, empty if nothing was found')
    run = find(Run, slug, 'run')
    if run.sealed and run.keeper_id == request.user.id:
        raise Bad('The person who kept the sealed log cannot also give the findings', 403)
    n = Run.objects.filter(pk=run.pk, findings_at=None).update(findings=found, findings_by=request.user, findings_at=timezone.now())
    if not n:
        raise Bad('Findings are already recorded and cannot change', 409)
    return {'slug': slug, 'findings': len(found)}


@require_POST
@api
def open_run(request, slug):
    run = find(Run, slug, 'run')
    if run.keeper_id != request.user.id:
        raise Bad("Only this run's keeper opens it", 403)
    if not run.sealed:
        raise Bad('This run is already open', 409)
    if run.findings_at is None:
        raise Bad('Findings must be recorded before the log is opened', 409)
    Run.objects.filter(pk=run.pk).update(sealed=False, opened_at=timezone.now())
    return {'slug': slug, 'sealed': False}
