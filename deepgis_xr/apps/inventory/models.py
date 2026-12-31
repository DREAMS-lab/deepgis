"""Scene inventory: what people know is there. The scene store (sg_*) holds what sensors inferred; the two are compared,
never merged. State is not stored: see state.py."""
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from . import state


class Item(models.Model):
    """One physical thing with a permanent identity: a tote, a sculpture part, a camera, a sculpture as a whole."""
    slug = models.SlugField(max_length=60, unique=True)
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=60, blank=True, db_index=True)
    size_mm = models.JSONField(null=True, blank=True)      # [length, width, height]
    mass_g = models.FloatField(null=True, blank=True)
    home = models.CharField(max_length=120, blank=True)     # where it belongs when it is in no scene
    model_url = models.CharField(max_length=300, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['slug']

    def __str__(self):
        return self.slug


class Scene(models.Model):
    PURPOSES = [('experiment', 'Field experiment'), ('sculpture', 'Sculpture'), ('lab', 'Lab')]
    slug = models.SlugField(max_length=60, unique=True)
    name = models.CharField(max_length=120)
    purpose = models.CharField(max_length=20, choices=PURPOSES)
    frame = models.CharField(max_length=120, blank=True)    # which map the metres refer to, with its version
    entity_zone = models.CharField(max_length=80, blank=True)   # slug of the matching scene-store zone, if any

    class Meta:
        ordering = ['slug']

    def __str__(self):
        return self.slug


class Run(models.Model):
    """One experiment. While sealed, its events are hidden from everyone but the person who logs them, so results can be
    worked out blind. It opens only after findings are recorded, and findings cannot change afterwards."""
    scene = models.ForeignKey(Scene, on_delete=models.PROTECT, related_name='runs')
    slug = models.SlugField(max_length=60, unique=True)
    keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    sealed = models.BooleanField(default=False)
    findings = models.JSONField(null=True, blank=True)
    findings_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    findings_at = models.DateTimeField(null=True, blank=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Event(models.Model):
    """Append-only. `id` is made by whoever logs it, so sending the same event twice is harmless."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name='events')
    action = models.CharField(max_length=10, choices=[(a, a) for a in state.ACTIONS])
    at = models.DateTimeField(db_index=True)                # when it happened
    recorded_at = models.DateTimeField(auto_now_add=True)   # when we were told
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    scene = models.ForeignKey(Scene, null=True, blank=True, on_delete=models.PROTECT, related_name='events')
    parent = models.ForeignKey(Item, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    x = models.FloatField(null=True, blank=True)
    y = models.FloatField(null=True, blank=True)
    z = models.FloatField(null=True, blank=True)
    yaw = models.FloatField(null=True, blank=True)
    sd_m = models.FloatField(null=True, blank=True)         # how well the position is known
    attrs = models.JSONField(default=dict, blank=True)
    run = models.ForeignKey(Run, null=True, blank=True, on_delete=models.PROTECT, related_name='events')
    replaces = models.UUIDField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['at', 'id']

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Events are never edited: log a new one that replaces it')
        super().save(*args, **{**kwargs, 'force_insert': True})

    def delete(self, *args, **kwargs):
        raise ValidationError('Events are never deleted: log a new one that replaces it')

    def as_dict(self):
        return {'id': str(self.id), 'item': self.item.slug, 'action': self.action, 'at': self.at.timestamp(),
                'scene': self.scene and self.scene.slug, 'parent': self.parent and self.parent.slug, 'x': self.x, 'y': self.y,
                'z': self.z, 'yaw': self.yaw, 'attrs': self.attrs, 'replaces': str(self.replaces) if self.replaces else None}
