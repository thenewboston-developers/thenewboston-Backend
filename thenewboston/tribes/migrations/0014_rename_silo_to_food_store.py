"""Call the silo the food store in everything saved before the building was renamed.

The building keeps meals as well as grain and fish, so the game and its code both call it the food store. What was
saved under the old name is renamed here: the buildings standing on the map, queued and finished work, each player's
count of what they have built, the country record, and the notifications that name a player's last work.

This file is the only place that still says the old name, because it has to read it.
"""

import re

from django.db import migrations

OLD, NEW = 'silo', 'food_store'
WORDS = [
    (re.compile(r'\bsilos\b'), 'food stores'),
    (re.compile(r'\bSilos\b'), 'Food stores'),
    (re.compile(r'\bsilo\b'), 'food store'),
    (re.compile(r'\bSilo\b'), 'Food store'),
]


def reword(text):
    for old, new in WORDS:
        text = old.sub(new, text)
    return text


def rename_state(state):
    """Rename the building in a tournament's work and production counts. Answers whether anything changed."""
    if not isinstance(state, dict):
        return False
    changed = False
    for job in state.get('jobs') or []:
        if job.get('item') == OLD:
            job['item'] = NEW
            changed = True
    for player in (state.get('players') or {}).values():
        production = player.get('production') or {}
        if OLD in production:
            production[NEW] = production.get(NEW, 0) + production.pop(OLD)
            changed = True
    return changed


def rename(apps, schema_editor):
    database = schema_editor.connection.alias
    Tournament = apps.get_model('tribes', 'Tournament')
    PlotState = apps.get_model('tribes', 'PlotState')
    Activity = apps.get_model('tribes', 'Activity')
    Notification = apps.get_model('notifications', 'Notification')

    for tournament in Tournament.objects.using(database).iterator(chunk_size=50):
        if rename_state(tournament.state):
            tournament.save(update_fields=['state'])

    for row in PlotState.objects.using(database).iterator(chunk_size=500):
        standing = [entity for entity in row.buildings if entity.get('item') == OLD]
        for entity in standing:
            entity['item'] = NEW
        if standing:
            row.save(update_fields=['buildings'])

    changed = []
    for entry in Activity.objects.using(database).filter(text__icontains=OLD).iterator(chunk_size=2000):
        text = reword(entry.text)
        if text != entry.text:
            entry.text = text
            changed.append(entry)
    Activity.objects.using(database).bulk_update(changed, ['text'], batch_size=500)

    for notification in Notification.objects.using(database).filter(payload__last_job__item=OLD).iterator():
        notification.payload['last_job']['item'] = NEW
        notification.save(update_fields=['payload'])


class Migration(migrations.Migration):
    dependencies = [
        ('tribes', '0013_reword_activity'),
        ('notifications', '0004_delete_notifications_of_deleted_posts_and_comments'),
    ]

    operations = [migrations.RunPython(rename, migrations.RunPython.noop)]
