from django.db import migrations, models
import django.db.models.deletion


def attach_projects(apps, schema_editor):
    Session = apps.get_model('agent', 'WorkspaceSession')
    Project = apps.get_model('projects', 'Project')
    alias = schema_editor.connection.alias
    for session in Session.objects.using(alias).filter(project__isnull=True).iterator():
        # Keep the existing directory and remote agent working directory unchanged.
        project = Project.objects.using(alias).create(
            id=session.id, user_id=session.user_id, name='未命名项目', original_topic='',
        )
        Session.objects.using(alias).filter(pk=session.pk).update(project_id=project.pk)


class Migration(migrations.Migration):
    dependencies = [
        ('agent', '0002_auto_20261219_1550'),
        ('projects', '0002_project_screenplay'),
    ]
    operations = [
        migrations.AddField(
            model_name='workspacesession', name='project',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='workspace_sessions', to='projects.project'),
        ),
        migrations.RunPython(attach_projects, migrations.RunPython.noop),
    ]
