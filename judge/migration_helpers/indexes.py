from django.db import migrations


class AddLargeIndex(migrations.AddIndex):
    """Allow a MariaDB index build to outlast the request query timeout."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        connection = schema_editor.connection
        if connection.vendor != "mysql" or not connection.mysql_is_mariadb:
            return super().database_forwards(
                app_label, schema_editor, from_state, to_state
            )

        model = to_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(connection.alias, model):
            # SET STATEMENT restores the session timeout even if the build fails.
            sql = self.index.create_sql(model, schema_editor)
            schema_editor.execute("SET STATEMENT max_statement_time=0 FOR %s" % sql)
