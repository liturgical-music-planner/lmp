from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("socle", "0004_apparence"),
    ]

    operations = [
        migrations.AddField(
            model_name="instance",
            name="logo_fond",
            field=models.BooleanField(default=False, help_text="Pour un logo foncé à fond transparent, peu lisible en mode sombre ou sur un menu coloré.", verbose_name="fond blanc derrière le logo"),
        ),
        migrations.AddField(
            model_name="instance",
            name="entete",
            field=models.CharField(choices=[("deux", "Logo et nom"), ("logo", "Logo seul"), ("nom", "Nom seul")], default="deux", max_length=10, verbose_name="en haut du menu"),
        ),
        migrations.AddField(
            model_name="instance",
            name="entete_centre",
            field=models.BooleanField(default=False, verbose_name="centrer le logo et le nom"),
        ),
    ]
