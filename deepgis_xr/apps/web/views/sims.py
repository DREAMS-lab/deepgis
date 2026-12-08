"""Lab OpenUAV desktops for the search page.

GET /label/api/sims/?body=earth|moon lists that body's kind=lab rows for any signed-in
DeepGIS account, the account's own session rows, and for staff the kind=unlisted rows (a
desktop port found published with no registry row). Without body it is earth; session and
unlisted rows are earth's. Each url is a path on this site.
Signed-out requests get 401.

sync_registry() makes the lab rows match a declared list of lab desktops and the
ports the host reports as published (management command sims_sync).
"""

import json

import re

import requests
from django.conf import settings
from django.core.cache import caches
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from deepgis_xr.apps.core.models import Simulation

from .. import twin_control
from . import robots

PORT_MIN = 40000
PORT_MAX = 40999
SESSION_PORT_MIN = 40100
SESSION_PORT_MAX = 40199
LAB_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
BODIES = {key for key, _label in Simulation.BODIES}


def lab_ports():
    """Ports held by lab desktops, registered or found published without a row."""
    return set(Simulation.objects.filter(kind__in=("lab", "unlisted")).values_list("host_port", flat=True))


def lab_names():
    """Slugs, containers and callsigns of the lab desktops, for the twin builder to leave alone."""
    names = set()
    for slug, container, robots in Simulation.objects.filter(kind="lab").values_list("slug", "container", "robots"):
        names.update((slug, container))
        names.update(r for r in (robots or []) if isinstance(r, str))
    return names


def panel_path(port):
    """Path the hub already proxies. None when the port is outside that range."""
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    if not PORT_MIN <= port <= PORT_MAX:
        return None
    return f"/openuav/llm/{port}/"


def public_row(sim):
    url = panel_path(sim.host_port)
    if url is None:
        return None
    robots = sim.robots if isinstance(sim.robots, list) else []
    return {
        "slug": sim.slug,
        "name": sim.name,
        "world": sim.world,
        "robots": [r for r in robots if isinstance(r, str)],
        "commands": bool(sim.commands),
        "kind": sim.kind,
        "body": sim.body,
        "status": sim.status if sim.status in ("unknown", "up", "down") else "unknown",
        "url": url,
    }


@require_GET
def sims_list(request):
    if not request.user.is_authenticated:
        return JsonResponse(
            {"error": "login_required", "login_url": "/label/admin/login/?next=/label/3d/search/"},
            status=401,
        )
    body = request.GET.get("body") or "earth"
    if body not in BODIES:
        return JsonResponse({"error": "body must be one of: " + ", ".join(sorted(BODIES))}, status=400)
    rows = []
    shown = Q(kind="lab") | Q(kind="session", owner=request.user, status__in=("unknown", "up", "down"))
    if request.user.is_staff:
        shown |= Q(kind="unlisted")
    visible = Simulation.objects.filter(shown, body=body).order_by("position", "name")
    states = twin_control.lab_states() if request.user.is_staff else {}
    for sim in visible:
        row = public_row(sim)
        if row:
            if sim.kind == "lab" and sim.slug in states:
                row["control"] = states[sim.slug]
            rows.append(row)
    return JsonResponse({"sims": rows})


def allocate_session_port():
    used = set(Simulation.objects.values_list("host_port", flat=True))
    for port in range(SESSION_PORT_MIN, SESSION_PORT_MAX + 1):
        if port not in used:
            return port
    raise ValueError("No free session desktop port.")


def _check_session_port(port):
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError("Session desktop port must be an integer.")
    if port in lab_ports() or not SESSION_PORT_MIN <= port <= SESSION_PORT_MAX:
        raise ValueError("Session desktop port is outside the session band.")


def _declared_row(item):
    """One declared lab desktop, checked. Raises ValueError naming the bad field."""
    if not isinstance(item, dict):
        raise ValueError("Each declared desktop must be an object.")
    slug = item.get("slug")
    if not isinstance(slug, str) or not LAB_SLUG.match(slug) or slug.startswith("ktwin-"):
        raise ValueError(f"Bad lab slug: {slug!r}")
    port = item.get("host_port")
    if isinstance(port, bool) or not isinstance(port, int) or not PORT_MIN <= port <= PORT_MAX:
        raise ValueError(f"{slug}: host_port must be an integer in {PORT_MIN}-{PORT_MAX}.")
    if SESSION_PORT_MIN <= port <= SESSION_PORT_MAX:
        raise ValueError(f"{slug}: host_port {port} is in the session band.")
    row = {"host_port": port}
    for key, limit in (("name", 80), ("world", 120), ("container", 80)):
        value = item.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{slug}: {key} is required.")
        row[key] = value.strip()[:limit]
    robots = item.get("robots", [])
    if not isinstance(robots, list) or not all(isinstance(r, str) for r in robots):
        raise ValueError(f"{slug}: robots must be a list of callsigns.")
    row["robots"] = robots
    row["commands"] = bool(item.get("commands", False))
    body = item.get("body", "earth")
    if body not in BODIES:
        raise ValueError(f"{slug}: body must be one of {sorted(BODIES)}.")
    row["body"] = body
    return slug, row


