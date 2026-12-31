"""What is where, worked out from an append-only list of events. No Django here: vehicles can run the same code.

An event is a dict: id, item, action, at (seconds), and, depending on the action, scene, x, y, z (metres in the scene's
frame), yaw (degrees), parent, attrs, replaces. Actions:

  place   the item is now at this position in this scene (added, if it was not there; moved, if it was)
  join    the item is now a part of `parent`; its position is then relative to the parent
  part    the item is taken off its parent and stays where it was
  alter   attributes changed in place (a lid of another colour, a repaired weld)
  remove  the item left the scene (attrs may say where it went)
  check   someone looked and it was as recorded: changes nothing but the time it was last confirmed

The result depends only on which events are known, not on the order they arrive in or on repeats, so two vehicles or a
phone without signal can log separately and be merged later. A correction is a new event that `replaces` an old one.
"""
import math

ACTIONS = ('place', 'join', 'part', 'alter', 'remove', 'check')


def effective(events):
    """Events in world order, without repeats and without those a later event replaces."""
    unique = {e['id']: e for e in events}
    gone = {e['replaces'] for e in unique.values() if e.get('replaces')}
    return sorted((e for e in unique.values() if e['id'] not in gone), key=lambda e: (e['at'], e['id']))


def _pose(e):
    return {k: float(e.get(k) or 0.0) for k in ('x', 'y', 'z', 'yaw')}


def world(items, name):
    """(scene, pose) of an item, through the things it is part of; (None, None) when it is in no scene."""
    s = items.get(name)
    if s is None or (s['parent'] is None and s['scene'] is None):
        return None, None
    if s['parent'] is None:
        return s['scene'], dict(s['pose'])
    scene, p = world(items, s['parent'])
    if scene is None:
        return None, None
    c, n, q = math.cos(math.radians(p['yaw'])), math.sin(math.radians(p['yaw'])), s['pose']
    return scene, {'x': p['x'] + c * q['x'] - n * q['y'], 'y': p['y'] + n * q['x'] + c * q['y'], 'z': p['z'] + q['z'],
                   'yaw': (p['yaw'] + q['yaw']) % 360}


def _ancestors(items, name):
    while name is not None:
        yield name
        name = items[name]['parent'] if name in items else None


def fold(events, at=None):
    """Every item's state at time `at` (default: now, i.e. after all events)."""
    items = {}
    for e in effective(events):
        if at is not None and e['at'] > at:
            break
        s = items.setdefault(e['item'], {'scene': None, 'pose': None, 'parent': None, 'attrs': {}, 'since': None, 'confirmed': None})
        act = e['action']
        if act == 'place':
            s.update(scene=e.get('scene'), pose=_pose(e), parent=None, since=e['at'])
        elif act == 'join':
            if e['item'] in _ancestors(items, e['parent']):
                continue                        # would make a thing part of itself: two late events can disagree
            s.update(scene=None, pose=_pose(e), parent=e['parent'], since=e['at'])
        elif act == 'part':
            scene, pose = world(items, e['item'])
            s.update(scene=scene, pose=pose, parent=None, since=e['at'])
        elif act == 'remove':
            s.update(scene=None, pose=None, parent=None, since=e['at'])
        s['attrs'] = {**s['attrs'], **(e.get('attrs') or {})}
        s['confirmed'] = e['at']
    return items


def in_scene(items, scene):
    """{item: {pose, parent, attrs, since, confirmed}} for one scene, positions in the scene's frame."""
    out = {}
    for name, s in items.items():
        where, pose = world(items, name)
        if where == scene:
            out[name] = {'pose': pose, 'parent': s['parent'], 'attrs': s['attrs'], 'since': s['since'], 'confirmed': s['confirmed']}
    return out


def changes(before, after, moved_m=0.05, turned_deg=5.0):
    """What differs between two in_scene() results: added, removed, moved, altered."""
    out = []
    for name in sorted(set(before) | set(after)):
        a, b = before.get(name), after.get(name)
        if a is None or b is None:
            out.append({'item': name, 'kind': 'added' if a is None else 'removed', 'pose': (b or a)['pose']})
            continue
        d = math.dist(*[[s['pose'][k] for k in 'xyz'] for s in (a, b)])
        turn = abs((b['pose']['yaw'] - a['pose']['yaw'] + 180) % 360 - 180)
        if d > moved_m or turn > turned_deg:
            out.append({'item': name, 'kind': 'moved', 'pose': b['pose'], 'distance_m': round(d, 3), 'turned_deg': round(turn, 1)})
        diff = {k: [a['attrs'].get(k), b['attrs'].get(k)] for k in sorted({*a['attrs'], *b['attrs']}) if a['attrs'].get(k) != b['attrs'].get(k)}
        if diff:
            out.append({'item': name, 'kind': 'altered', 'pose': b['pose'], 'attrs': diff})
    return out
