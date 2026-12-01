"""Exercise the relocated release adapter at its MCP, Host-service and vendor boundaries."""

from contextlib import closing, contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import tomllib
import uuid

REPOSITORY = Path(__file__).resolve().parents[1]
HOST_SMOKE_CASE = REPOSITORY / "Tests/Fixtures/HostSmoke.json"
sys.path.insert(0, str(REPOSITORY / "scripts"))
from mcp_client import MCPClient, require


def check_protocol_description(host, scenario):
    call = scenario["call"]
    actual = host(call["tool"], call["arguments"])
    expected = scenario["expected"]["structuredContent"]["result"]["structuredContent"]
    for key, value in expected.items():
        if key == "request_schema":
            require(value.items() <= actual[key].items(), actual[key])
        else:
            require(actual[key] == value, {key: actual[key]})


class PackagedAdapter:
    def __init__(self, root, executable, contract):
        self.root, self.executable, self.contract = root, executable, contract
        self.workspace = self.root / "workspace"
        home = self.root / "home"
        self.vendor_home = home / ".codex"
        self.state = self.root / "state"
        for directory in (self.workspace, self.vendor_home, self.state):
            directory.mkdir(parents=True, mode=0o700)
        self.environment = {"HOME": str(home), "PATH": "/usr/bin:/bin", "XDG_STATE_HOME": str(self.state)}
        vendor = self.root / "vendor"
        vendor.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, __file__]) + ' "$@"\n')
        vendor.chmod(0o700)
        self.config = self.root / "adapter.json"
        self.config.write_text(json.dumps({
            "enabled": True, "app_server_enabled": True, "exec_enabled": False, "executable": str(vendor),
        }))
        self.generation = 0

    @contextmanager
    def connect(self, *, alternate=False):
        principal = "package-codex-alternate" if alternate else "package-codex-fixture"
        owner = {"project_id": "primary", "profile_id": "acceptance", "caller": "local-mcp",
                 "principal_id": principal}
        host_context = {
            "formatVersion": 1, "hostServiceContract": self.contract, "runtimeID": str(uuid.uuid4()),
            "caller": owner["caller"], "profileID": owner["profile_id"], "principalID": principal,
            "project": {"id": owner["project_id"], "rootPath": str(self.workspace)},
        }
        self.generation += 1
        stem = self.root / f"adapter-{self.generation}"
        errors = []
        expected_inventory = []

        def host_service(stream):
            try:
                for line in stream:
                    request = json.loads(line)
                    method = request["method"]
                    params = request.get("params", {})
                    if method == "notifications/initialized":
                        continue
                    if method == "initialize":
                        result = {
                            "protocolVersion": params["protocolVersion"],
                            "serverInfo": {"name": "fixture-host-service", "version": "1"},
                            "capabilities": {"tools": {}, "experimental": {
                                "io.github.computer-mcp/host-service-contract": self.contract,
                            }},
                        }
                    else:
                        require(method == "tools/call", request)
                        arguments = params["arguments"]
                        if params["name"] == "host.diagnostics.snapshot":
                            require(arguments["limit"] > 0, request)
                            value = {"owner": owner, "recent_tool_audits": []}
                        else:
                            require(params["name"] == "host.projects.worktree_list"
                                    and uuid.UUID(arguments["invocation_id"]) == expected_inventory.pop(0), request)
                            value = {"worktrees": []}
                        result = {"content": [], "structuredContent": {"result": value}, "isError": False}
                    response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
                    stream.write(json.dumps(response).encode() + b"\n")
                    stream.flush()
            except Exception as error:
                errors.append(error)

        peer, inherited = socket.socketpair()
        with peer, inherited, stem.with_suffix(".log").open("w+") as stderr, \
                stem.with_suffix(".jsonl").open("w") as evidence:
            fd = inherited.fileno()
            require(3 <= fd <= 9, "Fixture requires a Host descriptor between 3 and 9")
            environment = self.environment | {"COMPUTER_MCP_HOST_CONTEXT": json.dumps(host_context),
                                             "COMPUTER_MCP_HOST_FD": str(fd)}
            with subprocess.Popen(
                [str(self.executable), "--config", str(self.config)], cwd=self.workspace, env=environment,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True, pass_fds=(fd,),
            ) as process:
                inherited.close()
                with peer.makefile("rwb") as stream:
                    worker = threading.Thread(target=host_service, args=(stream,), daemon=True)
                    worker.start()
                    client = MCPClient(process, evidence, 10)
                    try:
                        catalog = client.initialize()

                        def call(name, arguments=None, *, invocation=False):
                            require(name in catalog, f"Packaged adapter did not advertise {name}")
                            params = {"name": name, "arguments": arguments or {}}
                            if invocation:
                                identifier = uuid.uuid4()
                                expected_inventory.append(identifier)
                                params["_meta"] = {"io.github.computer-mcp/host-invocation": str(identifier)}
                            result = client.send("tools/call", params)
                            require(not result.get("isError"), result)
                            structured = result["structuredContent"]
                            return structured if name.startswith("codex.protocol.") else structured["result"]

                        yield call
                    finally:
                        process.stdin.close()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                            raise
                        finally:
                            try:
                                peer.shutdown(socket.SHUT_RDWR)
                            except OSError as error:
                                if error.errno != errno.ENOTCONN:
                                    raise
                            worker.join(timeout=2)
                            client.reader.join(timeout=2)
                stderr.seek(0)
                require(process.returncode == 0, stderr.read())
                require(not worker.is_alive() and isinstance(client.failure, EOFError), "Missing MCP EOF")
                require(not errors and not expected_inventory, (errors, expected_inventory))