def sync_registry(declared, observed, *, apply=True, now=None):
    """Make the Sims rows account for every lab desktop and every published desktop port.

    declared: lab desktops in display order, each {slug, name, world, container, host_port,
    robots, commands, body (default earth)}. observed: [{container, host_port}] for the running containers that
    publish a port in PORT_MIN-PORT_MAX. A declared desktop is up when its container
    publishes its port. A published port with no row of any kind gets a kind=unlisted row,
    shown to staff, until it is declared or stops. Session rows are the builder's; they
    only get last_seen. Writes nothing unless apply is true.

    Returns {"changes": [...], "problems": [...]}.
    """
    now = now or timezone.now()
    if not isinstance(declared, list) or not isinstance(observed, list):
        raise ValueError("declared and observed must be lists.")
    rows = [_declared_row(item) for item in declared]
    slugs = [slug for slug, _row in rows]
    ports = [row["host_port"] for _slug, row in rows]
    if len(set(slugs)) != len(slugs) or len(set(ports)) != len(ports):
        raise ValueError("Declared slugs and ports must be unique.")
    seen = {}
    for item in observed:
        port = item.get("host_port") if isinstance(item, dict) else None
        name = item.get("container") if isinstance(item, dict) else None
        if isinstance(port, int) and not isinstance(port, bool) and PORT_MIN <= port <= PORT_MAX and isinstance(name, str):
            seen[port] = name[:80]
    changes, problems = [], []

    stale = Simulation.objects.filter(kind="unlisted").exclude(host_port__in=[p for p in seen if p not in ports])
    for sim in stale:
        changes.append(f"port {sim.host_port}: unlisted row removed")
    if apply:
        stale.delete()

    for position, (slug, row) in enumerate(rows, start=1):
        port = row["host_port"]
        up = seen.get(port) == row["container"]
        if port in seen and not up:
            problems.append(f"{slug}: port {port} is published by {seen[port]}, not {row['container']}")
        moved = sorted(p for p, c in seen.items() if c == row["container"] and p != port)
        if moved:
            problems.append(f"{slug}: declared on {port} but {row['container']} publishes {moved[0]}")
        current = Simulation.objects.filter(slug=slug).first()
        if current is not None and current.kind != "lab":
            problems.append(f"{slug}: a {current.kind} row already uses this slug")
            continue
        clash = Simulation.objects.filter(host_port=port).exclude(slug=slug).exclude(kind="unlisted").first()
        if clash is not None:
            problems.append(f"{slug}: port {port} is already registered to {clash.slug}")
            continue
        fields = dict(row, kind="lab", status="up" if up else "down", position=position)
        if current is None:
            changes.append(f"{slug}: added on {port}, {fields['status']}")
        else:
            diff = sorted(k for k, v in fields.items() if getattr(current, k) != v)
            if diff:
                detail = fields["status"] if diff == ["status"] else ", ".join(diff) + " updated"
                changes.append(f"{slug}: {detail}")
        if up:
            fields["last_seen"] = now
        if apply:
            Simulation.objects.update_or_create(slug=slug, defaults=fields)

    for sim in Simulation.objects.filter(kind="lab").exclude(slug__in=slugs):
        problems.append(f"{sim.slug}: lab row is not in the declared list")
        up = seen.get(sim.host_port) == sim.container
        if apply:
            Simulation.objects.filter(pk=sim.pk).update(
                status="up" if up else "down", **({"last_seen": now} if up else {}))

    registered = set(Simulation.objects.exclude(kind="unlisted").values_list("host_port", flat=True)) | set(ports)
    for port, container in sorted(seen.items()):
        if port in registered:
            continue
        problems.append(f"port {port} ({container}) is published but not in the registry")
        slug = f"port-{port}"
        if not Simulation.objects.filter(slug=slug, kind="unlisted").exists():
            changes.append(f"port {port}: unlisted row added")
        if apply:
            Simulation.objects.update_or_create(slug=slug, defaults={
                "name": f"Port {port}", "world": f"Unregistered desktop :{port}", "container": container,
                "host_port": port, "robots": [], "commands": False, "kind": "unlisted",
                "status": "up", "last_seen": now, "position": 90,
            })

    if apply:
        Simulation.objects.filter(kind="session", host_port__in=list(seen)).update(last_seen=now)
    return {"changes": changes, "problems": problems}


def _place_label(look_at):
    look = look_at if isinstance(look_at, dict) else {}
    lat, lon = look.get("lat"), look.get("lon")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        return f"{float(lat):.3f}, {float(lon):.3f}"
    return "Session twin"


