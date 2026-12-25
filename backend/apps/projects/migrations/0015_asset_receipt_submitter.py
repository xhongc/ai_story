from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('projects', '0014_asset_preview_check_at')]

    operations = [
        migrations.AddField(
            model_name='projectassetbindingchange',
            name='submitter_id',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
