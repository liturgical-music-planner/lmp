import django.core.validators
from django.db import migrations, models


def attribuer(apps, schema_editor):
    from socle.models import PALETTE

    Utilisateur = apps.get_model("socle", "Utilisateur")
    for n, pk in enumerate(Utilisateur.objects.order_by("pk").values_list("pk", flat=True)):
        Utilisateur.objects.filter(pk=pk).update(couleur=PALETTE[n % len(PALETTE)])


class Migration(migrations.Migration):

    dependencies = [
        ("socle", "0005_entete"),
    ]

    operations = [
        migrations.AddField(
            model_name="utilisateur",
            name="couleur",
            field=models.CharField(default="", max_length=7, validators=[django.core.validators.RegexValidator("^#[0-9a-fA-F]{6}\\Z", "Couleur attendue sous la forme #rrvvbb.")], verbose_name="couleur dans le planning"),
            preserve_default=False,
        ),
        migrations.RunPython(attribuer, migrations.RunPython.noop),
    ]
