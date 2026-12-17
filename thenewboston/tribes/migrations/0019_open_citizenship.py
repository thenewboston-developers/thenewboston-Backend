"""Keep finished and retired rosters intact. Capacity is no longer a game rule."""

from datetime import timedelta

from django.db import migrations, models
from django.utils import timezone


def open_tournaments(apps, schema_editor):
    Tournament = apps.get_model('tribes', 'Tournament')
    games = (
        Tournament.objects.using(schema_editor.connection.alias)
        .select_for_update()
        .filter(status__in=('upcoming', 'active'), gameplay_retired_at__isnull=True)
    )
    for tournament in games.order_by('pk').iterator():
        now = timezone.now()
        tournament.max_players = None
        changed = ['max_players']
        # Only running games that have exhausted their schedule need another election.
        # Use the ordinary ballot format so the next sweep sends reminders and closes it as usual.
        if tournament.status == 'active' and tournament.starts_at <= now < tournament.ends_at:
            seconds = tournament.balance_settings.get('election_seconds', 86400)
            deadline = min(now + timedelta(seconds=seconds), tournament.ends_at)
            for country in tournament.state.get('tribes', []):
                elections = country.setdefault('elections', [])
                if any(not row['closed'] or row.get('open_citizenship') for row in elections):
                    continue
                # An open leadership challenge must finish under its original rules.
                if any(row['status'] == 'open' for row in country.get('overthrows', [])):
                    continue
                elections.append(
                    {
                        'id': max((row['id'] for row in elections), default=0) + 1,
                        'opens_at': now.isoformat(),
                        'closes_at': deadline.isoformat(),
                        'closed': False,
                        'winner_id': None,
                        'votes': {},
                        'open_citizenship': True,
                    }
                )
                if 'state' not in changed:
                    changed.append('state')
        tournament.save(using=schema_editor.connection.alias, update_fields=changed)


def restore_required_field(apps, schema_editor):
    # Old code requires a positive capacity. Never drop a participant when rolling back the schema.
    Tournament = apps.get_model('tribes', 'Tournament')
    games = Tournament.objects.using(schema_editor.connection.alias).filter(max_players__isnull=True)
    for pk, count in games.annotate(size=models.Count('participants')).values_list('pk', 'size'):
        games.filter(pk=pk).update(max_players=max(10000, count))


class Migration(migrations.Migration):
    dependencies = [('tribes', '0018_merge_country_purchase_twins')]

    operations = [
        migrations.AlterField(
            model_name='tournament',
            name='max_players',
            field=models.PositiveIntegerField(null=True, blank=True, editable=False),
        ),
        migrations.RunPython(open_tournaments, restore_required_field),
    ]
