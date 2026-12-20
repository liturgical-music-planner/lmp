import django.core.validators
from django.db import migrations, models


def attribuer(apps, schema_editor):
    from socle.models import PALETTE

    Exterieur = apps.get_model("planning", "Exterieur")
    for n, pk in enumerate(Exterieur.objects.order_by("pk").values_list("pk", flat=True)):
        Exterieur.objects.filter(pk=pk).update(couleur=PALETTE[n % len(PALETTE)])


class Migration(migrations.Migration):

    dependencies = [
        ("planning", "0006_liens"),
        ("socle", "0006_couleur_des_personnes"),
    ]

    operations = [
        migrations.AddField(
            model_name="exterieur",
            name="couleur",
            field=models.CharField(default="", max_length=7, validators=[django.core.validators.RegexValidator("^#[0-9a-fA-F]{6}\\Z", "Couleur attendue sous la forme #rrvvbb.")], verbose_name="couleur dans le planning"),
            preserve_default=False,
        ),
        migrations.RunPython(attribuer, migrations.RunPython.noop),
    ]
