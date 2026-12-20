from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0048_nom_lmp'),
    ]

    operations = [
        migrations.AlterField(
            model_name='instance',
            name='copie_debug',
            field=models.EmailField(blank=True, help_text="Débogage : reçoit en copie cachée les e-mails d'orgue (jamais ceux de compte : codes, liens, mot de passe). Vide : aucune.", max_length=254, verbose_name="copie de débogage des e-mails d'orgue"),
        ),
        migrations.AlterField(
            model_name='instance',
            name='ecrire_copie',
            field=models.EmailField(blank=True, help_text='Adresse ajoutée en Cc à chaque message. Vide : aucune.', max_length=254, verbose_name='copie des messages « Écrire à »'),
        ),
    ]