def vendor_peer():
    home = Path(os.environ["CODEX_HOME"])
    receipt = {"pid": os.getpid(), "workspace": os.getcwd(),
               "host_context": "COMPUTER_MCP_HOST_CONTEXT" in os.environ,
               "host_descriptor": "COMPUTER_MCP_HOST_FD" in os.environ}
    (home / "vendor.json").write_text(json.dumps(receipt))
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        if request["method"] == "initialize":
            result = {"codexHome": str(home), "platformFamily": "unix", "platformOs": "macos",
                      "userAgent": "packaged-codex-fixture"}
        else:
            require(request["method"] == "thread/loaded/list", request)
            result = {"data": ["packaged-vendor-thread"], "nextCursor": None}
        print(json.dumps({"id": request["id"], "result": result}), flush=True)


def domain_rows(*paths, exclude=()):
    rows = {}
    for path in paths:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as database:
            tables = database.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name"
            ).fetchall()
            rows[path] = {
                table: database.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                for (table,) in tables if table not in exclude and table != "grdb_migrations"
            }
    return rows


def cold_catalog_and_reads(adapter, smoke_case):
    primary, alternate = "package-codex-fixture", "package-codex-alternate"
    state = adapter.state / "codex-adapter"

    def subjects():
        return set(state.glob("subjects/*/codex.sqlite"))

    with adapter.connect() as host:
        require(host("codex.diagnostics.snapshot")["scope"]["principal_id"] == primary,
                "The adapter did not use the bound caller")
        lease = host("codex.worktree.leases.acquire", {"agent_id": "cold-fixture-owner"})
    own, = subjects()
    with adapter.connect(alternate=True) as host:
        require(host("codex.diagnostics.snapshot")["scope"]["principal_id"] == alternate,
                "The adapter did not use the alternate caller")
        host("codex.worktree.leases.acquire", {"agent_id": "cold-fixture-owner"})
    foreign, = subjects() - {own}

    # Seed records from persisted state layouts that predate the current migration.
    legacy = state / "codex.sqlite"
    shutil.copy2(foreign, legacy)
    index = state / "thread-owners.sqlite"
    paths = [own, foreign, legacy, index, *sorted((state / "worktree-leases").glob("*.sqlite"))]
    require(len(paths) == 6, paths)
    created_at = "2026-01-01 00:00:00.000"
    expires_at = "2099-01-01 00:00:00.000"
    for path, principal, records in (
        (own, primary, {"orphan": "absent-runtime", "live": "fixture-live-runtime"}),
        (foreign, alternate, {"foreign-canary": "foreign-runtime"}),
        (legacy, None, {"unbound-canary": "unbound-runtime"}),
    ):
        owner = {"workspace_id": "primary", "profile_id": "acceptance", "principal_id": principal}
        with closing(sqlite3.connect(path)) as database, database:
            for approval_id, runtime_id in records.items():
                database.execute("""
                    INSERT INTO codexApprovals (
                      id, upstreamRequestID, kind, risk, state, workspaceID, workspacePath,
                      runtimeID, correlationID, detailsJSON, proposedActionJSON, createdAt,
                      expiresAt, ownerJSON
                    ) VALUES (?, 'n:42', 'file_change', 'workspace-write', 'pending', 'primary',
                              ?, ?, 'fixture-approval', '{}', '{}', ?, ?, ?)
                    """, (approval_id, str(adapter.workspace), runtime_id, created_at,
                          expires_at, json.dumps(owner)))
            if path == own:
                live = {"id": records["live"], "owner": owner, "workspacePath": str(adapter.workspace),
                        "state": "running", "createdAt": 0, "updatedAt": 0,
                        "process": {"state": "running", "process_id": os.getpid(),
                                    "parent_process_id": os.getppid(), "termination_escalated": False}}
                database.execute("INSERT INTO codexRuntimeLeases VALUES (?, 'primary', 'running', ?, ?)",
                                 (live["id"], created_at, json.dumps(live)))
                database.execute(
                    "INSERT INTO codexThreadOwnership (threadID, workspaceID, workspacePath, runtimeID, "
                    "state, createdAt, updatedAt, ownerJSON) VALUES (?, 'primary', ?, ?, 'loaded', ?, ?, ?)",
                    ("fixture-owned-thread", str(adapter.workspace), live["id"],
                     created_at, created_at, json.dumps(owner)))
                history = {"id": "history-fixture", "state": "active", "principal_id": primary,
                           "profile_id": "acceptance"}
                database.execute("INSERT INTO codexManagedWorktrees VALUES (?, 'primary', ?, 'active', ?, ?)",
                                 (history["id"], "history-project", created_at, json.dumps(history)))
                database.execute("DELETE FROM grdb_migrations WHERE identifier = 'codex-projects-v1-history'")
    with closing(sqlite3.connect(index)) as database, database:
        database.execute("INSERT INTO threadOwners VALUES (?, ?, ?)",
                         (hashlib.sha256(json.dumps([str(adapter.vendor_home)]).encode()).hexdigest(),
                          "fixture-owned-thread", own.parent.name))

    before = domain_rows(*paths, exclude=("codexManagedWorktrees",))
    history_rows = domain_rows(own, foreign, legacy)
    prior_history = history_rows[own]["codexManagedWorktrees"]
    for _ in range(2):
        with adapter.connect() as host:
            for prefix in ("codex.protocol", "codex.app"):
                host(prefix + ".methods.list")
            check_protocol_description(host, smoke_case)
            host("codex.app.methods.describe", smoke_case["call"]["arguments"])
            snapshot = host("codex.diagnostics.snapshot")
            require(snapshot["host_diagnostics_available"] and snapshot["state_storage"]["unbound_history_available"],
                    snapshot)
            require({row["id"] for row in snapshot["pending_approvals"]} == {"orphan", "live"}, snapshot)
            require(snapshot["unmanaged_history"] == [history | {"state": "unmanaged", "previous_state": "active"}],
                    snapshot["unmanaged_history"])
            require(host("codex.worktree.managed.list", invocation=True)["unmanaged_history"] == snapshot["unmanaged_history"],
                    "Worktree inventory did not retain migrated history")
            require(host("codex.worktree.leases.read", {"lease_id": lease["id"]}) == lease, lease)
            host("codex.worktree.leases.cleanup.preview")
        require(domain_rows(*paths, exclude=("codexManagedWorktrees",)) == before,
                "Cold catalog, read or disconnect changed domain rows")
        migrated = domain_rows(*paths)[own]["codexManagedWorktrees"]
        require(migrated[0][:5] == (*prior_history[0][:3], "unmanaged", prior_history[0][4]), migrated)
        require(json.loads(migrated[0][5]) == snapshot["unmanaged_history"][0], migrated)
        prior_history = migrated
        require(domain_rows(foreign, legacy) == {path: history_rows[path] for path in (foreign, legacy)},
                "Cold history migration changed an unrelated partition")
        require(not (adapter.vendor_home / "vendor.json").exists(), "Cold observation started the peer")

    with adapter.connect() as host:
        result = host("codex.app.approvals.list")
        require({row["id"]: row["state"] for row in result["approvals"]} ==
                {"orphan": "interrupted", "live": "pending"}, result)
    after = domain_rows(*paths, exclude=("codexManagedWorktrees",))
    require({path: after[path] for path in paths if path != own} ==
            {path: before[path] for path in paths if path != own}, "Recovery changed a separate partition")
    require({table: rows for table, rows in after[own].items() if table != "codexApprovals"} ==
            {table: rows for table, rows in before[own].items() if table != "codexApprovals"},
            "Recovery changed unrelated records")
    live_before, = [row for row in before[own]["codexApprovals"] if row[0] == "live"]
    live_after, = [row for row in after[own]["codexApprovals"] if row[0] == "live"]
    require(live_after == live_before, "Recovery changed the live approval")
    require(not (adapter.vendor_home / "vendor.json").exists(), "Approval recovery started the peer")
    print("Packaged adapter preserved cold state and recovered only the orphan approval.")



