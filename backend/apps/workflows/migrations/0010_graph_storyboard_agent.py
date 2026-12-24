from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('workflows', '0009_composition_agent_enabled')]
    operations = [migrations.AddField(model_name='workflowcanvas', name=name,
                                     field=models.BooleanField(default=False))
                  for name in ('graph_agent_enabled', 'storyboard_agent_enabled')]
