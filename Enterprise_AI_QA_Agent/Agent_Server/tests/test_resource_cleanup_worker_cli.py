from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
from uuid import uuid4

import pytest
from redis import Redis

from src.core.config import get_settings
from src.cli.run_resource_cleanup_worker import _run_workers


def assert_cleanup_settings(settings):
    from tests.isolated_live_services import _isolated_redis_target, assert_isolated_settings

    # Use the same explicit target as the isolated runner in parent and child.
    # DB0 belongs to the vector fixtures and cannot host cleanup deliveries.
    target = _isolated_redis_target(os.environ)
    if target[2] == 0:
        raise ValueError("Cleanup tests require a dedicated nonzero Redis database")
    assert_isolated_settings(settings, redis_target=target)


@pytest.mark.parametrize("selected,actual,marked", [("0", "0", "1"), ("9", "8", "1"), ("9", "9", "0")])
def test_cleanup_cli_rejects_shared_unmarked_or_mismatched_redis(monkeypatch, selected, actual, marked):
    from types import SimpleNamespace

    monkeypatch.setenv("QA_USE_EXISTING_REDIS", "1")
    monkeypatch.setenv("QA_USE_EXISTING_REDIS_EMPTY_DB", marked)
    monkeypatch.setenv("QA_ISOLATED_REDIS_DATABASE", selected)
    monkeypatch.setenv("QA_ISOLATED_REDIS_HOST_PORT", "6379")
    database = SimpleNamespace(postgres_host="127.0.0.1", postgres_port=55439,
        postgres_database="qa_agent_test", postgres_user="postgres", redis_url=f"redis://127.0.0.1:6379/{actual}")
    with pytest.raises(ValueError, match="Redis|QA_USE_EXISTING_REDIS_EMPTY_DB"):
        assert_cleanup_settings(SimpleNamespace(database=database))


class _StopAwareWorker:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.stop_calls = 0

    async def run(self) -> None:
        self.started.set()
        await self.stopped.wait()

    def stop(self) -> None:
        self.stop_calls += 1
        self.stopped.set()


@pytest.mark.asyncio
async def test_sigterm_stops_all_cleanup_workers_and_restores_previous_handler():
    previous_handler = signal.getsignal(signal.SIGTERM)
    workers = [_StopAwareWorker(), _StopAwareWorker(), _StopAwareWorker()]
    runner = asyncio.create_task(_run_workers(*workers))
    try:
        await asyncio.wait_for(
            asyncio.gather(*(worker.started.wait() for worker in workers)), timeout=1
        )
        installed_handler = signal.getsignal(signal.SIGTERM)
        assert callable(installed_handler)
        assert installed_handler is not previous_handler
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(runner, timeout=1)

        assert [worker.stop_calls for worker in workers] == [1, 1, 1]
        assert all(worker.stopped.is_set() for worker in workers)
        assert signal.getsignal(signal.SIGTERM) is previous_handler
    finally:
        if not runner.done():
            installed_handler = signal.getsignal(signal.SIGTERM)
            if installed_handler is not previous_handler:
                signal.raise_signal(signal.SIGTERM)
            if not runner.done():
                runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)


