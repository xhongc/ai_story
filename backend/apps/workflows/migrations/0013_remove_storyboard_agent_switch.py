from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('workflows', '0012_remove_editor_agent_switches')]
    operations = [migrations.RemoveField(model_name='workflowcanvas', name='storyboard_agent_enabled')]
