from importlib import import_module

from django.apps import apps
from django.db import IntegrityError, connection, migrations
from django.db.migrations.state import ProjectState
from django.test import TransactionTestCase, skipUnlessDBFeature

from apps.workflows.models import WorkflowNodeRun, WorkflowNodeRunEvent, WorkflowRun


migration = import_module('apps.workflows.migrations.0006_allow_legacy_run_columns_null')


class LegacyRunColumnsMigrationTests(TransactionTestCase):
    def test_current_schema_is_unchanged(self):
        with connection.schema_editor() as editor:
            migration.allow_legacy_run_columns_null(apps, editor)
        WorkflowNodeRun.objects.create(node_key='fresh', node_type='rewrite')
        WorkflowRun.objects.create()
        with connection.cursor() as cursor:
            for model, fields in migration.LEGACY_FIELDS.items():
                table = apps.get_model('workflows', model)._meta.db_table
                columns = connection.introspection.get_table_description(cursor, table)
                self.assertFalse(set(fields) & {column.name for column in columns})

    @skipUnlessDBFeature('can_rollback_ddl')
    def test_preserves_all_legacy_values_and_restores_run_creation(self):
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite legacy schema fixture')
        old_run = WorkflowRun.objects.create()
        old_node_run = WorkflowNodeRun.objects.create(workflow_run=old_run, node_key='old', node_type='rewrite')
        event = WorkflowNodeRunEvent.objects.create(node_run=old_node_run, event_type='run_created')
        state = ProjectState.from_apps(apps)
        snapshots = {}
        try:
            for model_name, fields in migration.LEGACY_FIELDS.items():
                model = apps.get_model('workflows', model_name)
                table = model._meta.db_table
                for name, factory in fields.items():
                    field = factory()
                    value = "'legacy-value'" if name in {'input_fingerprint', 'canvas_revision'} else "'{}'" if field.get_internal_type() == 'JSONField' else '7'
                    with connection.cursor() as cursor:
                        cursor.execute(f'ALTER TABLE {table} ADD COLUMN {name} {field.db_type(connection)} NOT NULL DEFAULT {value}')
                    migrations.AddField(model_name.lower(), name, field).state_forwards('workflows', state)
                # Match the reported schema: NOT NULL columns with no database defaults.
                with connection.schema_editor() as editor:
                    editor._remake_table(state.apps.get_model('workflows', model_name))
                with connection.cursor() as cursor:
                    cursor.execute(f'SELECT {", ".join(fields)} FROM {table}')
                    snapshots[table] = cursor.fetchall()

            with self.assertRaises(IntegrityError):
                WorkflowNodeRun.objects.create(node_key='broken', node_type='rewrite')
            with self.assertRaises(IntegrityError):
                WorkflowRun.objects.create()

            with connection.schema_editor() as editor:
                migration.allow_legacy_run_columns_null(apps, editor)
            for model_name, fields in migration.LEGACY_FIELDS.items():
                table = apps.get_model('workflows', model_name)._meta.db_table
                with connection.cursor() as cursor:
                    cursor.execute(f'SELECT {", ".join(fields)} FROM {table}')
                    self.assertEqual(cursor.fetchall(), snapshots[table])
                    columns = connection.introspection.get_table_description(cursor, table)
                    self.assertTrue(all(column.null_ok for column in columns if column.name in fields))
            self.assertEqual(WorkflowNodeRunEvent.objects.get(pk=event.pk).node_run_id, old_node_run.pk)
            new_run = WorkflowRun.objects.create()
            WorkflowNodeRun.objects.create(workflow_run=new_run, node_key='fixed', node_type='rewrite')
            connection.check_constraints()
            with connection.schema_editor() as editor:
                migration.allow_legacy_run_columns_null(apps, editor)
        finally:
            with connection.schema_editor() as editor:
                editor._remake_table(WorkflowNodeRun)
                editor._remake_table(WorkflowRun)

    def test_unknown_legacy_columns_abort_before_rebuilding(self):
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite legacy schema fixture')
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE workflow_node_runs ADD COLUMN input_fingerprint varchar(128) NOT NULL DEFAULT ''")
            cursor.execute('ALTER TABLE workflow_node_runs ADD COLUMN custom_legacy_data text')
        try:
            with self.assertRaisesRegex(RuntimeError, 'custom_legacy_data'):
                with connection.schema_editor() as editor:
                    migration.allow_legacy_run_columns_null(apps, editor)
        finally:
            with connection.schema_editor() as editor:
                editor._remake_table(WorkflowNodeRun)
