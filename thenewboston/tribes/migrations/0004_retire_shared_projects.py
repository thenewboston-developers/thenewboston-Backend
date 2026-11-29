from typing import ClassVar

from django.db import migrations

# Projects for these were counted from what the tribe went on to make, so they never held any goods. A project for
# anything else held what members handed in until its goal was met. The names are written out here because the
# rules they came from can change after this migration has run.
COUNTED = frozenset(
    {
        'infantry',
        'catapult',
        'trebuchet',
        'barricade',
        'stone_wall',
        'lumber_camp',
        'mine',
        'farm',
        'quarry_building',
        'furnace',
        'workshop',
    }
)


def retire_shared_projects(apps, schema_editor):
    """Take shared projects out of every tournament, handing back whatever an open one was holding.

    Tribes no longer have shared projects. In a tournament that is still being played, each open project is closed
    with a line in its tribe's activity record, and the goods members had handed in go to the tribe's warehouse,
    which is where cancelling the project would have put them. A finished tournament only loses the list: its goods
    are history and nothing is added to its record.
    """
    database = schema_editor.connection.alias
    Tournament = apps.get_model('tribes', 'Tournament')
    Activity = apps.get_model('tribes', 'Activity')
    for tournament in Tournament.objects.using(database).select_for_update().order_by('pk'):
        state = tournament.state
        if 'work_orders' not in state:
            continue
        tribes = {tribe['id']: tribe for tribe in state.get('tribes', [])}
        for order in state.pop('work_orders'):
            tribe = tribes.get(order['tribe_id'])
            if tournament.status == 'finished' or order['status'] != 'open' or tribe is None:
                continue
            text = f'Shared projects were retired. “{order["title"]}” was closed'
            held = 0 if order['item'] in COUNTED else order['contributed']
            if held:
                inventory = tribe.setdefault('inventory', {})
                inventory[order['item']] = inventory.get(order['item'], 0) + held
                text += f' and its {held} {order["item"].replace("_", " ")} went back to the warehouse'
            Activity.objects.using(database).create(tournament=tournament, tribe_id=tribe['id'], text=f'{text}.')
        tournament.save(update_fields=['state'])


def restore_empty_project_lists(apps, schema_editor):
    """Give every tournament back an empty list, which is what the code before this migration expects to find."""
    database = schema_editor.connection.alias
    Tournament = apps.get_model('tribes', 'Tournament')
    for tournament in Tournament.objects.using(database).select_for_update().order_by('pk'):
        if tournament.state and 'work_orders' not in tournament.state:
            tournament.state['work_orders'] = []
            tournament.save(update_fields=['state'])


class Migration(migrations.Migration):
    dependencies: ClassVar[list] = [
        ('tribes', '0003_tournament_cover_image'),
    ]

    operations: ClassVar[list] = [
        migrations.RunPython(retire_shared_projects, restore_empty_project_lists),
    ]
