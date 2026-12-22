from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('workflows', '0011_remove_graph_agent_switch')]
    operations = [migrations.RemoveField(model_name='workflowcanvas', name=name)
                  for name in ('director_state_agent_enabled', 'composition_agent_enabled')]
