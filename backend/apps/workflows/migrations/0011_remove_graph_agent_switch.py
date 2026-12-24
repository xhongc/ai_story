from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('workflows', '0010_graph_storyboard_agent')]
    operations = [migrations.RemoveField(model_name='workflowcanvas', name='graph_agent_enabled')]
