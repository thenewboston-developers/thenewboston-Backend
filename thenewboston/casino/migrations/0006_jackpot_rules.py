from django.db import migrations


def upgrade_jackpot_rules(apps, schema_editor):
    # Select new immutable rules for future wagers only. Never mint, transfer funds,
    # rewrite receipts, or change an administrator's enabled/minimum settings.
    config = apps.get_model('casino', 'CasinoGameConfig')
    config.objects.filter(game='slots', rules_version__in=(1, 2)).update(rules_version=3)
    for game in ('plinko', 'let_it_ride', 'video_poker'):
        config.objects.filter(game=game, rules_version=1).update(rules_version=2)


def restore_previous_rules(apps, schema_editor):
    config = apps.get_model('casino', 'CasinoGameConfig')
    config.objects.filter(game='slots', rules_version=3).update(rules_version=2)
    for game in ('plinko', 'let_it_ride', 'video_poker'):
        config.objects.filter(game=game, rules_version=2).update(rules_version=1)


class Migration(migrations.Migration):
    dependencies = [
        ('casino', '0005_roulette_rules_version_2'),
        ('let_it_ride', '0001_initial_configuration'),
        ('video_poker', '0002_initial_configuration'),
    ]
    operations = [migrations.RunPython(upgrade_jackpot_rules, restore_previous_rules)]
