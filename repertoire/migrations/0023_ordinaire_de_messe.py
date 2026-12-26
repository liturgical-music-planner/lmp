from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('repertoire', '0022_couverture_annexe'),
    ]

    operations = [
        migrations.AlterField(
            model_name='chant',
            name='messe',
            field=models.CharField(blank=True, help_text="Facultatif : pour un chant de l'ordinaire, le nom de son ordinaire de messe.", max_length=200, verbose_name='ordinaire de messe'),
        ),
    ]
