from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('workflows', '0008_workflow_composition')]
    operations = [migrations.AddField(
        model_name='workflowcanvas', name='composition_agent_enabled',
        field=models.BooleanField(default=False),
    )]
