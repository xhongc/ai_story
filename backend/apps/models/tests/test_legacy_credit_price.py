from importlib import import_module

from django.apps import apps
from django.db import connection
from django.test import TransactionTestCase

from apps.models.models import ModelProvider


repair = import_module(
    'apps.models.migrations.0006_allow_legacy_credit_price_null'
).allow_legacy_credit_price_null


class LegacyCreditPriceMigrationTests(TransactionTestCase):
    def test_preserves_legacy_prices_and_allows_new_providers(self):
        existing = ModelProvider.objects.create(
            name='Existing', provider_type='llm', model_name='existing',
            api_url='https://example.com', api_key='test',
        )
        with connection.cursor() as cursor:
            cursor.execute('ALTER TABLE model_providers ADD COLUMN credit_price integer NOT NULL DEFAULT 7')
        try:
            with connection.schema_editor() as editor:
                repair(apps, editor)
            with connection.cursor() as cursor:
                cursor.execute('SELECT credit_price FROM model_providers WHERE id = %s', [existing.pk.hex])
                self.assertEqual(cursor.fetchone()[0], 7)
                columns = connection.introspection.get_table_description(cursor, 'model_providers')
                self.assertTrue(next(column for column in columns if column.name == 'credit_price').null_ok)
            ModelProvider.objects.create(
                name='New', provider_type='llm', model_name='new',
                api_url='https://example.com', api_key='test',
            )
            with connection.schema_editor() as editor:
                repair(apps, editor)
        finally:
            with connection.schema_editor() as editor:
                editor._remake_table(ModelProvider)

    def test_without_legacy_column_is_noop(self):
        with connection.schema_editor() as editor:
            repair(apps, editor)
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(cursor, 'model_providers')
        self.assertNotIn('credit_price', [column.name for column in columns])
