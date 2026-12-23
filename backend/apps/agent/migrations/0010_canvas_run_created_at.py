from django.db import migrations, models
from django.db.models import F
from django.utils import timezone


def backfill_created_at(apps, schema_editor):
    run = apps.get_model('agent', 'CanvasAgentRun')
    run.objects.using(schema_editor.connection.alias).filter(created_at__isnull=True).update(
        created_at=F('updated_at'),
    )


class Migration(migrations.Migration):
    dependencies = [('agent', '0009_canvas_run_dismissal')]

    operations = [
        migrations.AddField(
            model_name='canvasagentrun', name='created_at',
            field=models.DateTimeField(null=True, editable=False),
        ),
        migrations.RunPython(backfill_created_at, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='canvasagentrun', name='created_at',
            field=models.DateTimeField(default=timezone.now, editable=False),
        ),
        migrations.AddIndex(
            model_name='canvasagentrun',
            index=models.Index(fields=['user', 'scope_key', 'dismissed', '-created_at'],
                               name='canvas_agent_run_created'),
        ),
        migrations.RemoveIndex(model_name='canvasagentrun', name='canvas_agent_run_recovery'),
    ]
