import orgues.models
from django.conf import settings
from django.db import migrations, models


def amorcer(apps, schema_editor):
    reservations = apps.get_model("orgues", "Reservation")
    reservations.objects.filter(acceptee=False).exclude(groupe="").update(publique=True)


class Migration(migrations.Migration):

    dependencies = [
        ('orgues', '0012_refusee'),
        ('socle', '0025_emails_contact_orgue'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='Usage',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('ordre', models.PositiveSmallIntegerField(editable=False, verbose_name="ordre d'affichage")),
                ('nom', models.CharField(max_length=100, unique=True, verbose_name='nom')),
            ],
            options={
                'verbose_name': 'utilisation',
                'ordering': ['ordre'],
                'default_permissions': (),
            },
        ),
        migrations.AddField(
            model_name='reservation',
            name='motif',
            field=models.CharField(blank=True, help_text='Pour « Autre ».', max_length=200, verbose_name='précision'),
        ),
        migrations.AddField(
            model_name='reservation',
            name='email',
            field=models.EmailField(blank=True, help_text='Visible par la gestion des orgues seulement.', max_length=254, verbose_name='e-mail'),
        ),
        migrations.AddField(
            model_name='reservation',
            name='publique',
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name='reservation',
            name='traitee_le',
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AlterField(
            model_name='reservation',
            name='personne',
            field=models.ForeignKey(blank=True, null=True, on_delete=orgues.models.proteger, to=settings.AUTH_USER_MODEL, verbose_name='utilisateur'),
        ),
        migrations.AlterField(
            model_name='orgue',
            name='consignes',
            field=models.TextField(blank=True, help_text="Clé, mise en route… Visibles par toute personne qui a un créneau, et jointes aux e-mails d'acceptation et de modification : elles partent donc à des personnes extérieures.", verbose_name='consignes'),
        ),
        migrations.RunPython(amorcer, migrations.RunPython.noop),
    ]
