from django.db import migrations


def copier(apps, schema_editor):
    """Chaque compte reçoit en propre les droits de ses modèles, moins ceux qui lui étaient retirés : personne ne gagne ni ne perd rien."""
    for compte in apps.get_model("socle", "Utilisateur").objects.all():
        propres = set(compte.user_permissions.all())
        for modele in compte.groups.all():
            propres |= set(modele.permissions.all())
        compte.user_permissions.set(propres - set(compte.droits_retires.all()))


class Migration(migrations.Migration):

    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("socle", "0029_dates_et_nom_double_auth"),
    ]

    operations = [migrations.RunPython(copier, migrations.RunPython.noop)]
