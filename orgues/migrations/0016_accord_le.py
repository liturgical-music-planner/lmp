from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("orgues", "0015_signalement_regle_le")]

    operations = [
        migrations.AddField(model_name=m, name="accord_le", field=models.DateTimeField(editable=False, null=True))
        for m in ("reservation", "signalement")
    ]
