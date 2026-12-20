from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0024_orgue_public'),
    ]

    operations = [
        migrations.AddField(
            model_name='instance',
            name='orgue_contact',
            field=models.EmailField(blank=True, help_text="Il sert aussi d'adresse de réponse aux e-mails envoyés aux demandeurs.", max_length=254, verbose_name='e-mail de contact pour les orgues'),
        ),
        migrations.AddField(
            model_name='instance',
            name='orgue_contact_public',
            field=models.BooleanField(default=False, verbose_name="l'afficher sur le formulaire public de demande"),
        ),
        migrations.AddField(
            model_name='instance',
            name='orgue_contact_affiche',
            field=models.BooleanField(default=False, verbose_name="l'afficher sur les affiches de tribune"),
        ),
        migrations.AddField(
            model_name='instance',
            name='emails',
            field=models.JSONField(default=dict, editable=False),
        ),
    ]
