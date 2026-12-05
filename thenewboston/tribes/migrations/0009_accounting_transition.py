"""Add financial receipts and a closed cutover gate; never change old gameplay here."""

import django.db.models.deletion
from django.db import migrations, models


def close_gate(apps, schema_editor):
    apps.get_model('tribes', 'TribesControl').objects.using(schema_editor.connection.alias).get_or_create(pk=1)


class Migration(migrations.Migration):
    dependencies = [
        ('tribes', '0008_diplomacyreadreceipt'),
        ('game_rewards', '0007_gamerewarddecision_game_rewards_paid_earners'),
    ]

    operations = [
        migrations.AddField(
            'tournament', 'gameplay_retired_at', models.DateTimeField(blank=True, editable=False, null=True)
        ),
        migrations.CreateModel(
            name='TribesControl',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ('writes_enabled', models.BooleanField(default=False)),
                ('processing_enabled', models.BooleanField(default=False)),
                ('transition_completed', models.BooleanField(default=False)),
                ('modified_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'constraints': [models.CheckConstraint(condition=models.Q(id=1), name='tribes_control_singleton')]
            },
        ),
        migrations.CreateModel(
            name='TournamentRevenueTransfer',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('amount', models.PositiveBigIntegerField()),
                ('source_total_deposited', models.PositiveBigIntegerField()),
                ('source_total_withdrawn', models.PositiveBigIntegerField()),
                ('source_system_revenue', models.PositiveBigIntegerField()),
                ('source_money_entries', models.JSONField()),
                ('source_sha256', models.CharField(max_length=64)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                (
                    'fund',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='tournament_transfers',
                        to='game_rewards.gamefund',
                    ),
                ),
                (
                    'tournament',
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='revenue_transfer',
                        to='tribes.tournament',
                    ),
                ),
            ],
            options={
                'constraints': [
                    models.CheckConstraint(
                        condition=models.Q(amount=models.F('source_system_revenue')), name='tribes_revenue_total'
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            source_total_deposited=models.F('source_total_withdrawn') + models.F('amount')
                        ),
                        name='tribes_revenue_settled',
                    ),
                ]
            },
        ),
        migrations.CreateModel(
            name='TribesTransition',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('operation_key', models.UUIDField(unique=True)),
                ('specification', models.JSONField()),
                ('snapshot', models.JSONField()),
                ('result', models.JSONField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.RunPython(close_gate, migrations.RunPython.noop),
    ]
