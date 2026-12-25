from django.db import migrations, models


def add_budget_index(apps, schema_editor):
    table = schema_editor.quote_name(apps.get_model('agent', 'WorkspaceGeneration')._meta.db_table)
    expression = "JSON_EXTRACT(result, '$.budget.state')"
    if schema_editor.connection.vendor == 'mysql':
        expression = f'JSON_UNQUOTE({expression})'
    schema_editor.execute(
        f'ALTER TABLE {table} ADD COLUMN reconcile_budget_state VARCHAR(32) '
        f'GENERATED ALWAYS AS ({expression}) VIRTUAL'
    )
    schema_editor.execute(
        f'CREATE INDEX agent_gen_budget_state_idx ON {table} (reconcile_budget_state, id)'
    )


def remove_budget_index(apps, schema_editor):
    table = schema_editor.quote_name(apps.get_model('agent', 'WorkspaceGeneration')._meta.db_table)
    suffix = f' ON {table}' if schema_editor.connection.vendor == 'mysql' else ''
    schema_editor.execute(f'DROP INDEX agent_gen_budget_state_idx{suffix}')
    schema_editor.execute(f'ALTER TABLE {table} DROP COLUMN reconcile_budget_state')


class Migration(migrations.Migration):
    dependencies = [('agent', '0013_workspace_generation_run_index')]

    operations = [
        migrations.AddIndex(
            model_name='workspacegeneration',
            index=models.Index(fields=['status', 'updated_at', 'id'], name='agent_gen_status_time_idx'),
        ),
        migrations.RunPython(add_budget_index, remove_budget_index, atomic=False),
    ]
