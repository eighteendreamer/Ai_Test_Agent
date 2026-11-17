"""Regress §506's captured main → K6 constructor → socket.getfqdn stall.

Resolver faults below isolate the recorded blocking boundary; they do not
claim to reproduce every historical 50-second main startup timeout.
"""
from __future__ import annotations

import json
import socket
from types import SimpleNamespace

import psutil
import pytest

from src.application.performance.k6_engine_adapter import K6EngineAdapter
from src.core.config import Settings
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from src.modes.performance_testing_mode.plan_state import PerfPlan, PerfTarget
from src.modes.performance_testing_mode.runtime import PerformanceTestingModeRuntime


@pytest.fixture
def no_dns(monkeypatch):
    def forbidden(*args, **kwargs):
        raise RuntimeError("recorded K6 host-discovery resolver boundary reached")

    for name in ("getfqdn", "getaddrinfo", "gethostbyaddr", "gethostbyname"):
        monkeypatch.setattr(socket, name, forbidden)


def test_unused_performance_runtime_does_not_discover_host_at_startup(no_dns, monkeypatch):
    def forbidden():
        pytest.fail("Unused performance mode must not enumerate local interfaces")

    monkeypatch.setattr(psutil, "net_if_addrs", forbidden)
    settings = Settings()
    settings.orchestration.performance_default_engine = "k6"
    runtime = PerformanceTestingModeRuntime(settings=settings)
    assert isinstance(runtime._engine_adapter, K6EngineAdapter)


@pytest.mark.parametrize("url", ["http://localhost:8080/a", "http://127.0.0.1:8080/a", "http://[::1]:8080/a"])
def test_literal_loopback_compiles_without_host_discovery(no_dns, monkeypatch, url):
    def forbidden():
        pytest.fail("Literal loopback does not require local interface discovery")

    monkeypatch.setattr(psutil, "net_if_addrs", forbidden)
    plan = PerfPlan(targets=[PerfTarget(name="owned", url=url)])
    script = K6EngineAdapter().build_script(plan)
    assert '"http://host.docker.internal:8080/a"' in script.script_content


def test_disabled_rewriting_and_result_parsing_do_not_discover_host(no_dns, monkeypatch):
    def forbidden():
        pytest.fail("Disabled rewriting and metric parsing must not inspect host networking")

    monkeypatch.setattr(psutil, "net_if_addrs", forbidden)
    url = "http://192.0.2.12:8080/a"
    adapter = K6EngineAdapter(rewrite_localhost=False)
    assert adapter.rewrite_target_url(url) == url
    parsed = K6EngineAdapter().parse_results(json.dumps({"metrics": {"http_reqs": {"count": 1}}}))
    assert parsed.samples == 1


def test_interface_addresses_drive_rewriting_once_without_dns(no_dns, monkeypatch, caplog):
    calls = []

    def interfaces():
        calls.append(True)
        return {"owned": [SimpleNamespace(family=socket.AF_INET, address="192.0.2.12"),
            SimpleNamespace(family=socket.AF_INET6, address="2001:db8::12"),
            SimpleNamespace(family=psutil.AF_LINK, address="aa:bb:cc:dd:ee:ff")]}

    monkeypatch.setattr(psutil, "net_if_addrs", interfaces)
    caplog.set_level("INFO", logger="src.application.performance.k6_engine_adapter")
    adapter = K6EngineAdapter()
    assert calls == []
    for url in ("http://192.0.2.12:8080/a?q=1#f", "http://[2001:db8::12]:8080/a?q=1#f"):
        assert adapter.rewrite_target_url(url) == "http://host.docker.internal:8080/a?q=1#f"
    for url in ("http://192.0.2.13:8080/a", "https://remote.invalid/a", "http://aa:bb:cc:dd:ee:ff/a"):
        assert adapter.rewrite_target_url(url) == url
    assert calls == [True]
    record, = [r for r in caplog.records if r.message == "performance_local_interfaces_detected"]
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {"result_count": 4}
    assert "192.0.2.12" not in caplog.text


def test_explicit_interface_snapshot_does_not_query_host(no_dns, monkeypatch):
    def forbidden():
        pytest.fail("An explicit interface snapshot must remain authoritative")

    monkeypatch.setattr(psutil, "net_if_addrs", forbidden)
    adapter = K6EngineAdapter(local_host_ips={"192.0.2.12"})
    assert adapter.rewrite_target_url("http://192.0.2.12/a") == "http://host.docker.internal/a"
    assert adapter.rewrite_target_url("http://192.0.2.13/a") == "http://192.0.2.13/a"
    assert K6EngineAdapter(local_host_ips=set()).rewrite_target_url("http://192.0.2.12/a") == "http://192.0.2.12/a"


def test_interface_failure_is_visible_and_cached_without_dns(no_dns, monkeypatch, caplog):
    calls = []

    def unavailable():
        calls.append(True)
        raise OSError("private-interface-diagnostic")

    monkeypatch.setattr(psutil, "net_if_addrs", unavailable)
    adapter = K6EngineAdapter()
    for _ in range(2):
        assert adapter.rewrite_target_url("http://192.0.2.12/a") == "http://192.0.2.12/a"
    assert adapter.rewrite_target_url("http://localhost/a") == "http://host.docker.internal/a"
    assert calls == [True]
    record, = [r for r in caplog.records if r.message == "performance_local_interfaces_unavailable"]
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {"error_type": "OSError", "result_count": 2}
    assert "private-interface-diagnostic" not in caplog.text
