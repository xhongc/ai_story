from django.db import migrations, models
from django.db.migrations.state import ProjectState


def allow_legacy_credit_price_null(apps, schema_editor):
    table = apps.get_model('models', 'ModelProvider')._meta.db_table
    with schema_editor.connection.cursor() as cursor:
        columns = schema_editor.connection.introspection.get_table_description(cursor, table)
    if not any(column.name == 'credit_price' and not column.null_ok for column in columns):
        return

    # Preserve legacy prices without requiring the removed field on new inserts.
    state = ProjectState.from_apps(apps)
    migrations.AddField('modelprovider', 'credit_price', models.PositiveIntegerField()).state_forwards('models', state)
    provider = state.apps.get_model('models', 'ModelProvider')
    old_field = provider._meta.get_field('credit_price')
    new_field = models.PositiveIntegerField(null=True)
    new_field.set_attributes_from_name('credit_price')
    schema_editor.alter_field(provider, old_field, new_field)


class Migration(migrations.Migration):
    dependencies = [('models', '0005_remove_user_api_token')]

    operations = [
        migrations.RunPython(allow_legacy_credit_price_null, migrations.RunPython.noop),
    ]
