"""Real non-cooperating process trees, independent from browser protocol mocks."""
import asyncio
import json
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

pytestmark=pytest.mark.skipif(sys.platform!="win32",reason="requires Windows Job Objects")

TREE_CODE="""import json,os,subprocess,sys,time,psutil
child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],
    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
    creationflags=subprocess.CREATE_NO_WINDOW)
print(json.dumps([{'pid':os.getpid(),'created_at':psutil.Process().create_time()},
    {'pid':child.pid,'created_at':psutil.Process(child.pid).create_time()}]),flush=True)
time.sleep(60)
"""


def live(identity):
    try:
        process=psutil.Process(identity["pid"])
        return process.create_time()==identity["created_at"] and process.is_running()
    except psutil.NoSuchProcess:
        return False


def cleanup(identities):
    handles=[]
    for identity in identities:
        try:
            handle=psutil.Process(identity["pid"])
            if handle.create_time()==identity["created_at"]:
                handles.append(handle)
                handle.kill()
        except psutil.NoSuchProcess:
            pass
    _,alive=psutil.wait_procs(handles,timeout=10)
    assert not alive


def controller(path,contained,ready):
    if contained:
        from src.runtime.windows_process_scope import WindowsProcessScope
        scope=WindowsProcessScope()
        child=scope.spawn([sys.executable,"-c",TREE_CODE],env=os.environ.copy())
    else:
        child=subprocess.Popen([sys.executable,"-c",TREE_CODE],stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
    identities=json.loads(child.stdout.readline())
    Path(path).write_text(json.dumps(identities),encoding="utf-8")
    ready.set()
    import time
    time.sleep(60)


@pytest.mark.asyncio
@pytest.mark.parametrize("contained",[False,True],ids=["uncontained-control","job-at-creation"])
async def test_parent_death_closes_only_the_contained_original_tree(tmp_path,contained,request):
    if contained:
        from src.runtime.windows_process_scope import WindowsProcessScope
    ctx=multiprocessing.get_context("spawn")
    ready=ctx.Event()
    path=tmp_path/"owned-processes.json"
    owner=ctx.Process(target=controller,args=(str(path),contained,ready))
    identities=[]
    owner.start()
    try:
        assert await asyncio.to_thread(ready.wait,20),f"tree never started; owner exit={owner.exitcode}"
        identities=json.loads(path.read_text(encoding="utf-8"))
        assert len(identities)==2 and all(live(item) for item in identities)
        owner.terminate()
        await asyncio.to_thread(owner.join,10)
        assert not owner.is_alive() and owner.exitcode!=0
        if contained:
            deadline=asyncio.get_running_loop().time()+10
            while any(live(item) for item in identities) and asyncio.get_running_loop().time()<deadline:
                await asyncio.sleep(.05)
            assert not any(live(item) for item in identities)
        else:
            assert all(live(item) for item in identities),"control did not reproduce orphaned descendants"
        request.node.user_properties.append(("owned_tree",json.dumps(identities)))
    finally:
        if owner.is_alive(): owner.terminate()
        await asyncio.to_thread(owner.join,10)
        if not identities and path.exists(): identities=json.loads(path.read_text(encoding="utf-8"))
        await asyncio.to_thread(cleanup,identities)


def test_job_close_is_scoped_waits_for_empty_and_stops_future_spawn():
    from src.runtime.windows_process_scope import WindowsProcessScope
    first,second=WindowsProcessScope(),WindowsProcessScope()
    children=[]
    try:
        for scope in (first,second):
            child=scope.spawn([sys.executable,"-c",TREE_CODE],env=os.environ.copy())
            identities=json.loads(child.stdout.readline())
            children.append((child,identities))
        # Windows also enrolled console-host descendants in the captured real
        # failure sample. Scope.close must wait for all members, not just Python.
        assert first.active_processes()>=2 and second.active_processes()>=2
        first.close(timeout=10)
        assert first.closed and all(not live(item) for item in children[0][1])
        assert all(live(item) for item in children[1][1])
        with pytest.raises(RuntimeError,match="closed"):
            first.spawn([sys.executable,"-c","pass"],env=os.environ.copy())
        first.close(timeout=10)
    finally:
        first.close(timeout=10)
        second.close(timeout=10)
        for child,identities in children:
            child.close()
            cleanup(identities)


def test_failed_spawn_does_not_run_without_its_job(tmp_path):
    from src.runtime.windows_process_scope import WindowsProcessScope
    scope=WindowsProcessScope()
    try:
        with pytest.raises(OSError):
            scope.spawn([str(tmp_path/"missing-executable.exe")],env=os.environ.copy())
        assert scope.active_processes()==0
    finally:
        scope.close(timeout=10)


def test_scope_preserves_unicode_arguments_environment_and_both_pipes(tmp_path):
    from src.runtime.windows_process_scope import WindowsProcessScope
    scope=WindowsProcessScope()
    child=None
    error_path=tmp_path/"stderr.bin"
    expected='中文 "quoted" path \\ tail'
    try:
        with error_path.open('wb') as error:
            child=scope.spawn([sys.executable,'-c',
                'import os,sys,json; print(json.dumps([sys.argv[1],os.environ["QA_SCOPE_VALUE"],sys.stdin.buffer.read(4).decode()])); sys.stderr.write("scope-error")',
                expected],env={**os.environ,'QA_SCOPE_VALUE':expected},stderr_fd=error.fileno())
            child.stdin.write(b'ping')
            child.stdin.close()
            assert json.loads(child.stdout.readline())==[expected,expected,'ping']
            assert child.wait()==0
        assert error_path.read_bytes()==b'scope-error'
    finally:
        scope.close(timeout=10)
        if child is not None: child.close()


def test_child_cannot_break_away_from_original_job():
    from src.runtime.windows_process_scope import WindowsProcessScope
    scope=WindowsProcessScope()
    child=None
    code="""import subprocess,sys
try:
 p=subprocess.Popen([sys.executable,'-c','pass'],creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB|subprocess.CREATE_NO_WINDOW)
 print('escaped',p.pid,flush=True)
except OSError as e:
 print('rejected',e.winerror,flush=True)
"""
    try:
        child=scope.spawn([sys.executable,'-c',code],env=os.environ.copy())
        assert child.stdout.readline().strip()==b'rejected 5'
        assert child.wait()==0
    finally:
        scope.close(timeout=10)
        if child is not None: child.close()


def test_disappeared_job_member_uses_installed_pywin32_error_contract(monkeypatch):
    import pywintypes
    import win32api
    from src.runtime.windows_process_scope import WindowsProcessScope
    scope=WindowsProcessScope()
    child=scope.spawn([sys.executable,"-c","import time; time.sleep(60)"],env=os.environ.copy())
    original=win32api.OpenProcess
    try:
        def disappeared(access,inherit,pid):
            raise pywintypes.error(87,"OpenProcess","The parameter is incorrect.")
        with monkeypatch.context() as patch:
            patch.setattr(win32api,"OpenProcess",disappeared)
            assert scope._member_handles()==[]
    finally:
        scope.close()
        child.close()


def test_partial_pipe_adoption_failure_closes_transferred_stream(monkeypatch):
    from src.runtime.windows_process_scope import WindowsProcessScope
    scope=WindowsProcessScope()
    original=os.fdopen
    adopted=[]
    def fail_second(fd,*args,**kwargs):
        if adopted:
            raise OSError("controlled stdout adoption failure")
        stream=original(fd,*args,**kwargs)
        adopted.append(stream)
        return stream
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os,"fdopen",fail_second)
            with pytest.raises(OSError,match="stdout adoption"):
                scope.spawn([sys.executable,"-c","import time; time.sleep(60)"],env=os.environ.copy())
        assert adopted and all(stream.closed for stream in adopted)
        scope.close()
        assert scope.closed
    finally:
        scope.close()
        for stream in adopted: stream.close()


def test_initial_job_query_failure_releases_native_handle(monkeypatch):
    import win32job
    import pywintypes
    from src.runtime.windows_process_scope import WindowsProcessScope
    handles=[]
    original=pywintypes.HANDLE
    def capture(handle):
        wrapped=original(handle)
        handles.append(wrapped)
        return wrapped
    def fail(*args): raise RuntimeError("controlled initial Job query failure")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(pywintypes,"HANDLE",capture)
            patch.setattr(win32job,"QueryInformationJobObject",fail)
            with pytest.raises(RuntimeError,match="initial Job query"):
                WindowsProcessScope()
        assert handles and all(int(handle)==0 for handle in handles)
    finally:
        for handle in handles: handle.Close()
