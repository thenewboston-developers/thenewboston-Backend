from django.db import migrations, models

import thenewboston.tribes.balance


class Migration(migrations.Migration):
    dependencies = [('tribes', '0004_retire_shared_projects')]

    operations = [
        migrations.AddField(
            model_name='tournament',
            name='balance_settings',
            field=models.JSONField(
                blank=True, default=dict, validators=[thenewboston.tribes.balance.validate_balance_settings]
            ),
        ),
    ]
