from django.db import migrations, models


def reclasser(apps, schema_editor):
    """Une nature qui n'existe plus devient « Autre », son nom gardé dans la précision."""
    reservations = apps.get_model("orgues", "Reservation").objects.exclude(nature__in=["travail", "entretien", "autre"])
    for r in reservations:
        r.motif, r.nature = r.motif or r.nature.capitalize(), "autre"
        r.save(update_fields=["motif", "nature"])


class Migration(migrations.Migration):
    dependencies = [("orgues", "0016_accord_le")]

    operations = [
        migrations.RunPython(reclasser, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="reservation",
            name="nature",
            field=models.CharField(choices=[("travail", "Travail ou répétition"), ("entretien", "Entretien"), ("autre", "Autre")], default="travail", max_length=15, verbose_name="pour"),
        ),
    ]
