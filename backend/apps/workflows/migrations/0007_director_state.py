import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('workflows', '0006_allow_legacy_run_columns_null'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(model_name='workflowcanvas', name='edit_revision', field=models.PositiveBigIntegerField(default=0)),
        migrations.AddField(model_name='workflowcanvas', name='state_revision_enforced', field=models.BooleanField(default=False)),
        migrations.AddField(model_name='workflowcanvas', name='director_state_agent_enabled', field=models.BooleanField(default=False)),
        migrations.CreateModel(
            name='WorkflowStateChange',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('source', models.CharField(default='ui', max_length=20)),
                ('request_id', models.CharField(max_length=100)),
                ('fingerprint', models.CharField(max_length=64)),
                ('base_revision', models.PositiveBigIntegerField()),
                ('revision', models.PositiveBigIntegerField()),
                ('kind', models.CharField(max_length=32)),
                ('target_id', models.CharField(blank=True, max_length=100)),
                ('before', models.JSONField(default=dict)),
                ('after', models.JSONField(default=dict)),
                ('result', models.JSONField(default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('actor', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ('canvas', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='state_changes', to='workflows.workflowcanvas')),
            ],
            options={'ordering': ['-revision']},
        ),
        migrations.AddConstraint(model_name='workflowstatechange', constraint=models.UniqueConstraint(
            fields=('canvas', 'actor', 'request_id'), name='unique_workflow_state_request')),
    ]
