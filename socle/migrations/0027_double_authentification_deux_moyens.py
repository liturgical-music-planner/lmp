from django.db import migrations, models


def vers_deux_moyens(apps, schema_editor):
    """`moyen` = e-mail devient `email` ; `secret` non vide (application) ne change pas."""
    apps.get_model("socle", "SecondFacteur").objects.filter(moyen="email").update(email=True, secret="")


def vers_un_moyen(apps, schema_editor):
    """Retour arrière : l'application l'emporte quand les deux moyens étaient actifs."""
    SecondFacteur = apps.get_model("socle", "SecondFacteur")
    SecondFacteur.objects.exclude(secret="").update(moyen="application")
    SecondFacteur.objects.filter(secret="").update(moyen="email")


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0026_double_authentification'),
    ]

    operations = [
        migrations.AddField(
            model_name='secondfacteur',
            name='email',
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name='instance',
            name='double_auth',
            field=models.CharField(choices=[('personne', 'Personne'), ('administrateurs', 'Les administrateurs'), ('tous', 'Tous les comptes')], default='personne', help_text="Les personnes concernées ont 14 jours pour l'activer, puis elle devient exigée. Un administrateur doit avoir l'application (l'e-mail peut s'y ajouter) ; les autres, l'un ou l'autre moyen. Les extérieurs ne sont pas concernés.", max_length=15, verbose_name='double authentification obligatoire pour'),
        ),
        migrations.AddField(
            model_name='utilisateur',
            name='jeton_session',
            field=models.CharField(blank=True, editable=False, max_length=32),
        ),
        # Un défaut le temps de la migration : sans lui, le retour arrière ne pourrait pas recréer la colonne.
        migrations.AlterField(
            model_name='secondfacteur',
            name='moyen',
            field=models.CharField(default='application', max_length=12),
        ),
        migrations.RunPython(vers_deux_moyens, vers_un_moyen),
        migrations.RemoveField(
            model_name='secondfacteur',
            name='moyen',
        ),
    ]