def check_adapter(adapter, smoke_case):
    cold_catalog_and_reads(adapter, smoke_case)
    with adapter.connect() as call:
        loaded = call("codex.app.thread.loaded.list")
        require(loaded["data"] == ["packaged-vendor-thread"], loaded)
        vendor = json.loads((adapter.vendor_home / "vendor.json").read_text())
        require(vendor["workspace"] == str(adapter.workspace)
                and not vendor["host_context"] and not vendor["host_descriptor"], vendor)
    try:
        os.kill(vendor["pid"], 0)
    except ProcessLookupError:
        print("Packaged adapter bound and reaped its private vendor.")
    else:
        raise AssertionError("The vendor process survived adapter EOF")


def check_archive(output):
    root = output / "adapter-contract"
    root.mkdir(mode=0o700)
    receipt_path = output / "receipt.json"
    receipt = json.loads(receipt_path.read_text())
    require(receipt["configuration"] == "release", "Packaged tests require the release build")
    package = root / "relocated"
    subprocess.run([
        sys.executable, str(REPOSITORY / "scripts/check-package.py"),
        "--archive", str(output / receipt["archive"]), "--receipt", str(receipt_path),
        "--destination", str(package),
    ], check=True, timeout=30)
    manifest = tomllib.loads((package / "computer-mcp-plugin.toml").read_text())
    smoke_case = json.loads(HOST_SMOKE_CASE.read_text(encoding="utf-8"))
    contribution, = [item for item in manifest["mcp"] if item["id"] == smoke_case["call"]["component"]]
    require(contribution["transport"] == "stdio", contribution)
    executable = package / contribution["executable"]["platform_paths"]["macos"]
    check_adapter(PackagedAdapter(root, executable, contribution["host_service_contract"]), smoke_case)


if __name__ == "__main__":
    if sys.argv[1] == "app-server":
        vendor_peer()
    else:
        check_archive(Path(sys.argv[1]).resolve())
