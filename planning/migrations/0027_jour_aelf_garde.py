from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('planning', '0026_calendrier_aelf'),
    ]

    operations = [
        migrations.AlterField(
            model_name='jouraelf',
            name='etat',
            field=models.CharField(choices=[('attente', 'à vérifier'), ('ecarte', 'ignoré'), ('applique', 'appliqué'), ('garde', 'gardé à la main')], max_length=10),
        ),
    ]
