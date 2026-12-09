"""Give every citizen a place in their country's chat, at its latest message.

Only letters between countries were counted as unread until now. From here on the country chat is too, and without
a place every citizen would find the whole history of their chat waiting for them. They have read it as far as the
game knew, so they start at its latest message. A citizen who joins later starts there as well (`unread.py`).
"""

from django.db import migrations
from django.db.models import F


def start_at_latest(apps, schema_editor):
    DiplomacyReadReceipt = apps.get_model('tribes', 'DiplomacyReadReceipt')
    Tournament = apps.get_model('tribes', 'Tournament')
    User = apps.get_model('users', 'User')
    places = []
    for tournament in Tournament.objects.only('pk', 'state').iterator():
        state = tournament.state or {}
        latest = {}
        for message in state.get('messages', []):
            tribe_id = message.get('from_tribe_id')
            if tribe_id is not None and tribe_id == message.get('to_tribe_id'):
                latest[tribe_id] = max(latest.get(tribe_id, 0), message['id'])
        for tribe in state.get('tribes', []):
            if tribe['id'] not in latest:
                continue
            for member in tribe.get('members', []):
                places.append((tournament.pk, member['id'], tribe['id'], latest[tribe['id']]))
    # A player whose account is gone has no place to keep
    users = set(User.objects.filter(pk__in={place[1] for place in places}).values_list('pk', flat=True))
    DiplomacyReadReceipt.objects.bulk_create(
        [
            DiplomacyReadReceipt(
                tournament_id=tournament_id,
                user_id=user_id,
                tribe_id=tribe_id,
                from_tribe_id=tribe_id,
                message_id=message_id,
            )
            for tournament_id, user_id, tribe_id, message_id in places
            if user_id in users
        ],
        batch_size=1000,
        ignore_conflicts=True,
    )


def forget(apps, schema_editor):
    DiplomacyReadReceipt = apps.get_model('tribes', 'DiplomacyReadReceipt')
    DiplomacyReadReceipt.objects.filter(tribe_id=F('from_tribe_id')).delete()


class Migration(migrations.Migration):
    dependencies = [('tribes', '0015_one_supply_per_resource'), ('users', '0005_useragreement')]
    operations = [migrations.RunPython(start_at_latest, forget)]
