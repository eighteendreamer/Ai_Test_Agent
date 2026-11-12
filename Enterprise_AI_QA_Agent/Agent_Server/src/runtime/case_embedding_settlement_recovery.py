"""Settlement-only lineage on the existing embedding job/outbox transactions.

Reference: ControlledCaseSettlementRecovery's original producer binding and
atomic successor/outbox. The shared completion fact rule owns vector semantics;
this module carries no embedding, replica publisher or scheduling implementation.
"""
import logging
from typing import Any
from pydantic import TypeAdapter

from src.application.test_cases.embedding_saved_response import SavedCaseEmbeddingApplication
from src.infrastructure.postgres_case_embedding_completion import require_completion_effects
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.case_embedding_operation import CASE_EMBEDDING_SOURCE_FIELDS
from src.schemas.case_embedding_settlement import (CaseEmbeddingSettlementAdmission,CaseEmbeddingSettlementReceipt,
    embedding_settlement_task_id)
from src.schemas.embedding_task import TestCaseEmbeddingTask,TestCaseEmbeddingSettlementTask
from src.schemas.framework_approval import approval_value_hash

LOGGER=logging.getLogger(__name__)


class CaseEmbeddingSettlements:
    def __init__(self,jobs):
        self.jobs=jobs
        self.settings=jobs._settings
        self.outbox=self.settings.database.postgres_task_outbox_table

    def _original(self,cur,task_id):
        row=self.jobs._read_job(cur,task_id)
        if (row is None or self.jobs._settlement_state(row)[0]!="embedding"
            or row["status"]!="recovery_required" or row.get("recovery_phase") not in {"embedding","persisted","replicating"}
            or row.get("completion_receipt") is not None):
            raise ValueError("Settlement has no original uncompleted effect recovery job")
        execution=SavedCaseEmbeddingApplication.from_row(self.jobs,row)
        _,row,operation,record,proof,intent,replica=require_completion_effects(cur,self.jobs,execution)
        cur.execute(f"SELECT to_jsonb(original) AS record FROM {self.jobs._table} original WHERE task_id=%s",(task_id,))
        original=cur.fetchone()["record"]
        cur.execute(f"SELECT stream,payload FROM {self.outbox} WHERE event_key=%s FOR SHARE",("embedding:"+task_id,))
        producer=cur.fetchone()
        if producer is None:
            raise ValueError("Settlement original producer outbox is missing")
        delivery=TestCaseEmbeddingTask.model_validate(producer["payload"])
        if tuple(getattr(delivery,k) for k in CASE_EMBEDDING_SOURCE_FIELDS)!=tuple(row[k] for k in CASE_EMBEDDING_SOURCE_FIELDS):
            raise ValueError("Settlement original producer differs from its original job")
        facts=dict(task_id=embedding_settlement_task_id(task_id,row["attempts"]),origin_task_id=task_id,
            origin_attempt=row["attempts"],origin_sha256=approval_value_hash(original),
            source_sha256=approval_value_hash({k:embedding_settlement_task_id(task_id,row["attempts"])
                if k=="task_id" else row[k] for k in CASE_EMBEDDING_SOURCE_FIELDS}),
            producer_sha256=approval_value_hash({"stream":producer["stream"],"payload":producer["payload"]}),
            intent_sha256=approval_value_hash(intent.model_dump(mode="json")),
            operation_sha256=approval_value_hash(operation.model_dump(mode="json")),
            application_sha256=approval_value_hash(proof.model_dump(mode="json")),
            replica_sha256=approval_value_hash(replica.model_dump(mode="json")) if intent.replica_required else None,
            embedding_version=record.embedding_version,embedding_dimension=record.embedding_dimension,
            redis_key=replica.target.redis_key if intent.replica_required else None)
        return facts,producer,delivery

    @staticmethod
    def _require_facts(admission,facts):
        if admission.model_dump(exclude={"schema_version","scope","admitted_at","asset_sha256"})!=facts:
            raise ValueError("Settlement original facts changed after admission")

    @staticmethod
    def _command(proof,original):
        return TestCaseEmbeddingSettlementTask.model_validate({**original.model_dump(mode="json"),
            "schema_version":2,"task_id":proof.task_id,"execution_kind":"settlement_only",
            "created_at":proof.admitted_at,"settlement_admission":proof.model_dump(mode="json")})

    def _delivery(self,cur,row,command):
        if row is None:
            raise ValueError("Settlement delivery has no admitted durable job")
        kind,admission,_=self.jobs._settlement_state(row)
        if kind!="settlement_only" or admission!=command.settlement_admission:
            raise ValueError("Settlement delivery differs from its durable admission")
        if tuple(row[k] for k in CASE_EMBEDDING_SOURCE_FIELDS)!=tuple(getattr(command,k) for k in CASE_EMBEDDING_SOURCE_FIELDS):
            raise ValueError("Settlement delivery changed its original source envelope")
        cur.execute(f"SELECT payload FROM {self.outbox} WHERE event_key=%s",("embedding:"+command.task_id,))
        outbox=cur.fetchone()
        if outbox is None or outbox["payload"]!=command.model_dump(mode="json"):
            raise ValueError("Settlement delivery differs from its exact admitted outbox")
        return admission

    def validate_delivery(self,command):
        with postgres_connect(self.settings) as conn,conn.cursor() as cur:
            self._delivery(cur,self.jobs._read_job(cur,command.task_id),command)

    def admit(self,task_id):
        with postgres_connect(self.settings) as conn,conn.cursor() as cur:
            facts,producer,original=self._original(cur,task_id)
            existing=self.jobs._lock_job(cur,facts["task_id"])
            if existing is not None:
                kind,proof,_=self.jobs._settlement_state(existing)
                if kind!="settlement_only":
                    raise ValueError("Settlement successor identity is occupied by another job kind")
                self._require_facts(proof,facts)
                self._delivery(cur,existing,self._command(proof,original))
                return self.jobs._from_row(existing)
            cur.execute("SELECT clock_timestamp() AS now")
            values=dict(schema_version=1,scope="case_embedding_settlement_admission_only",**facts,
                admitted_at=cur.fetchone()["now"])
            # Use the model's JSON datetime representation for the frozen asset digest.
            encoded=TypeAdapter(Any).dump_python(values,mode="json")
            proof=CaseEmbeddingSettlementAdmission(**values,asset_sha256=approval_value_hash(encoded))
            command=self._command(proof,original)
            if not self.jobs.insert_job(cur,command.model_dump(mode="json"),table_name=self.jobs._table):
                raise RuntimeError("Settlement successor insert conflicted with its original identity")
            cur.execute(f"UPDATE {self.jobs._table} SET execution_kind='settlement_only',settlement_admission=%s::jsonb WHERE task_id=%s",
                (proof.model_dump_json(),proof.task_id))
            cur.execute(f"INSERT INTO {self.outbox} (event_key,stream,payload) VALUES (%s,%s,%s::jsonb)",
                ("embedding:"+proof.task_id,producer["stream"],command.model_dump_json()))
            self._require_facts(proof,self._original(cur,task_id)[0])
            row=self.jobs._read_job(cur,proof.task_id)
            self._delivery(cur,row,command)
            result=self.jobs._from_row(row)
        LOGGER.info("case_embedding_settlement_admitted",extra={"task_id":result.task_id,
            "recovery_source":task_id,"automatic_replay":False})
        return result

    def complete(self,command,claim):
        with postgres_connect(self.settings) as conn,conn.cursor() as cur:
            facts,_,original=self._original(cur,command.settlement_admission.origin_task_id)
            row=self.jobs._lock_job(cur,command.task_id)
            proof=self._delivery(cur,row,command)
            self._require_facts(proof,facts)
            cur.execute("SELECT clock_timestamp() AS now")
            now=cur.fetchone()["now"]
            if (row["status"]!="claimed" or row["worker_id"]!=claim.worker_id or row["attempts"]!=claim.attempts
                or row["lease_expires_at"] is None or row["lease_expires_at"]<=now or row["execution_protocol_version"]!=1):
                return False
            values=TypeAdapter(Any).dump_python(dict(schema_version=1,scope="case_embedding_successor_settlement_only",
                task_id=claim.task_id,origin_task_id=proof.origin_task_id,origin_attempt=proof.origin_attempt,
                origin_sha256=proof.origin_sha256,admission_sha256=approval_value_hash(proof.model_dump(mode="json")),
                execution_attempt=claim.attempts,worker_id=claim.worker_id,recorded_at=now),mode="json")
            receipt=CaseEmbeddingSettlementReceipt(**values,receipt_sha256=approval_value_hash(values))
            cur.execute(f"""UPDATE {self.jobs._table} SET status='completed',worker_id=NULL,lease_expires_at=NULL,
                completed_at=%s,updated_at=%s,last_error_type=NULL,settlement_receipt=%s::jsonb,
                embedding_version=%s,embedding_dimension=%s,redis_key=%s WHERE task_id=%s AND status='claimed'
                AND worker_id=%s AND attempts=%s AND lease_expires_at>clock_timestamp() AND execution_protocol_version=1
                AND execution_kind='settlement_only' AND settlement_admission=%s::jsonb""",
                (now,now,receipt.model_dump_json(),proof.embedding_version,proof.embedding_dimension,proof.redis_key,
                    claim.task_id,claim.worker_id,claim.attempts,proof.model_dump_json()))
            if cur.rowcount!=1:
                return False
            self._require_facts(proof,self._original(cur,proof.origin_task_id)[0])
            result=self.jobs._read_job(cur,claim.task_id)
            self._delivery(cur,result,command)
            self.jobs._from_row(result)
        LOGGER.info("case_embedding_settlement_recorded",extra={"task_id":claim.task_id,
            "execution_attempt":claim.attempts,"recovery_source":proof.origin_task_id,"automatic_replay":False})
        return True
