"""Keep one amount of each resource for a plot, where an amount was kept for each of its sixteen patches.

A plot's ground is laid out in sixteen patches, and each patch used to be a deposit with an amount of its own: what was
left of a worked deposit was saved under the patch's place on the plot, and a gather named the one deposit it worked.
A plot now holds one amount of each resource, which everything that works the resource on the plot draws on. What
was saved for the patches of a resource is added up here, counting a patch nobody had worked as full. The small
amounts that buildings placed away from their resource fell back on are gone with the deposits.

This file is the only place that still reads the old shape.
"""

from django.db import migrations


def left_by_resource(saved, patches):
    """What is left of each resource that has been worked, from what was saved for each patch."""
    left, worked = {}, set()
    for column, row, resource, _, amount in patches:
        key = f'{column}:{row}'
        left[resource] = left.get(resource, 0) + max(0, saved.get(key, amount))
        if key in saved:
            worked.add(resource)
    return {resource: left[resource] for resource in sorted(worked)}


def convert(apps, schema_editor):
    database = schema_editor.connection.alias
    Tournament = apps.get_model('tribes', 'Tournament')
    PlotState = apps.get_model('tribes', 'PlotState')

    for tournament in Tournament.objects.using(database).iterator(chunk_size=50):
        state = tournament.state if isinstance(tournament.state, dict) else {}
        named = [job for job in state.get('jobs') or [] if 'vein_id' in job]
        for job in named:
            del job['vein_id']
        if named:
            tournament.save(update_fields=['state'])
        plots = {plot['id']: plot for plot in state.get('plots') or []}
        for row in PlotState.objects.using(database).filter(tournament=tournament).iterator(chunk_size=500):
            # A place on the plot is written "column:row", which no resource's name looks like
            if not any(':' in key for key in row.supplies):
                continue
            plot = plots.get(row.plot_id)
            if plot is None or 'world_seed' not in state:
                row.supplies = {}
            else:
                # Imported here, so that a database with nothing saved the old way never needs the game's own code
                from thenewboston.tribes import world

                row.supplies = left_by_resource(row.supplies, world.patches(tournament, plot))
            row.save(update_fields=['supplies'])


class Migration(migrations.Migration):
    dependencies = [('tribes', '0014_rename_silo_to_food_store')]
    operations = [
        migrations.RenameField(model_name='plotstate', old_name='deposits', new_name='supplies'),
        migrations.RunPython(convert, migrations.RunPython.noop),
    ]
