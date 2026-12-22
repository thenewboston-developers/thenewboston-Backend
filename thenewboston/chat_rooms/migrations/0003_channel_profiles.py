from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('chat_rooms', '0002_moderation_and_images'),
    ]

    operations = [
        migrations.AddField(
            model_name='room',
            name='avatar',
            field=models.ImageField(blank=True, db_default='', default='', upload_to='chat/avatars/'),
        ),
        migrations.AddField(
            model_name='room',
            name='description',
            field=models.CharField(blank=True, db_default='', default='', max_length=500),
        ),
    ]
