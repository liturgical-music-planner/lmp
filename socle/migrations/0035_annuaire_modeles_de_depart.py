from django.db import migrations

MODELES = ["Administrateur technique", "Maître de chapelle"]


def donner(apps, schema_editor):
    """Le droit « voir l'annuaire » va aux deux modèles de départ et aux comptes qui les ont ; personne ne perd rien."""
    Group, Permission, Type = apps.get_model("auth", "Group"), apps.get_model("auth", "Permission"), apps.get_model("contenttypes", "ContentType")
    groupes = Group.objects.filter(name__in=MODELES)
    if not groupes.exists():
        return
    type_, _ = Type.objects.get_or_create(app_label="socle", model="utilisateur")
    droit, _ = Permission.objects.get_or_create(content_type=type_, codename="voir_annuaire", defaults={"name": "Voir l'annuaire des contacts"})
    for groupe in groupes:
        groupe.permissions.add(droit)
        for compte in groupe.user_set.all():
            compte.user_permissions.add(droit)


class Migration(migrations.Migration):

    dependencies = [
        ("socle", "0034_annuaire"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [migrations.RunPython(donner, migrations.RunPython.noop)]
