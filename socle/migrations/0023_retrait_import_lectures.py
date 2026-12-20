from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0022_aide_orgue_exterieurs'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='instance',
            name='lectures_zone',
        ),
    ]
