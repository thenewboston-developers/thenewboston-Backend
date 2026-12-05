import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('tribes', '0009_accounting_transition')]
    operations = [
        migrations.CreateModel(
            name='PlotState',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('plot_id', models.PositiveIntegerField()),
                ('deposits', models.JSONField(default=dict)),
                ('buildings', models.JSONField(default=list)),
                ('updated_at', models.DateTimeField(null=True)),
                (
                    'tournament',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name='plot_states', to='tribes.tournament'
                    ),
                ),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('tournament', 'plot_id'), name='tribes_plot_once')]
            },
        ),
    ]
