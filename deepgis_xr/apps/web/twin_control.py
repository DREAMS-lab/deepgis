"""Client for the twin-control service, which starts, stops and resets the lab twins' simulators.

The service runs on the host next to the twins, holds the list of twins it may touch and what
each allows, and runs one job per twin at a time. Its address and token live only in .env
(DEEPGIS_TWIN_CONTROL_URL, DEEPGIS_TWIN_CONTROL_TOKEN). Unset, nothing here calls out and the
Sims list shows no controls. Callers decide who may ask: staff in the Sims list, an
operator-scoped token on the MCP.
"""

import re

import requests
from django.conf import settings

ACTIONS = ("start", "stop", "reset", "recover")
SIM_STATES = ("running", "held", "frozen", "partial", "stopped", "container stopped", "unknown")
JOB_ID = re.compile(r"^[0-9a-f]{6,32}$")


class ControlError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def ready():
    return bool(getattr(settings, "DEEPGIS_TWIN_CONTROL_URL", "")
                and getattr(settings, "DEEPGIS_TWIN_CONTROL_TOKEN", ""))


def _url(path):
    return settings.DEEPGIS_TWIN_CONTROL_URL.rstrip("/") + path


def _headers():
    return {"Authorization": f"Bearer {settings.DEEPGIS_TWIN_CONTROL_TOKEN}"}


def _error(resp):
    try:
        err = resp.json().get("error")
    except ValueError:
        err = ""
    return err[:200] if isinstance(err, str) and err else "The twin control service refused that."


def _job(raw):
    if not isinstance(raw, dict) or not JOB_ID.match(str(raw.get("id", ""))):
        return None
    state = raw.get("state") if raw.get("state") in ("running", "done", "failed") else "failed"
    output = raw.get("output") if isinstance(raw.get("output"), str) else ""
    return {"id": raw["id"], "slug": str(raw.get("slug") or "")[:40],
            "action": raw.get("action") if raw.get("action") in ACTIONS else "",
            "state": state, "by": str(raw.get("by") or "")[:80], "output": output[-1500:]}


def _state(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("slug"), str):
        return None
    actions = raw.get("actions") if isinstance(raw.get("actions"), list) else []
    return {
        "sim": raw.get("sim") if raw.get("sim") in SIM_STATES else "unknown",
        "detail": str(raw.get("detail") or "")[:160],
        "actions": [a for a in actions if a in ACTIONS],
        "job": _job(raw.get("job")),
    }


def lab_states(timeout=3):
    """{slug: {sim, detail, actions, job}} from the service's cached status. {} if unreachable."""
    if not ready():
        return {}
    try:
        resp = requests.get(_url("/lab"), headers=_headers(), timeout=timeout)
        twins = resp.json().get("twins") if resp.ok else None
    except (requests.RequestException, ValueError, AttributeError):
        return {}
    out = {}
    for raw in twins if isinstance(twins, list) else []:
        state = _state(raw)
        if state:
            out[raw["slug"]] = state
    return out


def act(slug, action, *, by, reason=""):
    """Queue an action on a lab twin. Returns the job. Raises ControlError."""
    if action not in ACTIONS:
        raise ControlError("action must be start, stop, reset, or recover", 400)
    if not ready():
        raise ControlError("Twin control is not configured", 503)
    try:
        resp = requests.post(_url(f"/lab/{slug}/{action}"), headers=_headers(),
                             json={"by": by[:80], "reason": (reason or "")[:300]}, timeout=10)
    except requests.RequestException:
        raise ControlError("The twin control service did not answer")
    if resp.status_code == 409:
        raise ControlError(_error(resp), 409)
    if resp.status_code in (400, 404):
        raise ControlError(_error(resp), 400)
    if resp.status_code != 202:
        raise ControlError(_error(resp))
    try:
        job = _job(resp.json().get("job"))
    except (ValueError, AttributeError):
        job = None
    if job is None:
        raise ControlError("The twin control service gave no job")
    return job


def job(job_id):
    """One job, or None if the service does not know it. Raises ControlError when unreachable."""
    if not isinstance(job_id, str) or not JOB_ID.match(job_id):
        return None
    if not ready():
        raise ControlError("Twin control is not configured", 503)
    try:
        resp = requests.get(_url(f"/jobs/{job_id}"), headers=_headers(), timeout=5)
    except requests.RequestException:
        raise ControlError("The twin control service did not answer")
    if resp.status_code == 404:
        return None
    if not resp.ok:
        raise ControlError(_error(resp))
    try:
        return _job(resp.json())
    except ValueError:
        raise ControlError("The twin control service gave a bad reply")
