import django.db.models.deletion
import repertoire.models
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('repertoire', '0016_lectures_aelf'),
    ]

    operations = [
        migrations.CreateModel(
            name='Import',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('nom', models.CharField(max_length=200)),
                ('fichier', models.FileField(blank=True, upload_to=repertoire.models.chemin_zip)),
                ('cree_le', models.DateTimeField(auto_now_add=True)),
                ('fait_le', models.DateTimeField(null=True)),
                ('contenu', models.JSONField(default=dict)),
                ('auteur', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'import',
                'ordering': ['-pk'],
                'default_permissions': (),
            },
        ),
    ]