def register_session(*, callsign, owner, look_at, host_port=None):
    if not isinstance(callsign, str) or not callsign.startswith("ktwin-"):
        raise ValueError("Refusing a session name that is not a ktwin callsign.")
    label = _place_label(look_at)
    slug = callsign[:40]
    last_error = None
    for _attempt in range(8):
        port = host_port if host_port is not None else allocate_session_port()
        _check_session_port(port)
        try:
            with transaction.atomic():
                sim, _created = Simulation.objects.update_or_create(
                    slug=slug,
                    defaults={
                        "name": label[:80],
                        "container": f"digital-twin-session-{callsign}"[:80],
                        "host_port": port,
                        "world": label[:120],
                        "robots": [callsign],
                        "commands": False,
                        "kind": "session",
                        "status": "unknown",
                        "owner": owner,
                        "position": 50,
                    },
                )
            return sim
        except IntegrityError as exc:
            last_error = exc
            if host_port is not None:
                break
    raise ValueError("No free session desktop port.") from last_error


def set_session_status(callsign, status):
    if not callsign:
        return
    Simulation.objects.filter(slug=str(callsign)[:40], kind="session").update(status=status)


def drop_session(callsign):
    if not callsign:
        return
    Simulation.objects.filter(slug=str(callsign)[:40], kind="session").delete()

def _own_session(user, slug):
    if not isinstance(slug, str) or not slug.startswith("ktwin-") or len(slug) > 40:
        return None
    if not all(c.isalnum() or c in "-_" for c in slug):
        return None
    return Simulation.objects.filter(slug=slug, kind="session", owner=user).first()


def _forget_live(slug):
    """Drop the chase pose and camera frame for a purged twin."""
    live = caches["live"]
    live.delete(f"vehicle:{slug}")
    live.delete(f"frame:{slug}")
    live.delete(f"frame_info:{slug}")
    ids = live.get(robots.IDS_KEY) or []
    if slug in ids:
        live.set(robots.IDS_KEY, [item for item in ids if item != slug], None)


def _builder_ready():
    return bool(getattr(settings, "DEEPGIS_TWIN_BUILDER_URL", "")
                and getattr(settings, "DEEPGIS_TWIN_BUILDER_TOKEN", ""))


def _staff_lab(request, slug):
    if not request.user.is_staff:
        return None
    return Simulation.objects.filter(slug=slug, kind="lab").first()


def _lab_control(request, sim):
    """Queue start, stop, reset or recover on a lab twin's simulator (staff). Stop holds it down."""
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    data = data if isinstance(data, dict) else {}
    action = data.get("action")
    if action not in twin_control.ACTIONS:
        return JsonResponse({"error": "action must be start, stop, reset, or recover"}, status=400)
    reason = data.get("reason") if isinstance(data.get("reason"), str) else ""
    try:
        job = twin_control.act(sim.slug, action, by=f"deepgis:{request.user.get_username()}", reason=reason)
    except twin_control.ControlError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse({"ok": True, "job": job}, status=202)


@require_GET
def sims_job(request, slug, job_id):
    """A lab twin's control job and the twin's state now (staff)."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login_required"}, status=401)
    sim = _staff_lab(request, slug)
    if sim is None:
        return JsonResponse({"error": "No such twin."}, status=404)
    try:
        job = twin_control.job(job_id)
    except twin_control.ControlError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    if job is None or job["slug"] != sim.slug:
        return JsonResponse({"error": "No such job."}, status=404)
    return JsonResponse({"job": job, "control": twin_control.lab_states().get(sim.slug)})


@require_POST
def sims_control(request, slug):
    """Stop, start, or purge the signed-in owner's session twin; staff also run a lab twin's simulator."""
    if not request.user.is_authenticated:
        return JsonResponse(
            {"error": "login_required", "login_url": "/label/admin/login/?next=/label/3d/search/"},
            status=401,
        )
    lab = _staff_lab(request, slug)
    if lab is not None:
        return _lab_control(request, lab)
    sim = _own_session(request.user, slug)
    if sim is None:
        return JsonResponse({"error": "No such twin."}, status=404)
    expected = f"digital-twin-session-{slug}"[:80]
    if sim.container != expected:
        return JsonResponse({"error": "This desktop is not a session twin."}, status=400)
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    action = data.get("action") if isinstance(data, dict) else None
    if action not in ("stop", "start", "purge"):
        return JsonResponse({"error": "action must be stop, start, or purge"}, status=400)
    if not _builder_ready():
        return JsonResponse({"error": "Twin builder is not configured"}, status=503)
    url = settings.DEEPGIS_TWIN_BUILDER_URL.rstrip("/") + f"/sessions/{slug}/{action}"
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {settings.DEEPGIS_TWIN_BUILDER_TOKEN}"},
            timeout=45,
        )
    except requests.RequestException:
        return JsonResponse({"error": "Twin builder did not answer"}, status=502)
    if resp.status_code >= 400:
        message = "The twin builder refused that."
        try:
            err = resp.json().get("error")
        except ValueError:
            err = ""
        if isinstance(err, str) and err:
            message = err[:200]
        return JsonResponse({"error": message}, status=502)
    if action == "purge":
        drop_session(slug)
        try:
            _forget_live(slug)
        except Exception:
            pass
        return JsonResponse({"ok": True, "status": "purged"})
    status = "down" if action == "stop" else "up"
    set_session_status(slug, status)
    return JsonResponse({"ok": True, "status": status})
