"""Preview an original job or admit its settlement-only successor to the existing outbox."""
import argparse
import asyncio
import json
import sys

from src.core.config import get_settings
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore


async def _run(args):
    settings=get_settings()
    successor=await PostgresEmbeddingJobStore(settings).ensure_settlement(args.task_id) if args.execute else None
    report=await PostgresTestCaseEmbeddingStore(settings).reconcile_application(args.task_id)
    return {"execute":args.execute,"scope":"settlement_admission_only",
        "successor_task_id":successor.task_id if successor is not None else None,"observation":report.model_dump(mode="json")}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id",required=True,help="Exact original job identity")
    parser.add_argument("--execute",action="store_true",help="Admit a settlement-only job and outbox; default is read-only preview")
    args=parser.parse_args()
    try:
        print(json.dumps(asyncio.run(_run(args)),ensure_ascii=False))
    except Exception as exc:
        print(f"case_embedding_settlement_admission_failed error_type={type(exc).__name__}",file=sys.stderr)
        raise SystemExit(1) from None


if __name__=="__main__":
    main()
