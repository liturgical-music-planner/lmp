from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orgues', '0008_creneau_passe'),
    ]

    operations = [
        migrations.RenameField(model_name='signalement', old_name='reponse', new_name='notes'),
        migrations.AlterField(
            model_name='signalement',
            name='notes',
            field=models.TextField(blank=True, help_text="Visibles par l'auteur du signalement.", max_length=2000, verbose_name='notes'),
        ),
    ]
