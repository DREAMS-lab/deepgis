"""Latest status and camera frame per vehicle, refreshed in the background only while somebody looks.

State is per process: run one worker (with threads), as services/fleet does.
"""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import registry
from .adapters import ADAPTERS, VehicleError

log = logging.getLogger(__name__)
STATUS_SEC = 3.0
FRAME_SEC = 2.0
OFFLINE_SEC = 15.0  # without an answer for this long the last status is no longer shown

_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='fleet')
_state = {}   # vehicle id -> {'data', 'ok_t', 'tried_t', 'error', 'busy'}
_frames = {}  # (vehicle id, camera id) -> (time, jpeg)
_frame_locks = {}


def _refresh(vid, vehicle):
    data = error = None
    try:
        data = ADAPTERS[vehicle['adapter']].status(vehicle)
    except VehicleError as e:
        error = str(e)
    except Exception:
        log.exception('status of %s failed', vid)
        error = 'status could not be read'
    with _lock:
        st = _state[vid]
        st.update(busy=False, tried_t=time.monotonic(), error=error)
        if data is not None:
            st.update(data=data, ok_t=time.monotonic())


def snapshot():
    """One row per vehicle, without waiting for any of them."""
    now, rows = time.monotonic(), []
    for vid, v in registry.vehicles().items():
        with _lock:
            st = _state.setdefault(vid, {'data': None, 'ok_t': None, 'tried_t': None, 'error': None, 'busy': False})
            due = not st['busy'] and (st['tried_t'] is None or now - st['tried_t'] >= STATUS_SEC)
            if due:
                st['busy'] = True
            age = None if st['ok_t'] is None else now - st['ok_t']
            online = age is not None and age < OFFLINE_SEC
            row = {'id': vid, 'name': v['name'], 'platform': v['platform'], 'kind': 'field',
                   'link': 'online' if online else 'checking' if st['tried_t'] is None else 'offline',
                   'age_s': None if age is None else round(age, 1), 'error': st['error'],
                   'console': v.get('console_url', ''), 'actions': ADAPTERS[v['adapter']].ACTIONS,
                   'status': st['data'] if online else None}
        if due:
            _pool.submit(_refresh, vid, v)
        rows.append(row)
    return rows


def expire(vid):
    """Ask the vehicle again at the next look, after an action."""
    with _lock:
        if vid in _state:
            _state[vid]['tried_t'] = None


def frame(vid, cam_id):
    """The latest JPEG, at most FRAME_SEC old; however many viewers there are the vehicle gets one request."""
    v = registry.vehicles()[vid]
    cam = next(c for c in v.get('cameras', []) if c['id'] == cam_id)
    key = (vid, cam_id)
    with _lock:
        lock = _frame_locks.setdefault(key, threading.Lock())
    with lock:
        t, jpeg = _frames.get(key, (None, None))
        if t is None or time.monotonic() - t >= FRAME_SEC:
            jpeg = ADAPTERS[v['adapter']].frame(v, cam)
            if not jpeg.startswith(b'\xff\xd8\xff'):
                raise VehicleError('the vehicle did not send a picture')
            _frames[key] = (time.monotonic(), jpeg)
        return jpeg
