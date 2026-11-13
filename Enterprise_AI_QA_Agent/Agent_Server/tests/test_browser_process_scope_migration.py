"""Actual Alembic in owned schemas, preserving legacy allocation originals."""
import io

from alembic import command
import pytest

from test_schema_migrations import configuration,live_schema

REVISION="20261113_0011"


def test_offline_scope_upgrade_only_adds_nullable_evidence():
    output=io.StringIO()
    command.upgrade(configuration(output=output),REVISION,sql=True)
    ddl=output.getvalue()
    assert "ALTER TABLE IF EXISTS agent_browser_allocations ADD COLUMN IF NOT EXISTS process_scope JSONB NULL" in ddl
    assert "UPDATE agent_browser_allocations" not in ddl


@pytest.mark.parametrize("existing",[False,True])
@pytest.mark.parametrize("name",["browser_scopes",'"Browser.Scope"'])
def test_scope_migration_preserves_old_row_and_missing_table(live_schema,existing,name):
    settings,engine,schema=live_schema
    table=f'"{schema}".{name}'
    settings.database.postgres_browser_allocation_table=table
    config=configuration(settings)
    with engine.begin() as connection:
        connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
        config.attributes["connection"]=connection
        if existing:
            connection.exec_driver_sql(f"CREATE TABLE {table} (allocation_id TEXT, original JSONB)")
            connection.exec_driver_sql(f"INSERT INTO {table} VALUES ('legacy','{{\"retained\":true}}')")
        command.upgrade(config,REVISION)
        command.upgrade(config,REVISION)
        if existing:
            row=connection.exec_driver_sql(f"SELECT * FROM {table}").mappings().one()
            assert dict(row)=={"allocation_id":"legacy","original":{"retained":True},"process_scope":None}
        else:
            assert connection.exec_driver_sql("SELECT to_regclass(%s)",(table,)).scalar_one() is None
    with pytest.raises(RuntimeError,match="cannot be destructively downgraded"),engine.begin() as connection:
        connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
        config.attributes["connection"]=connection
        command.downgrade(config,"20261112_0010")
