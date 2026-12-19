from copy import deepcopy

from django.db import migrations, models
from django.db.migrations.state import ProjectState


LEGACY_FIELDS = {
    'WorkflowRun': {
        'workflow_version': models.PositiveIntegerField,
        'canvas_revision': lambda: models.CharField(max_length=64),
        'priority': models.SmallIntegerField,
        'max_concurrency': models.PositiveIntegerField,
        'estimated_cost': lambda: models.DecimalField(max_digits=18, decimal_places=6),
        'actual_cost': lambda: models.DecimalField(max_digits=18, decimal_places=6),
    },
    'WorkflowNodeRun': {
        'input_fingerprint': lambda: models.CharField(max_length=128),
        'cache_hit': models.BooleanField,
        'timeout_seconds': models.PositiveIntegerField,
        'max_retries': models.PositiveIntegerField,
        'model_snapshot': models.JSONField,
        'cost_estimate': lambda: models.DecimalField(max_digits=18, decimal_places=6),
        'cost_actual': lambda: models.DecimalField(max_digits=18, decimal_places=6),
        'resolved_input_payload': models.JSONField,
    },
}


def allow_legacy_run_columns_null(apps, schema_editor):
    for model_name, fields in LEGACY_FIELDS.items():
        model = apps.get_model('workflows', model_name)
        with schema_editor.connection.cursor() as cursor:
            columns = {column.name: column for column in schema_editor.connection.introspection.get_table_description(cursor, model._meta.db_table)}
        current = {field.column for field in model._meta.local_fields}
        legacy = set(columns) - current
        required = [name for name in fields if name in legacy and not columns[name].null_ok]
        if not required:
            continue
        unknown = legacy - fields.keys()
        if unknown:
            raise RuntimeError(f'{model._meta.db_table} 存在未识别的历史字段，停止迁移以保护数据：{sorted(unknown)}')

        # Include every legacy column so SQLite's table rebuild preserves its values.
        state = ProjectState.from_apps(apps)
        for name, factory in fields.items():
            if name in legacy:
                field = factory()
                field.null = True
                migrations.AddField(model_name.lower(), name, field).state_forwards('workflows', state)
        compatible_model = state.apps.get_model('workflows', model_name)
        for name in required:
            new_field = compatible_model._meta.get_field(name)
            old_field = deepcopy(new_field)
            old_field.null = False
            schema_editor.alter_field(compatible_model, old_field, new_field)
            if schema_editor.connection.vendor == 'sqlite':
                # One rebuild applies the full nullable model, including the other legacy columns.
                break


class Migration(migrations.Migration):
    dependencies = [('workflows', '0005_refine_workflownodeschema_fields')]

    operations = [
        migrations.RunPython(allow_legacy_run_columns_null, migrations.RunPython.noop),
    ]
