"""Remove the two playtests' pre-restart activity without changing their chat or game state."""

from django.db import migrations, transaction

OPERATION_KEY = '2e68367d-95e0-40fa-b4fb-b8b20aa87458'
LEGACY_MARKER = 'The playtest was restarted. Your tribe and chat are unchanged.'
RESTART_MARKER = (
    'Restarted the tournament. Production, inventory, and territory were reset; your tribe and chat are unchanged.'
)


def clear_restarted_playtest_activity(apps, schema_editor):
    database = schema_editor.connection.alias
    Tournament = apps.get_model('tribes', 'Tournament')
    TournamentRestart = apps.get_model('tribes', 'TournamentRestart')
    Activity = apps.get_model('tribes', 'Activity')
    receipt = TournamentRestart.objects.using(database).filter(operation_key=OPERATION_KEY).first()
    if receipt is None:
        return  # Fresh installs and environments without the authorized playtest reset.
    if not receipt.result.get('applied') or set(receipt.snapshot) != {'1', '2'}:
        raise RuntimeError('The playtest restart receipt does not match the authorized activity cleanup.')
    with transaction.atomic(using=database):
        tournaments = list(Tournament.objects.using(database).select_for_update().filter(pk__in=[1, 2]).order_by('pk'))
        if len(tournaments) != 2:
            raise RuntimeError('Both restarted playtests must exist before cleaning their activity.')
        for tournament in tournaments:
            expected_tribes = {tribe['id'] for tribe in receipt.snapshot[str(tournament.pk)]['state']['tribes']}
            activity = Activity.objects.using(database).filter(tournament_id=tournament.pk)
            markers = list(
                activity.filter(
                    text__in=[LEGACY_MARKER, RESTART_MARKER],
                    user_id=receipt.actor_id,
                    created_at__lte=receipt.created_at,
                )
            )
            if (
                not expected_tribes
                or len(markers) != len(expected_tribes)
                or {marker.tribe_id for marker in markers} != expected_tribes
            ):
                raise RuntimeError(f'Tournament {tournament.pk}: cannot identify every restart activity marker.')
            cutoff = min(marker.pk for marker in markers)
            if tournament.state.get('activity_start_id', cutoff) != cutoff:
                raise RuntimeError(f'Tournament {tournament.pk}: a different activity reset is already recorded.')
            # Markers were inserted under the tournament lock. IDs identify the exact
            # boundary even if old/new events have identical timestamps. The receipt
            # itself was created later, so its timestamp is not a safe deletion cutoff.
            activity.filter(pk__lt=cutoff).delete()
            activity.filter(pk__in=[marker.pk for marker in markers]).update(text=RESTART_MARKER)
            tournament.state['activity_start_id'] = cutoff
            tournament.save(using=database, update_fields=['state'])


class Migration(migrations.Migration):
    dependencies = [('tribes', '0006_tournament_restart')]
    operations = [migrations.RunPython(clear_restarted_playtest_activity)]
