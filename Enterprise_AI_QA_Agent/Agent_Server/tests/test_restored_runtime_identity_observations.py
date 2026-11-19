"""Exercise the exact failed manifest identity query against both real stores."""
from __future__ import annotations

import pytest

from tests.test_all_stores_restricted_manifest import read_database_identities
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_mysql_model_schema_lifecycle import live, model_login

pytestmark = live


@pytest.mark.asyncio
async def test_original_manifest_identity_observer_reads_real_restricted_databases(
        restricted_checkpoint_login, model_login):
    pg = restricted_checkpoint_login
    mysql = model_login
    settings = pg.settings.model_copy(deep=True)
    for field in ("mysql_host", "mysql_port", "mysql_user", "mysql_password", "mysql_database"):
        setattr(settings.database, field, getattr(mysql.settings.database, field))
    actual_pg, actual_mysql = read_database_identities(settings)
    assert actual_pg == {"name": pg.role, "database": pg.settings.database.postgres_database}
    assert actual_mysql == {"name": mysql.settings.database.mysql_user + "@%",
        "database": mysql.settings.database.mysql_database}
