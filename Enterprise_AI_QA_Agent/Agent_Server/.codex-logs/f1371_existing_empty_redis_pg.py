"""Temporary isolated PG19 validation inside the existing authorized container."""
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
PG = "/usr/lib/postgresql/19/bin/"
WORK = "/tmp/aiqa-v4-step1155-" + uuid.uuid4().hex
BRIDGE = r'''
import os, socket, sys, threading
conn = socket.create_connection(("127.0.0.1", 55440), timeout=10)
conn.settimeout(None)
def upstream():
    try:
        while True:
            data = os.read(sys.stdin.fileno(), 65536)
            if not data:
                break
            conn.sendall(data)
    finally:
        conn.shutdown(socket.SHUT_WR)
threading.Thread(target=upstream, daemon=True).start()
try:
    while True:
        data = conn.recv(65536)
        if not data:
            break
        view = memoryview(data)
        while view:
            view = view[os.write(sys.stdout.fileno(), view):]
finally:
    conn.close()
'''


def docker(*args):
    result = subprocess.run(["docker", "exec", "bigdata-major", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if result.stdout:
        print(result.stdout, end="", flush=True)
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr, flush=True)
    result.check_returncode()
    return result


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with open(ROOT / ".codex-logs/c1155-relay-errors.log", "ab") as errors:
            proc = subprocess.Popen(["docker", "exec", "-i", "bigdata-major",
                "python3", "-u", "-c", BRIDGE], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=errors, bufsize=0)

            def upstream():
                try:
                    while data := self.request.recv(65536):
                        view = memoryview(data)
                        while view:
                            view = view[proc.stdin.write(view):]
                except OSError as exc:
                    print(f"relay_upstream: {type(exc).__name__}", file=sys.stderr)
                finally:
                    proc.stdin.close()

            thread = threading.Thread(target=upstream, daemon=True)
            thread.start()
            try:
                while data := proc.stdout.read(65536):
                    self.request.sendall(data)
            finally:
                self.request.shutdown(socket.SHUT_RDWR)
                thread.join(timeout=5)
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=5)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    # Bind first: never adopt an unrelated pre-existing relay.
    server = Server(("127.0.0.1", 55439), Relay)
    started = False
    serving = False
    try:
        docker("python3", "-c", "import os,pwd; p=" + repr(WORK)
            + ";os.mkdir(p);u=pwd.getpwnam('postgres');os.chown(p,u.pw_uid,u.pw_gid)")
        docker("runuser", "-u", "postgres", "--", PG + "initdb",
            "-D", WORK + "/data", "--auth-local=trust", "--auth-host=trust",
            "--no-locale", "--encoding=UTF8")
        docker("runuser", "-u", "postgres", "--", PG + "pg_ctl",
            "-D", WORK + "/data", "-l", WORK + "/postgres.log", "-w", "start",
            "-o", "-p 55440 -h 127.0.0.1 -k " + WORK
                + " -c shared_buffers=32MB -c max_connections=50")
        started = True
        docker("runuser", "-u", "postgres", "--", PG + "createdb",
            "-h", "127.0.0.1", "-p", "55440", "qa_agent_c1155")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        serving = True
        import psycopg
        with psycopg.connect(host="127.0.0.1", port=55439, user="postgres",
                dbname="qa_agent_c1155", connect_timeout=10) as conn:
            print("relay idle preflight: pg_sleep(12)", flush=True)
            conn.execute("SELECT pg_sleep(12)")
            database, version = conn.execute(
                "SELECT current_database(),current_setting('server_version_num')").fetchone()
            assert database == "qa_agent_c1155" and version.startswith("19")
            print("relay idle preflight passed; independent PG19 confirmed", flush=True)
        env = os.environ.copy()
        env.update(DATABASE__POSTGRES_HOST="127.0.0.1", DATABASE__POSTGRES_PORT="55439",
            DATABASE__POSTGRES_DATABASE="qa_agent_c1155", DATABASE__POSTGRES_USER="postgres",
            DATABASE__POSTGRES_PASSWORD=uuid.uuid4().hex, DATABASE__REDIS_URL="redis://127.0.0.1:6379/" + os.environ.get("QA_EXISTING_EMPTY_REDIS_DATABASE", "1"),
            RUN_LIVE_POSTGRES_TESTS="1", RUN_LIVE_REDIS_TESTS="1", QA_USE_EXISTING_REDIS="1", QA_USE_EXISTING_REDIS_EMPTY_DB="1", QA_ISOLATED_REDIS_DATABASE=os.environ.get("QA_EXISTING_EMPTY_REDIS_DATABASE", "1"), QA_ISOLATED_REDIS_HOST_PORT="6379", QA_ISOLATED_RUNTIME_REDIS_URL="redis://127.0.0.1:6379/" + os.environ.get("QA_EXISTING_EMPTY_REDIS_DATABASE", "1"),
            PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        subprocess.run([sys.executable, "-c",
            "import asyncio; from src.core.config import get_settings; "
            "from src.application.projects.project_store import PostgresProjectStore; "
            "asyncio.run(PostgresProjectStore(get_settings()).initialize())"],
            cwd=ROOT, env=env, check=True)
        return subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest",
            *sys.argv[1:]], cwd=ROOT, env=env).returncode
    finally:
        if serving:
            server.shutdown()
        if started:
            docker("runuser", "-u", "postgres", "--", PG + "pg_ctl",
                "-D", WORK + "/data", "-m", "fast", "-w", "stop")
            docker("cat", WORK + "/postgres.log")
        server.server_close()
        print("Temporary PG stopped; data retained at " + WORK, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())