def test_sigterm_stops_cleanup_workers_in_an_independent_process():
    script = textwrap.dedent(
        """
        import asyncio
        import signal

        from src.cli.run_resource_cleanup_worker import _run_workers

        class Worker:
            def __init__(self, send_signal=False):
                self.send_signal = send_signal
                self.stopped = asyncio.Event()
                self.stop_calls = 0

            async def run(self):
                if self.send_signal:
                    await asyncio.sleep(0)
                    signal.raise_signal(signal.SIGTERM)
                await self.stopped.wait()

            def stop(self):
                self.stop_calls += 1
                self.stopped.set()

        async def main():
            previous_handler = signal.getsignal(signal.SIGTERM)
            workers = [Worker(send_signal=True), Worker(), Worker()]
            await _run_workers(*workers)
            assert [worker.stop_calls for worker in workers] == [1, 1, 1]
            assert all(worker.stopped.is_set() for worker in workers)
            assert signal.getsignal(signal.SIGTERM) is previous_handler

        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert result.returncode == 0, (
        f"SIGTERM subprocess exited {result.returncode}; "
        f"stdout={result.stdout!r}; stderr={result.stderr!r}"
    )


@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_POSTGRES_TESTS") != "1"
    or os.environ.get("RUN_LIVE_REDIS_TESTS") != "1",
    reason="requires the isolated PostgreSQL and Redis test services",
)
@pytest.mark.parametrize("with_inflight_cleanup", [False, True], ids=["idle", "inflight-receipt"])
def test_cleanup_cli_main_stops_in_an_independent_process_on_sigterm(with_inflight_cleanup):
    settings = get_settings()
    assert_cleanup_settings(settings)
    namespace = f"qa:test:cleanup-cli:{uuid4().hex}"
    stream = f"{namespace}:cleanup"
    resource_id = f"cleanup-cli-{uuid4().hex}"
    environment = os.environ.copy()
    environment.update({
        "ORCHESTRATION__RESOURCE_LEASE_NAMESPACE": namespace,
        "ORCHESTRATION__REDIS_TASK_OUTBOX_STREAMS": stream,
        "A3_CLEANUP_TEST_INFLIGHT": "1" if with_inflight_cleanup else "0",
        "A3_CLEANUP_TEST_RESOURCE_ID": resource_id,
    })
    task_id = None
    if with_inflight_cleanup:
        from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
        from src.runtime.resource_lease_manager import RedisResourceLeaseManager

        store = PostgresResourceCleanupStore(settings)
        asyncio.run(store.initialize())
        manager = RedisResourceLeaseManager(
            settings.database.redis_url,
            key_prefix=namespace,
            cleanup_stream=stream,
        )

        async def enqueue_cleanup_delivery():
            await manager.connect()
            try:
                lease = await manager.acquire(
                    resource_type="docker",
                    resource_id=resource_id,
                    worker_id="cleanup-cli-test-seeder",
                    lease_seconds=120,
                    project_id=f"project-{uuid4().hex}",
                    session_id=f"session-{uuid4().hex}",
                    run_id=f"run-{uuid4().hex}",
                    run_item_id=f"item-{uuid4().hex}",
                    attempt_id=f"attempt-{uuid4().hex}",
                )
                assert await manager.prepare_allocation(lease, uuid4().hex)
                delivery_task_id = f"task_cleanup_{lease.lease_token}"
                assert await manager.retire(lease)
                return delivery_task_id
            finally:
                await manager.close()

        try:
            task_id = asyncio.run(enqueue_cleanup_delivery())
        except BaseException:
            client = Redis.from_url(settings.database.redis_url, decode_responses=True)
            try:
                keys = list(client.scan_iter(match=f"{namespace}:*"))
                if keys:
                    client.delete(*keys)
            finally:
                client.close()
            raise
    script = textwrap.dedent(
        """
        import os
        import asyncio
        import signal
        import threading
        import time

        from src.application.docker_management_service import DockerManagementService
        from src.core.config import get_settings
        from tests.test_resource_cleanup_worker_cli import assert_cleanup_settings
        from src.runtime.redis_task_worker import RedisTaskWorker
        from src.runtime.resource_cleanup_worker import ResourceCleanupWorker
        import src.runtime.browser_resource_cleanup as browser_cleanup

        settings = get_settings()
        assert_cleanup_settings(settings)
        namespace = os.environ["ORCHESTRATION__RESOURCE_LEASE_NAMESPACE"]
        assert settings.orchestration.resource_lease_namespace == namespace
        assert settings.orchestration.cleanup_task_stream == f"{namespace}:cleanup"

        inflight = os.environ["A3_CLEANUP_TEST_INFLIGHT"] == "1"
        callback_started = threading.Event()
        cleanup_stop_called = threading.Event()
        if inflight:
            class BlockingCleanup:
                async def __call__(self, lease):
                    assert lease.resource_id == os.environ["A3_CLEANUP_TEST_RESOURCE_ID"]
                    callback_started.set()
                    print("cleanup_callback_started", flush=True)
                    stopped = await asyncio.to_thread(cleanup_stop_called.wait, 5)
                    assert stopped, "SIGTERM did not stop the cleanup worker while callback was active"
                    print("cleanup_callback_finished", flush=True)

                async def reconcile(self, _manager):
                    return 0

            from src.cli import run_resource_cleanup_worker as cli
            cleanup = BlockingCleanup()
            cli.build_cleanup_callbacks = lambda *_args, **_kwargs: {"docker": cleanup}
        else:
            async def no_docker_containers(self, *, cleanup_filter):
                return []

            DockerManagementService.list_containers = no_docker_containers
            browser_cleanup.browser_processes = lambda **_kwargs: []
            from src.cli import run_resource_cleanup_worker as cli

        started_count = [0]
        started_lock = threading.Lock()
        workers_started = threading.Event()

        def mark_worker_started():
            with started_lock:
                started_count[0] += 1
                if started_count[0] == 3:
                    workers_started.set()

        original_reaper_run = ResourceCleanupWorker.run
        original_task_worker_run = RedisTaskWorker.run
        original_task_worker_stop = RedisTaskWorker.stop

        def observed_task_worker_stop(self):
            original_task_worker_stop(self)
            cleanup_stop_called.set()

        RedisTaskWorker.stop = observed_task_worker_stop

        async def observed_reaper_run(self):
            mark_worker_started()
            await original_reaper_run(self)

        async def observed_task_worker_run(self):
            mark_worker_started()
            await original_task_worker_run(self)

        ResourceCleanupWorker.run = observed_reaper_run
        RedisTaskWorker.run = observed_task_worker_run

        previous_handler = signal.getsignal(signal.SIGTERM)
        signal_ready = threading.Event()

        def send_sigterm_after_handler_installation():
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if (signal.getsignal(signal.SIGTERM) is not previous_handler
                        and workers_started.is_set()
                        and (not inflight or callback_started.is_set())):
                    signal_ready.set()
                    signal.raise_signal(signal.SIGTERM)
                    return
                time.sleep(0.01)

        sender = threading.Thread(
            target=send_sigterm_after_handler_installation,
            name="cleanup-cli-sigterm-sender",
            daemon=True,
        )
        sender.start()
        cli.main()
        sender.join(timeout=2)
        assert signal_ready.is_set()
        assert not sender.is_alive()
        print("cleanup_cli_main_returned", flush=True)
        """
    )
    client = Redis.from_url(settings.database.redis_url, decode_responses=True)
    try:
        if not with_inflight_cleanup:
            assert not list(client.scan_iter(match=f"{namespace}:*"))
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env=environment,
        )
        assert result.returncode == 0, (
            f"cleanup CLI exited {result.returncode}; "
            f"stdout={result.stdout!r}; stderr={result.stderr!r}"
        )
        process_output = result.stdout + result.stderr
        assert "resource_cleanup_shutdown_requested" in process_output
        assert "cleanup_cli_main_returned" in result.stdout
        if with_inflight_cleanup:
            assert "cleanup_callback_started" in result.stdout
            assert "cleanup_callback_finished" in result.stdout
            receipt = asyncio.run(asyncio.to_thread(
                PostgresResourceCleanupStore(settings)._read_sync, task_id
            ))
            assert receipt is not None
            assert receipt["status"] == "completed"
            assert receipt["attempts"] == 1
            assert receipt["record"]["result_commit"]
            group = f"{settings.orchestration.redis_task_consumer_group}:cleanup"
            assert client.xpending_range(stream, group, min="-", max="+", count=10) == []
            deliveries = client.xrange(stream)
            assert len(deliveries) == 1
            payload = json.loads(deliveries[0][1]["payload"])
            assert payload["task_id"] == task_id
            assert payload["resource_id"] == resource_id
    finally:
        if task_id is not None:
            from psycopg import sql

            from src.infrastructure.postgres_runtime import postgres_connect
            from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore

            with postgres_connect(settings) as conn, conn.cursor() as cursor:
                cursor.execute(sql.SQL("DELETE FROM {} WHERE task_id = %s").format(
                    sql.Identifier(settings.database.postgres_resource_cleanup_table)
                ), (task_id,))
            assert PostgresResourceCleanupStore(settings)._read_sync(task_id) is None
        keys = list(client.scan_iter(match=f"{namespace}:*"))
        if keys:
            client.delete(*keys)
        assert not list(client.scan_iter(match=f"{namespace}:*"))
        client.close()


@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_POSTGRES_TESTS") != "1"
    or os.environ.get("RUN_LIVE_REDIS_TESTS") != "1",
    reason="requires the isolated PostgreSQL and Redis test services",
)
@pytest.mark.parametrize("real_docker", [False, True], ids=["isolated-callback", "real-docker"])
def test_cleanup_cli_once_consumes_original_delivery_in_an_independent_process(real_docker):
    settings = get_settings()
    assert_cleanup_settings(settings)
    docker_image = "busybox@sha256:dc2d74b28e4cf8984fa52af1f39bc7c3d9c73760b41a74d629f5d11b1ab28616"
    if real_docker:
        if os.environ.get("RUN_LIVE_DOCKER_TESTS") != "1":
            pytest.skip("requires explicitly enabled isolated Docker cleanup")
        if shutil.which("docker") is None:
            pytest.skip("Docker CLI is unavailable")
        image = subprocess.run(
            ["docker", "image", "inspect", docker_image],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if image.returncode != 0:
            pytest.skip(
                "fixed BusyBox digest is not cached; refusing to pull it: "
                f"stdout={image.stdout!r}; stderr={image.stderr!r}"
            )

    namespace = f"qa:test:cleanup-cli-once:{uuid4().hex}"
    stream = f"{namespace}:cleanup"
    resource_id = f"cleanup-cli-once-{uuid4().hex}"
    allocation_id = uuid4().hex
    container_name = f"qa-cleanup-cli-once-{uuid4().hex}"
    worker_id = f"cleanup-cli-once-{uuid4().hex}"
    environment = os.environ.copy()
    environment.update({
        "ORCHESTRATION__RESOURCE_LEASE_NAMESPACE": namespace,
        "ORCHESTRATION__REDIS_TASK_OUTBOX_STREAMS": stream,
        "A3_CLEANUP_TEST_RESOURCE_ID": resource_id,
        "A3_CLEANUP_TEST_REAL_DOCKER": "1" if real_docker else "0",
        "A3_CLEANUP_TEST_WORKER_ID": worker_id,
    })

    from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
    from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager

    store = PostgresResourceCleanupStore(settings)
    asyncio.run(store.initialize())
    allocations = PostgresResourceAllocationStore(settings)
    asyncio.run(allocations.initialize())
    manager = RedisResourceLeaseManager(
        settings.database.redis_url,
        key_prefix=namespace,
        cleanup_stream=stream,
    )
    task_id = None
    container_id = ""
    container_creation_requested = False
    redis_connected = False

    async def enqueue_cleanup_delivery():
        nonlocal container_creation_requested, container_id, redis_connected, task_id
        await manager.connect()
        redis_connected = True
        try:
            lease = await manager.acquire(
                resource_type="docker",
                resource_id=resource_id,
                worker_id="cleanup-cli-once-test-seeder",
                lease_seconds=120,
                project_id=f"project-{uuid4().hex}",
                session_id=f"session-{uuid4().hex}",
                run_id=f"run-{uuid4().hex}",
                run_item_id=f"item-{uuid4().hex}",
                attempt_id=f"attempt-{uuid4().hex}",
            )
            await allocations.prepare(
                allocation_id,
                lease,
                namespace=manager.namespace,
                container_name=container_name,
            )
            assert await manager.prepare_allocation(lease, allocation_id)
            if real_docker:
                existing = subprocess.run(
                    ["docker", "container", "inspect", container_name],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                existing_output = existing.stdout + existing.stderr
                assert existing.returncode != 0 and "No such container:" in existing_output, (
                    "Could not prove the UUID Docker name is unused; refusing creation: "
                    f"exit={existing.returncode}; stdout={existing.stdout!r}; "
                    f"stderr={existing.stderr!r}"
                )
                labels = {
                    "enterprise-ai-qa-agent": "managed",
                    "qa.allocation_id": allocation_id,
                    "qa.lease_namespace": manager.namespace,
                    "qa.resource_id": lease.resource_id,
                    "qa.fencing_token": str(lease.fencing_token),
                    "qa.project_id": lease.project_id,
                    "qa.session_id": lease.session_id,
                    "qa.run_id": lease.run_id,
                    "qa.run_item_id": lease.run_item_id,
                    "qa.attempt_id": lease.attempt_id,
                }
                docker_args = ["docker", "run", "--detach", "--pull=never", "--network", "none", "--name", container_name]
                for key, value in labels.items():
                    docker_args.extend(["--label", f"{key}={value}"])
                container_creation_requested = True
                created = subprocess.run(
                    [*docker_args, docker_image, "sleep", "300"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert created.returncode == 0, (
                    f"Docker create failed; stdout={created.stdout!r}; stderr={created.stderr!r}"
                )
                container_id = created.stdout.strip()
                assert len(container_id) == 64, f"Unexpected Docker container ID: {container_id!r}"
                await allocations.bind(allocation_id, container_id)
                assert await manager.bind(lease, container_id)
            task_id = f"task_cleanup_{lease.lease_token}"
            assert await manager.retire(lease)
            return task_id
        finally:
            await manager.close()

    try:
        task_id = asyncio.run(enqueue_cleanup_delivery())
        script = textwrap.dedent(
            """
            import os
            import sys

            from src.cli import run_resource_cleanup_worker as cli
            from src.core.config import get_settings
            from tests.test_resource_cleanup_worker_cli import assert_cleanup_settings

            settings = get_settings()
            assert_cleanup_settings(settings)
            assert settings.orchestration.resource_lease_namespace == os.environ[
                "ORCHESTRATION__RESOURCE_LEASE_NAMESPACE"
            ]
            assert settings.orchestration.cleanup_task_stream == (
                f"{os.environ['ORCHESTRATION__RESOURCE_LEASE_NAMESPACE']}:cleanup"
            )

            if os.environ["A3_CLEANUP_TEST_REAL_DOCKER"] == "1":
                original_build_callbacks = cli.build_cleanup_callbacks

                def build_scoped_callbacks(current_settings, **kwargs):
                    callbacks = original_build_callbacks(current_settings, **kwargs)

                    class ScopedCallback:
                        def __init__(self, callback, resource_type):
                            self._callback = callback
                            self._resource_type = resource_type

                        async def __call__(self, lease):
                            if self._resource_type == "docker":
                                assert lease.resource_id == os.environ[
                                    "A3_CLEANUP_TEST_RESOURCE_ID"
                                ]
                                print("cleanup_cli_once_callback_invoked", flush=True)
                            await self._callback(lease)

                        async def reconcile(self, _manager):
                            return 0

                    return {
                        resource_type: ScopedCallback(callback, resource_type)
                        for resource_type, callback in callbacks.items()
                    }

                cli.build_cleanup_callbacks = build_scoped_callbacks
            else:
                class Cleanup:
                    async def __call__(self, lease):
                        assert lease.resource_id == os.environ["A3_CLEANUP_TEST_RESOURCE_ID"]
                        print("cleanup_cli_once_callback_invoked", flush=True)

                    async def reconcile(self, _manager):
                        return 0

                cli.build_cleanup_callbacks = lambda *_args, **_kwargs: {"docker": Cleanup()}

            sys.argv = [
                "run_resource_cleanup_worker",
                "--once",
                "--worker-id",
                os.environ["A3_CLEANUP_TEST_WORKER_ID"],
            ]
            cli.main()
            """
        )
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env=environment,
        )
        assert result.returncode == 0, (
            f"cleanup CLI --once exited {result.returncode}; "
            f"stdout={result.stdout!r}; stderr={result.stderr!r}"
        )
        assert result.stdout.count("cleanup_cli_once_callback_invoked") == 1
        assert "resource_cleanup_reaped=0" in result.stdout
        assert "resource_cleanup_completed=1" in result.stdout

        receipt = store._read_sync(task_id)
        assert receipt is not None
        assert receipt["status"] == "completed"
        assert receipt["attempts"] == 1
        assert receipt["record"]["result_commit"]

        if real_docker:
            inspected = subprocess.run(
                ["docker", "container", "inspect", container_id],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            inspected_output = inspected.stdout + inspected.stderr
            assert inspected.returncode != 0 and "No such container:" in inspected_output, (
                "The cleanup CLI left its test-owned Docker container present: "
                f"stdout={inspected.stdout!r}; stderr={inspected.stderr!r}"
            )

        client = Redis.from_url(settings.database.redis_url, decode_responses=True)
        try:
            group = f"{settings.orchestration.redis_task_consumer_group}:cleanup"
            assert client.xpending_range(stream, group, min="-", max="+", count=10) == []
            deliveries = client.xrange(stream)
            assert len(deliveries) == 1
            payload = json.loads(deliveries[0][1]["payload"])
            assert payload["task_id"] == task_id
            assert payload["resource_id"] == resource_id
        finally:
            client.close()
    finally:
        cleanup_target = container_id
        if not cleanup_target and container_creation_requested:
            inspected_name = subprocess.run(
                ["docker", "container", "inspect", "--format", "{{json .Config.Labels}}", container_name],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            inspected_name_output = inspected_name.stdout + inspected_name.stderr
            if inspected_name.returncode == 0:
                labels = json.loads(inspected_name.stdout)
                if (labels.get("qa.allocation_id") != allocation_id
                    or labels.get("qa.lease_namespace") != namespace
                    or labels.get("qa.resource_id") != resource_id):
                    raise AssertionError(
                        "Refusing to remove a same-name container with different test identity: "
                        f"name={container_name!r}; labels={labels!r}"
                    )
                cleanup_target = container_name
            elif "No such container:" not in inspected_name_output:
                raise AssertionError(
                    "Could not verify whether the test-owned Docker container exists: "
                    f"exit={inspected_name.returncode}; stdout={inspected_name.stdout!r}; "
                    f"stderr={inspected_name.stderr!r}"
                )

        if cleanup_target:
            removed = subprocess.run(
                ["docker", "container", "rm", "--force", cleanup_target],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            removed_output = removed.stdout + removed.stderr
            if removed.returncode != 0 and "No such container:" not in removed_output:
                raise AssertionError(
                    "Could not remove the test-owned Docker container "
                    f"(exit={removed.returncode}): {removed.stdout}{removed.stderr}"
                )
        if redis_connected:
            asyncio.run(manager.close())

        from psycopg import sql

        from src.infrastructure.postgres_runtime import postgres_connect

        with postgres_connect(settings) as conn, conn.cursor() as cursor:
            if task_id is not None:
                cursor.execute(sql.SQL("DELETE FROM {} WHERE task_id = %s").format(
                    store._queries
                ), (task_id,))
                cursor.execute(sql.SQL("DELETE FROM {} WHERE task_id = %s").format(
                    sql.Identifier(settings.database.postgres_resource_cleanup_table)
                ), (task_id,))
            cursor.execute(sql.SQL("DELETE FROM {} WHERE allocation_id = %s").format(
                allocations._table
            ), (allocation_id,))
        if task_id is not None:
            assert store._read_sync(task_id) is None
        client = Redis.from_url(settings.database.redis_url, decode_responses=True)
        try:
            keys = list(client.scan_iter(match=f"{namespace}:*"))
            if keys:
                client.delete(*keys)
            assert not list(client.scan_iter(match=f"{namespace}:*"))
        finally:
            client.close()
