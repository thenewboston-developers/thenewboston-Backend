import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ('general', '0002_guestgamesession'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='PokerTable',
            fields=[
                ('created_date', models.DateTimeField(auto_now_add=True)),
                ('modified_date', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('request_id', models.UUIDField()),
                (
                    'mode',
                    models.CharField(
                        choices=[('computer', 'Computer'), ('private', 'Private'), ('public', 'Public')], max_length=8
                    ),
                ),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('waiting', 'Waiting'),
                            ('playing', 'Playing'),
                            ('complete', 'Complete'),
                            ('closed', 'Closed'),
                        ],
                        default='waiting',
                        max_length=8,
                    ),
                ),
                ('version', models.PositiveIntegerField(default=1)),
                ('hand_number', models.PositiveIntegerField(default=0)),
                ('hand', models.JSONField(default=dict)),
                ('deadline', models.DateTimeField(db_index=True, null=True)),
                (
                    'creator',
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    'guest_session',
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.CASCADE, to='general.guestgamesession'
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name='PokerMember',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('position', models.PositiveSmallIntegerField(null=True)),
                ('left', models.BooleanField(default=False)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                (
                    'table',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='members',
                        to='texas_holdem.pokertable',
                    ),
                ),
            ],
            options={
                'ordering': ['position'],
            },
        ),
        migrations.AddIndex(
            model_name='pokertable',
            index=models.Index(fields=['mode', 'status', '-modified_date'], name='texas_holde_mode_4f1960_idx'),
        ),
        migrations.AddConstraint(
            model_name='pokertable',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(('creator__isnull', False), ('guest_session__isnull', True)),
                    models.Q(('creator__isnull', True), ('guest_session__isnull', False), ('mode', 'computer')),
                    _connector='OR',
                ),
                name='holdem_owner',
            ),
        ),
        migrations.AddConstraint(
            model_name='pokertable',
            constraint=models.UniqueConstraint(fields=('creator', 'request_id'), name='holdem_user_request'),
        ),
        migrations.AddConstraint(
            model_name='pokertable',
            constraint=models.UniqueConstraint(fields=('guest_session', 'request_id'), name='holdem_guest_request'),
        ),
        migrations.AddConstraint(
            model_name='pokermember',
            constraint=models.UniqueConstraint(fields=('table', 'user'), name='holdem_one_membership'),
        ),
        migrations.AddConstraint(
            model_name='pokermember',
            constraint=models.UniqueConstraint(fields=('table', 'position'), name='holdem_one_seat'),
        ),
    ]
