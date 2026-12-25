from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('projects', '0012_production_records')]

    operations = [
        migrations.AddField(
            model_name='projectassetbindingchange',
            name='preview_context',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
