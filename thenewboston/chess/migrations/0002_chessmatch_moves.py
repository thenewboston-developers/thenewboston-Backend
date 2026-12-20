from django.db import migrations, models


def record_moves(apps, schema_editor):
    """Earlier matches only kept algebraic notation; their move events hold the coordinates."""
    ChessEvent = apps.get_model('chess', 'ChessEvent')
    ChessMatch = apps.get_model('chess', 'ChessMatch')
    moves = {}
    events = ChessEvent.objects.filter(event_type='move').order_by('match_id', 'version')
    for match_id, payload in events.values_list('match_id', 'payload').iterator():
        moves.setdefault(match_id, []).append(payload['move'])
    for match in ChessMatch.objects.filter(pk__in=moves).only('id', 'history').iterator():
        # A match is only replayable when every move on its score sheet has its coordinates.
        if len(moves[match.id]) == len(match.history):
            ChessMatch.objects.filter(pk=match.id).update(moves=moves[match.id])


class Migration(migrations.Migration):
    dependencies = [
        ('chess', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='chessmatch',
            name='moves',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.RunPython(record_moves, migrations.RunPython.noop),
    ]
