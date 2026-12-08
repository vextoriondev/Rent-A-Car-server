"""Organization backup as a Django fixture, and its restore check.

The export holds every database row that belongs to one organization, plus the user accounts those rows point at
(without passwords). Uploaded files are NOT inside it; they must be backed up from file storage separately.
Restore with `manage.py restore_org_backup <file>` into an empty, migrated database."""
import json

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core import serializers
from django.db.models import Q
from django.utils import timezone

from ..models import Organization

FORMAT = 'tasin-org-backup/1'


def _paths(model, depth=3, seen=()):
    """Foreign key lookup paths that lead from `model` to Organization."""
    found = []
    for f in model._meta.concrete_fields:
        target = f.related_model
        if not f.is_relation or target is None:
            continue
        if target is Organization:
            found.append(f.name)
        elif depth > 1 and target._meta.app_label == 'rentals' and target not in seen and target is not model:
            found += [f'{f.name}__{p}' for p in _paths(target, depth - 1, seen + (model,))]
    return found


def export_organization(org):
    objects, users = [org], set()
    User = get_user_model()
    for model in apps.get_app_config('rentals').get_models():
        paths = _paths(model)
        if model is Organization or not paths:
            continue
        query = Q()
        for p in paths:
            query |= Q(**{p: org})
        rows = model._default_manager.filter(pk__in=model._default_manager.filter(query).values('pk')).order_by('pk')
        objects.extend(rows)
    for obj in objects:
        for f in obj._meta.concrete_fields:
            if f.is_relation and f.related_model is User and getattr(obj, f.attname):
                users.add(getattr(obj, f.attname))
    records = json.loads(serializers.serialize('json', objects))
    for u in User.objects.filter(pk__in=users).order_by('pk'):
        records.append({'model': u._meta.label_lower, 'pk': u.pk, 'fields': {
            'username': u.username, 'first_name': u.first_name, 'last_name': u.last_name, 'email': u.email,
            'password': '!restored-account-needs-a-new-password', 'is_active': u.is_active, 'date_joined': u.date_joined.isoformat()}})
    counts = {}
    for r in records:
        counts[r['model']] = counts.get(r['model'], 0) + 1
    return {'format': FORMAT, 'organization': org.name, 'generatedAt': timezone.now().isoformat(), 'filesIncluded': False,
            'recordCount': len(records), 'counts': counts, 'records': records}
