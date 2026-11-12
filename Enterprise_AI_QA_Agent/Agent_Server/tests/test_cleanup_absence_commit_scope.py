"""A result digest cannot broaden the Docker absence target it confirms."""
import json
from dataclasses import replace
from datetime import datetime,timezone

import pytest
from psycopg import sql

from test_browser_cleanup_query import browser_query,browser_inventory,originals
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.framework_approval import approval_value_hash
from src.schemas.resource_cleanup import DockerResourceAbsenceObservation


@pytest.mark.asyncio
@pytest.mark.parametrize("field",["container_id","allocation_id"])
@pytest.mark.parametrize("consumer",["completed","claim","readonly"])
async def test_resealed_absence_result_cannot_change_original_target(browser_inventory,field,consumer):
    h=browser_inventory
    lease=replace(h.lease,resource_type="docker",resource_id="absence-proof-scope",external_resource_id="a"*64)
    task_id="absence-proof-scope"
    await h.store.begin(task_id,lease,worker_id="original",namespace=h.prefix)
    absence=DockerResourceAbsenceObservation(container_id=lease.external_resource_id,allocation_id=lease.allocation_id,
        lease_namespace=h.prefix,observer_worker_id="observer",observed_at=datetime.now(timezone.utc))
    await h.store.complete_observed_absence(task_id,lease,absence,namespace=h.prefix)
    row=originals(h)["receipt"][0]["record"]
    row["record"]["absence_observation"][field]="b"*(64 if field=="container_id" else 32)
    commit=row["record"]["result_commit"]
    plain={**row,"record":{k:v for k,v in row["record"].items() if k!="result_commit"}}
    commit["result_receipt_sha256"]=approval_value_hash(plain)
    commit["receipt_sha256"]=approval_value_hash({k:v for k,v in commit.items() if k!="receipt_sha256"})
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET record=%s::jsonb WHERE task_id=%s").format(h.store._table),
            (json.dumps(row["record"]),task_id))
    before=originals(h)
    if consumer=="readonly":
        assert (await h.store.reconcile(task_id,lease,namespace=h.prefix)).status=="drifted"
    else:
        with pytest.raises(ValueError,match="receipt|identity|commit"):
            if consumer=="completed": await h.store.completed(task_id,allocation_id=lease.allocation_id)
            else: await h.store.begin("scope-alias",lease,worker_id="replacement",namespace=h.prefix)
    assert originals(h)==before and h.process.poll() is None
