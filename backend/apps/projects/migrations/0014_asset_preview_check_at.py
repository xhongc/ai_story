from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('projects', '0013_asset_preview_context')]

    operations = [
        migrations.AddField(
            model_name='projectassetbindingchange',
            name='preview_check_at',
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
