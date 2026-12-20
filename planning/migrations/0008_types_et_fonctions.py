import django.db.models.deletion
from django.db import migrations, models


def completer(apps, schema_editor):
    """Renseigne l'ordre et les pluriels des fonctions et des types livrés avec l'application."""
    from planning.apps import ORDRE, PLURIELS

    for nom, ordre in ORDRE.items():
        apps.get_model("planning", "Fonction").objects.filter(nom=nom).update(ordre=ordre)
    for nom, pluriel in PLURIELS.items():
        apps.get_model("planning", "TypeOffice").objects.filter(nom=nom).update(pluriel=pluriel)


class Migration(migrations.Migration):

    dependencies = [
        ("planning", "0007_couleur_des_exterieurs"),
    ]

    operations = [
        migrations.CreateModel(
            name="GroupeOffice",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("nom", models.CharField(help_text="Ex. : Office des heures, Processions.", max_length=100, unique=True, verbose_name="nom")),
            ],
            options={"ordering": ["nom"], "default_permissions": ()},
        ),
        migrations.AddField(
            model_name="fonction",
            name="ordre",
            field=models.PositiveSmallIntegerField(default=10, help_text="Les plus petits nombres d'abord. Les deux premières fonctions restent visibles si la place manque.", verbose_name="ordre d'affichage"),
        ),
        migrations.AddField(
            model_name="typeoffice",
            name="pluriel",
            field=models.CharField(blank=True, help_text="Titre de l'onglet. Vide : le nom tel quel.", max_length=100, verbose_name="nom au pluriel"),
        ),
        migrations.AddField(
            model_name="typeoffice",
            name="groupe",
            field=models.ForeignKey(blank=True, help_text="Les types d'un même groupe partagent un onglet du planning.", null=True, on_delete=django.db.models.deletion.SET_NULL, to="planning.groupeoffice", verbose_name="groupe"),
        ),
        migrations.AddField(
            model_name="typeoffice",
            name="affichage",
            field=models.CharField(choices=[("colonnes", "En colonnes"), ("ligne", "Sur sa propre ligne"), ("resume", "En résumé")], default="colonnes", max_length=10, verbose_name="dans le planning du mois"),
        ),
        migrations.AddField(
            model_name="office",
            name="motif_annulation",
            field=models.CharField(blank=True, max_length=200),
        ),
        migrations.AlterModelOptions(
            name="fonction",
            options={"default_permissions": (), "ordering": ["ordre", "nom"], "permissions": [("gerer_competences", "Indiquer les compétences de chacun")]},
        ),
        migrations.AlterModelOptions(
            name="besointype",
            options={"default_permissions": (), "ordering": ["fonction"]},
        ),
        migrations.AlterModelOptions(
            name="poste",
            options={"default_permissions": (), "ordering": ["fonction", "pk"], "permissions": [("affecter", "Affecter des personnes aux offices"), ("se_proposer", "Se proposer pour un office")]},
        ),
        migrations.RunPython(completer, migrations.RunPython.noop),
    ]
