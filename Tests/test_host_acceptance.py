"""Argument and evidence validation for the public-host runtime acceptance driver."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check-host.py"
sys.path.insert(0, str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location("host_acceptance", SCRIPT)
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


class RegisteredHostManifestTests(unittest.TestCase):
    def test_selects_sdk_from_host_lock_and_preserves_fixture_target(self):
        for identity, settings in (
            ("swift-sdk", "[]"),
            ("swift-mcp-sdk", '[.define("MCP_SERVER_WAIT_UNTIL_FINISHED")]'),
        ):
            with self.subTest(identity=identity):
                lock = json.dumps({"version": 3, "pins": [
                    {"identity": "other-dependency", "kind": "remoteSourceControl"},
                    {"identity": identity, "kind": "remoteSourceControl",
                     "location": "https://example.invalid/sdk", "state": {"revision": "a" * 40}},
                ]}).encode()
                self.assertEqual(acceptance.registered_host_manifest(lock), f'''
package.targets.append(.executableTarget(
  name: "CodexRegisteredHost",
  dependencies: [
    "ComputerMCPConfiguration", "ComputerMCPCore", "ComputerMCPGateway", "ComputerMCPMacOS",
    "ComputerMCPPermissions", "ComputerMCPPlatform", "ComputerMCPPlugins", "ComputerMCPTransport",
    "computer-mcp-execution-bootstrap",
    .product(name: "MCP", package: "{identity}"),
  ],
  path: "Tests/CodexRegisteredHost",
  swiftSettings: {settings}
))
''')

    def test_rejects_missing_malformed_duplicate_and_ambiguous_locks(self):
        cases = (
            (b'', ValueError, "not valid JSON"),
            (b'\xff', ValueError, "not valid JSON"),
            (b'{"pins":', ValueError, "not valid JSON"),
            (b'[]', AssertionError, "pins array"),
            (b'{}', AssertionError, "pins array"),
            (b'{"pins": {}}', AssertionError, "pins array"),
            (b'{"pins": []}', AssertionError, "no supported MCP SDK pin"),
            (b'{"pins": [{"identity": "other"}]}', AssertionError, "no supported MCP SDK pin"),
            (b'{"pins": [null]}', AssertionError, "without a valid identity"),
            (b'{"pins": [{}]}', AssertionError, "without a valid identity"),
            (b'{"pins": [{"identity": 1}]}', AssertionError, "without a valid identity"),
            (b'{"pins": [{"identity": ""}]}', AssertionError, "without a valid identity"),
            (b'{"pins": [{"identity": " swift-sdk"}]}', AssertionError, "without a valid identity"),
            (b'{"pins": [{"identity": "swift-sdk"}, {"identity": "swift-sdk"}]}',
             AssertionError, "duplicate pin identity"),
            (b'{"pins": [{"identity": "other"}, {"identity": "other"}]}',
             AssertionError, "duplicate pin identity"),
            (b'{"pins": [{"identity": "swift-sdk"}, {"identity": "swift-mcp-sdk"}]}',
             AssertionError, "has both swift-sdk and swift-mcp-sdk"),
            (b'{"pins": [], "pins": []}', AssertionError, "duplicate JSON object keys"),
            (b'{"pins": [{"identity": "swift-sdk", "state": {"revision": "a", "revision": "b"}}]}',
             AssertionError, "duplicate JSON object keys"),
        )
        for lock, error, message in cases:
            with self.subTest(lock=lock), self.assertRaisesRegex(error, message):
                acceptance.registered_host_manifest(lock)


class HostAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.executable = self.root / "executable with spaces"
        self.executable.write_text("#!/bin/sh\nexit 99\n")
        self.executable.chmod(0o700)
        self.arguments = ["--host", str(self.executable), "--adapter", str(self.executable),
                          "--codex", str(self.executable), "--output-directory", str(self.root / "output")]

    def invalid(self, arguments):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            acceptance.parse_arguments(arguments)
        self.assertEqual(error.exception.code, 2)
        self.assertFalse((self.root / "output").exists(), "Parsing must not create runtime state")

    def selection_fixture(self, project_count=1):
        options = acceptance.parse_arguments(self.container_arguments("a" * 40))
        options.output_directory = Path(tempfile.mkdtemp(dir=self.root)) / "scenario"
        return acceptance.Fixture(options, project_count=project_count)

    @staticmethod
    def selection_response(indirect, catalog=None, project="primary"):
        catalog = {"isError": False, "structuredContent": {"methods": ["fixture"]}} if catalog is None else catalog
        content = {"gateway_execution": {"project_id": project}}
        if indirect:
            content["result"] = catalog
        else:
            content.update(catalog.get("structuredContent", {}))
        return {"isError": catalog.get("isError", False) if not indirect else False,
                "structuredContent": content}

    def exercise_selection(self, fixture, responses):
        hosts = []

        def make_host(owner, indirect, **kwargs):
            host = Mock()
            host.dispatch.return_value = responses[indirect]
            hosts.append((indirect, host))
            return host

        with patch.object(acceptance, "Host", side_effect=make_host), contextlib.redirect_stdout(io.StringIO()):
            fixture.project_selection()
        for indirect, host in hosts:
            host.dispatch.assert_called_once_with("codex.protocol.methods.list", select_project=False)
            host.close.assert_called_once_with()

    def test_project_selection_success_and_no_project_refusal(self):
        fixture = self.selection_fixture()
        self.exercise_selection(fixture, {route: self.selection_response(route) for route in (False, True)})
        self.assertIn("catalog-single-project-inferred", fixture.steps)
        fixture = self.selection_fixture(project_count=0)
        self.exercise_selection(fixture, {
            False: {"isError": True, "structuredContent": {"error": {"code": "gateway.tool_unknown"}}},
            True: {"isError": True, "structuredContent": {"error": {"code": "policy.project_required"}}},
        })
        self.assertIn("catalog-no-project-refused", fixture.steps)

    def test_project_selection_diagnoses_invalid_catalogs_without_disclosing_values(self):
        secret = "PRIVATE-RESPONSE-VALUE"
        good = {route: self.selection_response(route) for route in (False, True)}
        cases = []
        for indirect in (False, True):
            route, layer = ("forwarded", "inner") if indirect else ("direct", "outer")
            for content, reason in (({}, "missing"), ({"methods": []}, "empty"),
                                    ({"methods": secret}, "malformed")):
                cases.append((indirect, self.selection_response(indirect, {"structuredContent": content}),
                              (route, layer, "methods", reason)))
            cases.append((indirect, self.selection_response(indirect, project=secret),
                          (route, "outer", "project")))
            for error in ({"isError": True}, {"structuredContent": {"error": {
                    "code": "permission.invalid_authorization", "call_dispatched": False, "message": secret}}}):
                catalog = {"isError": error.get("isError", False), "structuredContent": {
                    "methods": ["fixture"], **error.get("structuredContent", {})}}
                cases.append((indirect, self.selection_response(indirect, catalog), (route, layer, "error")))
        cases.append((True, {"isError": True, "structuredContent": {"error": {
            "code": "permission.invalid_authorization", "call_dispatched": False, "message": secret}}},
            ("forwarded", "outer", "error", "permission.invalid_authorization", "false")))
        cases.append((True, {"isError": False, "structuredContent": {
            "gateway_execution": {"project_id": "primary"}}}, ("forwarded", "outer")))
        cases.append((True, {"isError": False, "structuredContent": {
            "gateway_execution": {"project_id": "primary"}, "result": good[False],
            "error": {"code": "permission.invalid_authorization", "message": secret}}},
            ("forwarded", "outer", "error")))
        for indirect, response, keywords in cases:
            with self.subTest(route=indirect, keywords=keywords):
                fixture = self.selection_fixture()
                responses = dict(good)
                responses[indirect] = response
                with self.assertRaises((AssertionError, RuntimeError, KeyError, TypeError)) as failure:
                    self.exercise_selection(fixture, responses)
                detail = str(failure.exception).lower()
                for keyword in keywords:
                    self.assertIn(keyword, detail)
                self.assertNotIn(secret.lower(), detail)

    def test_project_selection_does_not_echo_unrecognized_error_fields(self):
        secret = "PRIVATE-UNKNOWN-CODE"
        response = {"isError": True, "structuredContent": {"error": {
            "code": secret, "call_dispatched": secret, "message": secret},
            "gateway_execution": {"project_id": secret}}}
        fixture = self.selection_fixture()
        with self.assertRaises((AssertionError, RuntimeError, KeyError, TypeError)) as failure:
            self.exercise_selection(fixture, {False: response})
        self.assertNotIn(secret, str(failure.exception))

    def test_project_selection_sanitizes_dispatch_exception_and_traceback(self):
        secret = "PRIVATE-JSON-RPC-VALUE"
        host_type = acceptance.Host
        for indirect in (False, True):
            for code in (-32603, secret):
                with self.subTest(indirect=indirect, code=code):
                    fixture = self.selection_fixture()

                    def host_for_route(owner, indirect, **kwargs):
                        host = object.__new__(host_type)
                        host.fixture, host.indirect, host.workspace = owner, indirect, "primary"
                        client = object.__new__(acceptance.MCPClient)
                        client.process = SimpleNamespace(stdin=io.StringIO())
                        client.evidence, client.timeout, client.sequence = io.StringIO(), 1, 0
                        client.queue, client.failure = queue.Queue(), None
                        response = ({"jsonrpc": "2.0", "id": 1, "error": {
                            "code": code, "message": secret, "data": {"token": secret}}}
                            if indirect == target else
                            {"jsonrpc": "2.0", "id": 1, "result": self.selection_response(indirect)})
                        client.queue.put(response)
                        host.client = client
                        host.close = Mock()
                        return host

                    target = indirect
                    with patch.object(acceptance, "Host", side_effect=host_for_route):
                        try:
                            fixture.project_selection()
                        except AssertionError as error:
                            detail = str(error).lower()
                            rendered = "".join(traceback.format_exception(error))
                        else:
                            self.fail("JSON-RPC error was accepted")
                    self.assertIn("forwarded" if indirect else "direct", detail)
                    self.assertIn("outer", detail)
                    self.assertIn("dispatch", detail)
                    self.assertIn("json-rpc", detail)
                    if code == -32603:
                        self.assertIn(str(code), detail)
                    self.assertNotIn(secret, rendered)

        fixture = self.selection_fixture()
        host = Mock()
        host.dispatch.side_effect = AssertionError(secret)
        with patch.object(acceptance, "Host", return_value=host):
            try:
                fixture.project_selection()
            except AssertionError as error:
                self.assertIn("dispatch", str(error).lower())
                self.assertNotIn(secret, "".join(traceback.format_exception(error)))
            else:
                self.fail("dispatch exception was accepted")

    def test_project_selection_failure_reaches_report_without_response_secrets(self):
        fixture = self.selection_fixture()
        secret = "PRIVATE-REPORT-VALUE"
        response = {"isError": True, "structuredContent": {"error": {
            "code": "permission.invalid_authorization", "call_dispatched": False, "message": secret}}}
        host = Mock()
        host.dispatch.return_value = response
        with patch.object(acceptance, "Fixture", return_value=fixture), \
                patch.object(fixture, "setup"), patch.object(fixture, "cleanup", return_value=[]), \
                patch.object(fixture, "registered_container", side_effect=fixture.project_selection), \
                patch.object(acceptance, "Host", return_value=host), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(acceptance.run(fixture.options), 1)
        report = json.loads((fixture.root / "report.json").read_text())
        self.assertIn("direct", report["failure"].lower())
        self.assertIn("outer", report["failure"].lower())
        self.assertIn("permission.invalid_authorization", report["failure"])
        self.assertNotIn(secret, json.dumps(report))
        self.assertNotIn(secret, output.getvalue())

    def test_fixture_arguments_do_not_launch_or_create_state(self):
        parsed = acceptance.parse_arguments(self.arguments + ["--mode", "fixture"])
        self.assertEqual(parsed.host, self.executable)
        self.assertEqual(parsed.mode, "fixture")
        self.assertFalse(parsed.output_directory.exists())

    def test_source_mode_uses_a_built_adapter_and_fixture_without_archive_or_vendor(self):
        built = self.arguments[:4] + self.arguments[6:]
        parsed = acceptance.parse_arguments(built + ["--mode", "source"])
        self.assertEqual((parsed.host, parsed.adapter), (self.executable, self.executable))
        self.assertIsNone(parsed.codex)
        self.assertFalse(parsed.output_directory.exists())
        self.invalid(self.arguments + ["--mode", "source"])
        self.invalid(built + ["--mode", "source", "--archive", str(self.executable)])

    def container_arguments(self, revision):
        return ["--mode", "container", "--host-source", str(self.root),
                "--plugin-revision", revision, "--archive", str(self.executable),
                "--receipt", str(self.executable), "--output-directory", str(self.root / "output")]

    def test_container_mode_requires_pinned_source_and_release_archive(self):
        arguments = self.container_arguments("a" * 40)
        options = acceptance.parse_arguments(arguments)
        self.assertEqual(options.host_source, self.root)
        self.assertIsNone(options.host_revision)
        self.assertIsNone(options.host)
        self.assertIsNone(options.adapter)
        self.assertIsNone(options.codex)
        self.assertFalse(options.output_directory.exists())
        self.invalid(self.arguments + ["--mode", "container"])
        self.invalid(arguments + ["--model", "unused"])
        self.invalid(arguments + ["--host", str(self.executable)])
        self.invalid(arguments[0:2] + arguments[4:])
        self.invalid(self.container_arguments("main"))
        self.invalid(self.container_arguments("a" * 39))
        self.invalid(self.container_arguments("0" * 40))

    def test_explicit_host_revision_is_container_only_and_replaces_the_default_pin(self):
        plugin = "a" * 40
        host = "b" * 40
        for invalid in ("master", "", "B" * 40, "0" * 40):
            self.invalid(self.container_arguments(plugin) + ["--host-revision", invalid])
        self.invalid(self.arguments + ["--mode", "fixture", "--host-revision", host])
        source = self.arguments[:4] + self.arguments[6:]
        self.invalid(source + ["--mode", "source", "--host-revision", host])
        options = acceptance.parse_arguments(self.container_arguments(plugin) + ["--host-revision", host])
        with patch.object(acceptance, "HOST_PIN", self.root / "absent-pin"), \
                patch.object(acceptance, "checked_revision", side_effect=[host, plugin]) as checkout:
            with self.assertRaises(json.JSONDecodeError):
                acceptance.prepare_pinned_host(options)
        self.assertEqual(checkout.call_args_list, [
            call(self.root, host, "Host"),
            call(acceptance.REPOSITORY, plugin, "Plugin"),
        ])
        self.assertFalse(options.output_directory.exists())

    def test_pin_rejects_missing_malformed_or_mismatched_source_before_build(self):
        with patch.object(acceptance, "HOST_PIN", self.root / "host.sha"), \
                patch.object(acceptance, "checked_revision") as checkout:
            options = acceptance.parse_arguments(self.container_arguments("a" * 40))
            with self.assertRaises(FileNotFoundError):
                acceptance.prepare_pinned_host(options)
            acceptance.HOST_PIN.write_text("master\n")
            with self.assertRaisesRegex(ValueError, "full 40-character"):
                acceptance.prepare_pinned_host(options)
            checkout.assert_not_called()
            acceptance.HOST_PIN.write_text("b" * 40 + "\n")
            checkout.side_effect = AssertionError("mismatched Host")
            with self.assertRaisesRegex(AssertionError, "mismatched Host"):
                acceptance.prepare_pinned_host(options)
            checkout.assert_called_once_with(self.root, "b" * 40, "Host")
            self.assertFalse(options.output_directory.exists())

    def test_host_revision_checks_actual_clean_checkout(self):
        checkout = self.root / "host"
        checkout.mkdir()

        def git(*arguments):
            return subprocess.check_output(["/usr/bin/git", "-C", str(checkout), *arguments], text=True).strip()

        git("init", "-q")
        manifest = checkout / "Package.swift"
        manifest.write_text("Host source")
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Fixture")
        revision = git("rev-parse", "HEAD")
        self.assertEqual(acceptance.checked_revision(checkout, revision, "Host"), revision)
        with self.assertRaisesRegex(AssertionError, "differs from required"):
            acceptance.checked_revision(checkout, "f" * 40, "Host")
        for dirty_file in (checkout / "untracked", manifest):
            dirty_file.write_text("Changed source")
            with self.assertRaisesRegex(AssertionError, "checkout must be clean"):
                acceptance.checked_revision(checkout, revision, "Host")
            if dirty_file != manifest:
                dirty_file.unlink()

    def test_full_requires_explicit_authentication_and_model(self):
        self.invalid(self.arguments)
        auth = self.root / "auth.json"
        auth.write_text("{}")
        self.invalid(self.arguments + ["--auth-file", str(auth)])
        self.invalid(self.arguments + ["--model", "selected-model"])
        parsed = acceptance.parse_arguments(self.arguments + ["--auth-file", str(auth), "--model", "selected-model"])
        self.assertEqual(parsed.mode, "full")
        self.invalid(self.arguments + ["--auth-file", str(auth), "--model", "  "])
        self.invalid(self.arguments + ["--auth-file", str(auth), "--model", "bad\nmodel"])
        self.invalid(self.arguments + ["--mode", "fixture", "--auth-file", str(auth)])
        self.invalid(self.arguments + ["--mode", "fixture", "--model", "unused"])

    def test_inputs_reject_relative_missing_directory_and_nonexecutable(self):
        unavailable = self.root / "unavailable"
        unavailable.write_text("not executable")
        for flag in ("--host", "--adapter", "--codex"):
            for path in ("relative", str(self.root / "missing"), str(self.root), str(unavailable)):
                with self.subTest(flag=flag, path=path):
                    self.invalid(self.arguments + ["--mode", "fixture", flag, path])
        self.invalid(self.arguments + ["--auth-file", "relative", "--model", "model"])

    def test_output_must_be_new_and_absolute_even_for_dangling_symlink(self):
        link = self.root / "link"
        link.symlink_to(self.root / "absent")
        for path in ("relative", str(self.root), str(self.executable), str(link)):
            with self.subTest(path=path):
                self.invalid(self.arguments + ["--mode", "fixture", "--output-directory", path])

    def test_timeout_is_bounded(self):
        for value in ("0", "-1", "901", "nan", "1.5"):
            self.invalid(self.arguments + ["--mode", "fixture", "--timeout-seconds", value])
        for value in (1, 900):
            parsed = acceptance.parse_arguments(self.arguments + ["--mode", "fixture", "--timeout-seconds", str(value)])
            self.assertEqual(parsed.timeout_seconds, value)

    def test_nested_tool_errors_cannot_be_success(self):
        payload = {"thread": {"id": "native"}}
        result = {"isError": False, "structuredContent": {"result": payload}}
        indirect = {"structuredContent": {"result": result}}
        self.assertEqual(acceptance.unwrap(result), payload)
        self.assertEqual(acceptance.unwrap(indirect, indirect=True), payload)
        for failure in ({"isError": True, "content": []},
                        {"structuredContent": {"result": {"isError": True}}}):
            with self.assertRaises(RuntimeError):
                acceptance.unwrap(failure, indirect="structuredContent" in failure)

    def test_registered_report_keeps_last_tool_call_before_cleanup_on_failure(self):
        project = "derived-fixture-project"
        steps = ["host-created-associated-worktree", "restarted-without-live-runtime-authority-or-reported-work"]
        failure = {"isError": True, "structuredContent": {
            "error": {"code": "gateway.execution_failed", "message": "Client disconnected"},
        }}
        cases = (
            ("codex.app.thread.loaded.list", failure, 1),
            ("mcp.tools.list", failure, 1),
            ("mcp.tools.list", {"structuredContent": {"result": []}}, 0),
        )
        for index, (tool, response, status) in enumerate(cases):
            with self.subTest(tool=tool, status=status):
                arguments = self.container_arguments("a" * 40)
                arguments[-1] = str(self.root / f"output-{index}")
                options = acceptance.parse_arguments(arguments)
                fixture = acceptance.Fixture(options)
                fixture.steps.extend(steps)
                host = object.__new__(acceptance.Host)
                host.fixture, host.indirect, host.workspace = fixture, True, project
                host.catalog = {tool: {"inputSchema": {"properties": {}}}}
                host.client = Mock(send=Mock(side_effect=[response, {}]))
                operation = host.project_catalog if tool == "mcp.tools.list" else lambda: host.call("thread.loaded.list")

                def cleanup():
                    host.dispatch("codex.diagnostics.snapshot")
                    return []

                with patch.object(acceptance, "Fixture", return_value=fixture), \
                        patch.object(fixture, "setup"), \
                        patch.object(fixture, "registered_container", side_effect=operation), \
                        patch.object(fixture, "cleanup", side_effect=cleanup), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(acceptance.run(options), status)

                report = json.loads((fixture.root / "report.json").read_text())
                self.assertEqual(fixture.last_tool_call["tool"], "codex.diagnostics.snapshot")
                self.assertEqual(report["passed"], status == 0)
                self.assertEqual(report["steps"], steps)
                if status:
                    self.assertEqual(report["failure"], json.dumps(failure, ensure_ascii=False))
                    self.assertEqual(report["last_tool_call"], {"tool": tool, "project_id": project})
                else:
                    self.assertNotIn("last_tool_call", report)

    def test_registered_cases_overlap_in_private_roots_and_report_the_failing_call(self):
        options = acceptance.parse_arguments(self.container_arguments("a" * 40))
        fixture = acceptance.Fixture(options)
        scoped_started = threading.Event()
        restart_started = threading.Event()
        calls = {
            "catalog_permissions": "catalog",
            "plugin_use_permissions": "plugin-use",
            "callbacks_disabled": "callbacks-disabled",
            "wildcard_fallback": "wildcard",
        }

        def finish(case):
            self.assertEqual(case.root.parent, fixture.root / "registered-scenarios")
            self.assertEqual(case.environment["HOME"], str(case.root))
            self.assertEqual(case.projects["primary"], case.root / "primary")
            case.steps.append(case.root.name)

        def scoped(case):
            scoped_started.set()
            self.assertTrue(restart_started.wait(5))
            case.last_tool_call = {"tool": "codex.worktree.managed.read", "project_id": "primary"}
            raise RuntimeError("observation failed")

        def restart():
            restart_started.set()
            self.assertTrue(scoped_started.wait(5))
            fixture.steps.append("restart")

        def select(case):
            self.assertEqual(case.project_count, int(case.root.name == "single-project"))
            finish(case)

        with contextlib.ExitStack() as stack:
            for check in calls:
                stack.enter_context(patch.object(acceptance.Fixture, check, finish))
            setup = stack.enter_context(patch.object(acceptance.Fixture, "setup", autospec=True))
            cleanup = stack.enter_context(patch.object(acceptance.Fixture, "cleanup", autospec=True, return_value=[]))
            stack.enter_context(patch.object(acceptance.Fixture, "scoped_worktree_permissions", scoped))
            stack.enter_context(patch.object(acceptance.Fixture, "project_selection", select))
            stack.enter_context(patch.object(fixture, "registered_restart_and_revocation", restart))
            with self.assertRaisesRegex(RuntimeError, "^scoped: observation failed$"):
                fixture.registered_container()
        expected = {*calls.values(), "single-project", "no-project", "scoped"}
        self.assertEqual({args[0].root.name for args, _ in setup.call_args_list}, expected)
        self.assertEqual({args[0].root.name for args, _ in cleanup.call_args_list}, expected)
        self.assertCountEqual(fixture.steps, (expected - {"scoped"}) | {"restart"})
        self.assertEqual(fixture.last_tool_call, {
            "tool": "codex.worktree.managed.read", "project_id": "primary",
        })

    def test_directory_errors_with_expected_cwd_stop_before_apps(self):
        fixture = acceptance.Fixture(acceptance.parse_arguments(self.arguments + ["--mode", "fixture"]))
        cwd = str(fixture.root / "primary")
        error = {"path": cwd + "/skills", "message": "Failed to synchronize managed preferences"}
        with patch.object(acceptance, "Host") as host:
            host.return_value.method.return_value = {"data": [{"cwd": cwd, "skills": [], "errors": [error]}]}
            with self.assertRaisesRegex(
                AssertionError, "skills/list.*Failed to synchronize managed preferences",
            ) as failure:
                fixture.directories()
        self.assertIn(error["path"], str(failure.exception))
        host.return_value.method.assert_called_once_with(
            "skills/list", {"cwds": [cwd], "forceReload": False}, timeout=35,
        )
        self.assertEqual(fixture.steps, [])

    def test_directory_results_without_errors_continue_to_apps(self):
        fixture = acceptance.Fixture(acceptance.parse_arguments(self.arguments + ["--mode", "fixture"]))
        cwd = str(fixture.root / "primary")
        skill = {"name": "fixture", "description": "Acceptance skill", "enabled": True,
                 "path": cwd + "/skills/fixture/SKILL.md", "scope": "user"}
        for skills in ([], [skill]):
            with self.subTest(skills=skills), patch.object(acceptance, "Host") as host, \
                    contextlib.redirect_stdout(io.StringIO()):
                host.return_value.method.side_effect = [
                    {"data": [{"cwd": cwd, "skills": skills, "errors": []}]},
                    {"data": []},
                ]
                fixture.directories()
                self.assertEqual(host.return_value.method.call_args_list, [
                    call("skills/list", {"cwds": [cwd], "forceReload": False}, timeout=35),
                    call("app/list", {"limit": 1, "forceRefetch": False}, timeout=125),
                ])
                host.return_value.processes.assert_called_once_with()
                host.return_value.close.assert_called_once_with()
        self.assertEqual(fixture.steps, ["skills-explicit-directory-and-app-list-deadlines"] * 2)

    def test_removal_observations_wait_on_the_same_bound_pending_operation(self):
        pending = {"id": "fixture", "project_id": "child", "source_project_id": "primary",
                   "operation_id": "91807494-d50c-4d89-9e0a-d17b608ecf66",
                   "state": "removing", "host_state": "reserved", "observation_error": "Temporarily unavailable"}

        def reply(payload, error=False):
            plugin = {"isError": error, "structuredContent": {"result": payload}}
            return {"isError": False, "structuredContent": {"result": plugin}}

        operation, completed = acceptance.observe_worktree_removal(reply(pending, True), "fixture", "child", None)
        self.assertIsNone(completed)
        removed = dict(pending, state="removed", host_state="completed", observation_error=None)
        self.assertEqual(acceptance.observe_worktree_removal(reply(removed), "fixture", "child", operation),
                         (operation, removed))
        for change in ({"project_id": "sibling"}, {"host_state": "recovery_required"},
                       {"operation_id": "0447fad0-a4cb-4c82-9bcd-357be8f3d37b"}):
            with self.assertRaises(AssertionError):
                acceptance.observe_worktree_removal(reply(dict(pending, **change), True), "fixture", "child", operation)
        with self.assertRaises(RuntimeError):
            acceptance.observe_worktree_removal(reply(removed, True), "fixture", "child", operation)

    def test_removal_observation_retries_only_bound_transient_failures(self):
        operation = acceptance.uuid.UUID("91807494-d50c-4d89-9e0a-d17b608ecf66")

        def reply(code="configuration.changed", project="primary", capability="mcp.tools.call",
                  message="The gateway configuration changed during preparation."):
            return {"isError": True, "structuredContent": {
                "error": {"code": code, "message": message},
                "gateway_execution": {"project_id": project, "capability_id": capability},
            }}

        host = object.__new__(acceptance.Host)
        host.fixture = SimpleNamespace()
        tool = "codex.worktree.managed.read"
        selector = {"managed_worktree_id": "fixture"}
        host.indirect, host.workspace = True, "primary"
        host.catalog = {tool: {"inputSchema": {"properties": {"managed_worktree_id": {"type": "string"}}}}}
        host.client = Mock()
        host.client.send.return_value = reply()
        observation = host.raw(tool, selector, gateway_envelope=True)
        host.client.send.assert_called_once_with("tools/call", {
            "name": "mcp.tools.call", "arguments": {
                "server": "codex", "tool": tool, "project_id": "primary", "arguments": selector,
            },
        }, timeout=None)
        self.assertEqual(acceptance.observe_worktree_removal(observation, "fixture", "child", operation),
                         (operation, None))
        self.assertEqual(acceptance.observe_worktree_removal(observation, "fixture", "child", None),
                         (None, None))
        with self.assertRaises(RuntimeError):
            host.raw(tool, selector)

        for detail in ("[mcp.request_cancelled] Downstream request was cancelled.",
                       "MCP server 'codex' request timed out."):
            interrupted = reply(code="gateway.execution_failed", message=detail)
            self.assertEqual(acceptance.observe_worktree_removal(interrupted, "fixture", "child", operation),
                             (operation, None))
            with self.assertRaises(RuntimeError):
                acceptance.observe_worktree_removal(interrupted, "fixture", "child", None)
            with self.assertRaises(RuntimeError):
                acceptance.observe_worktree_removal(
                    reply(code="gateway.execution_failed", message=detail, project="sibling"),
                    "fixture", "child", operation)

        for rejected in (reply(code="permission.denied"), reply(code="gateway.execution_failed"),
                         reply(project="sibling"), reply(capability="mcp.tools.list"),
                         {"isError": True, "structuredContent": {"error": {"code": "configuration.changed"}}}):
            with self.subTest(response=rejected), self.assertRaises(RuntimeError):
                acceptance.observe_worktree_removal(rejected, "fixture", "child", operation)
        nested = {"structuredContent": {"result": reply()}}
        with self.assertRaises(AssertionError):
            acceptance.observe_worktree_removal(nested, "fixture", "child", operation)

    def test_archive_requires_success_or_exact_missing_rollout_identity(self):
        success = {"structuredContent": {"result": {}}}
        self.assertEqual(acceptance.archive_disposition(success, "thread-1"), "archived")
        for detail in ("no rollout found for thread id thread-1", "native error: no rollout found for thread id thread-1"):
            result = {"isError": True, "structuredContent": {"error": {"message": detail}}}
            self.assertEqual(acceptance.archive_disposition(result, "thread-1"), "already-absent")
        for detail in (None, "", "no rollout found for thread id thread-2", "no rollout found for thread id thread-1-extra",
                       "no rollout found for thread id thread-1; denied", "thread not found", "permission denied"):
            result = {"isError": True, "structuredContent": {"error": {"message": detail}}}
            self.assertEqual(acceptance.archive_disposition(result, "thread-1"), "failed")
        for thread in ("", "thread with space", "thread\n1", None):
            self.assertEqual(acceptance.archive_disposition(success, thread), "failed")
        self.assertEqual(acceptance.archive_disposition({}, "thread-1"), "failed")

    def test_turn_completion_must_match_thread_turn_and_terminal_state(self):
        payload = {"method": "turn/completed", "params": {"threadId": "thread", "turn": {"id": "turn", "status": "completed"}}}
        page = {"missed_events": 0, "events": [{"payload": payload}]}
        self.assertTrue(acceptance.completed_turn(page, "thread", "turn", "completed"))
        self.assertFalse(acceptance.completed_turn(page, "sibling", "turn", "completed"))
        self.assertFalse(acceptance.completed_turn(page, "thread", "other", "completed"))
        with self.assertRaises(AssertionError):
            acceptance.completed_turn(page, "thread", "turn", "interrupted")
        page["missed_events"] = 1
        with self.assertRaises(AssertionError):
            acceptance.completed_turn(page, "thread", "turn", "completed")

    def test_command_status_is_evidence_not_a_substring_success(self):
        self.assertEqual(acceptance.command_exit("Process exited with code 0\nOutput: ok"), 0)
        self.assertEqual(acceptance.command_exit("Process exited with code -9"), -9)
        with self.assertRaises(AssertionError):
            acceptance.command_exit("No command ran")

    def test_failure_injection_requires_owned_descendant(self):
        parents = {5: 4, 4: 3, 3: 2, 9: 9}
        self.assertTrue(acceptance.descendant(5, 3, parents.get))
        for pid in (3, 1, 9, 100, None):
            self.assertFalse(acceptance.descendant(pid, 3, parents.get))
        self.assertFalse(acceptance.descendant(5, 8, parents.get))
        self.assertFalse(acceptance.descendant(100, 2, lambda value: value - 1))

    def failed_authenticated_fixture(self):
        auth = self.root / "fake-auth.json"
        auth.write_text('{"fake_credential":"unit-test-only"}')
        options = acceptance.parse_arguments(self.arguments + ["--auth-file", str(auth), "--model", "fake-model"])
        return acceptance.Fixture(options)

    def run_authenticated_failure(self, fixture):
        copied_auth = fixture.home / "auth.json"
        output = io.StringIO()

        def fail_configuration(*args, **kwargs):
            self.assertEqual(copied_auth.read_text(), fixture.options.auth_file.read_text())
            raise RuntimeError("Authenticated run failed")

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(acceptance, "Fixture", return_value=fixture))
            stack.enter_context(patch.object(acceptance.subprocess, "run", return_value=Mock(stdout="fake-version")))
            launch = stack.enter_context(patch.object(acceptance.subprocess, "Popen",
                                                      side_effect=AssertionError("Unexpected process launch")))
            for phase in ("setup", "catalog_and_diagnostics", "directories", "native_permissions", "handoff",
                          "sibling_workspace", "recovery", "app_lifecycle", "exec_lifecycle"):
                stack.enter_context(patch.object(fixture, phase))
            configure = stack.enter_context(patch.object(fixture, "configure", side_effect=fail_configuration))
            stack.enter_context(contextlib.redirect_stdout(output))
            self.assertEqual(acceptance.run(fixture.options), 1)
            configure.assert_called_once()
            launch.assert_not_called()
        self.assertFalse(copied_auth.exists())
        self.assertEqual(fixture.options.auth_file.read_text(), '{"fake_credential":"unit-test-only"}')
        report = json.loads((fixture.root / "report.json").read_text())
        summary = json.loads(output.getvalue())
        self.assertFalse(report["passed"])
        self.assertFalse(summary["passed"])
        self.assertEqual(report["failure"], "Authenticated run failed")
        self.assertEqual(summary["failure"], report["failure"])
        self.assertEqual(summary["cleanup_errors"], report["cleanup_errors"])
        return report

    def test_credential_recreated_during_process_exit_wait_is_removed(self):
        fixture = self.failed_authenticated_fixture()
        copied_auth = fixture.home / "auth.json"

        def refresh_credential(*args, **kwargs):
            self.assertFalse(copied_auth.exists())
            copied_auth.write_text('{"fake_credential":"refreshed-unit-test-only"}')
            return True

        with patch.object(acceptance, "wait_until", side_effect=refresh_credential) as wait:
            report = self.run_authenticated_failure(fixture)
        wait.assert_called_once()
        self.assertEqual(report["cleanup_errors"], [])

    def test_malformed_launch_receipt_removes_copied_auth_and_reports_failure(self):
        fixture = self.failed_authenticated_fixture()
        (fixture.root / "launches.jsonl").write_text("{malformed receipt}\n")
        with patch.object(acceptance, "wait_until", return_value=True) as wait:
            report = self.run_authenticated_failure(fixture)
        wait.assert_called_once()
        self.assertEqual(len(report["cleanup_errors"]), 1)
        self.assertIn("Launch receipts: Expecting property name", report["cleanup_errors"][0])
        self.assertTrue(report["binary_digests_unchanged"])

    def test_unreadable_launch_receipt_removes_copied_auth_and_reports_failure(self):
        fixture = self.failed_authenticated_fixture()
        (fixture.root / "launches.jsonl").mkdir()
        report = self.run_authenticated_failure(fixture)
        self.assertEqual(len(report["cleanup_errors"]), 1)
        self.assertIn("Launch receipts:", report["cleanup_errors"][0])

    def test_raising_teardown_steps_run_independently_after_credential_removal(self):
        fixture = self.failed_authenticated_fixture()
        fixture.hosts = [Mock(log=Mock(closed=False)), Mock(log=Mock(closed=False))]
        fixture.model = Mock()
        fixture.model_log = Mock()
        (fixture.root / "launches.jsonl").write_text(json.dumps({"pid": 123, "cwd": str(fixture.root / "primary")}) + "\n")

        def failure(message):
            def raise_after_removal(*args, **kwargs):
                self.assertFalse((fixture.home / "auth.json").exists())
                raise RuntimeError(message)
            return raise_after_removal

        actions = [(host.close, f"host {index} failed") for index, host in enumerate(fixture.hosts)]
        actions += [(fixture.model.stdin.close, "stdin failed"), (fixture.model.wait, "model wait failed"),
                    (fixture.model_log.close, "model log failed")]
        for action, message in actions:
            action.side_effect = failure(message)
        with patch.object(acceptance, "wait_until", side_effect=failure("process exit check failed")) as wait:
            report = self.run_authenticated_failure(fixture)
        wait.assert_called_once()
        self.assertEqual(fixture.pids, {123})
        self.assertEqual(len(report["cleanup_errors"]), len(actions) + 1)
        for action, message in actions:
            action.assert_called_once()
            self.assertTrue(any(message in error for error in report["cleanup_errors"]))
        self.assertIn("process exit check failed", report["cleanup_errors"])

    def test_raising_cleanup_and_digest_check_still_emit_failure_report(self):
        fixture = self.failed_authenticated_fixture()

        def teardown():
            self.assertFalse((fixture.home / "auth.json").exists())
            (fixture.home / "auth.json").write_text('{"fake_credential":"refreshed-unit-test-only"}')
            self.executable.unlink()
            raise RuntimeError("Fixture teardown failed")

        with patch.object(fixture, "cleanup", side_effect=teardown) as cleanup:
            report = self.run_authenticated_failure(fixture)
        cleanup.assert_called_once()
        self.assertFalse(report["binary_digests_unchanged"])
        self.assertEqual(len(report["cleanup_errors"]), 2)
        self.assertEqual(report["cleanup_errors"][0], "Fixture cleanup: Fixture teardown failed")
        self.assertIn("Binary digest verification:", report["cleanup_errors"][1])


class HostRemovalBarrierTests(unittest.TestCase):
    # HostOperationStore uses UUID.uuidString (uppercase) in columns and JSON;
    # MCPHostOperations.envelope lowercases only operation_id and result.worktree_id.
    operation = "91807494-D50C-4D89-9E0A-D17B608ECF66"
    invocation = "0447FAD0-A4CB-4C82-9BCD-357BE8F3D37B"
    worktree_id = "B1A2C3D4-1234-4567-89AB-123456789ABC"
    creation = "12345678-1234-4567-89AB-123456789ABC"
    oid = "a" * 40

    def setUp(self):
        build = SCRIPT.parent.parent / ".build"
        build.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=build)
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "host.sqlite"
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE hostOperations (id TEXT PRIMARY KEY, invocationID TEXT NOT NULL UNIQUE, state TEXT NOT NULL, payload BLOB NOT NULL)")
            db.commit()
        self.worktree = {"id": "managed", "project_id": "child", "operation_id": self.creation,
                         "resolved": {"worktree_id": self.worktree_id.lower()}}
        self.response = {"isError": True, "structuredContent": {
            "error": {"code": "gateway.execution_failed", "message": "[mcp.request_cancelled] cancelled"},
            "gateway_execution": {"capability_id": "mcp.tools.call", "profile_id": "acceptance",
                                  "project_id": "child", "request_id": "request-1"}}}
        self.record = {"id": self.operation, "state": "completed", "binding": {
            "worktreeID": self.worktree_id, "action": "projects.remove", "admission": {
                "id": self.invocation, "requestID": "request-1", "upstreamName": "mcp.tools.call",
                "action": "projects.remove", "reference": {"serverID": "codex", "toolName": "codex.worktree.remove.perform"},
                "profileID": "acceptance", "sourceProjectID": "primary", "projectID": "child"}},
            "result": {"project_id": "child", "worktree_id": self.worktree_id.lower(), "branch": "fixture",
                       "oid": self.oid, "termination_warnings": []}}

    def put(self, record, *, row_id=None, invocation=None, state=None):
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.execute("DELETE FROM hostOperations")
            db.execute("INSERT INTO hostOperations VALUES (?, ?, ?, ?)",
                       (row_id or record["id"], invocation or record["binding"]["admission"]["id"],
                        state or record["state"], json.dumps(record).encode()))
            db.commit()

    def wait(self, timeout=1):
        return acceptance.wait_for_host_removal(self.database, self.response, self.worktree, "acceptance", timeout,
                                                expected_oid=self.oid)

    def test_completed_and_delayed_operation_have_host_envelope_and_fresh_snapshots(self):
        self.put(self.record)
        completion = self.wait()
        self.assertEqual(completion, {"operation_id": self.operation.lower(), "invocation_id": self.invocation,
                                      "action": "projects.remove", "source_project_id": "primary",
                                      "project_id": "child", "state": "completed", "result": self.record["result"],
                                      "error": None})
        pending = json.loads(json.dumps(self.record))
        pending["state"] = "running"
        pending.pop("result")
        self.put(pending)
        with patch.object(acceptance.time, "sleep", side_effect=lambda _: self.put(self.record)) as sleep:
            self.assertEqual(self.wait(), completion)
        sleep.assert_called_once()

    def test_missing_and_pending_time_out_without_mutation(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                if pending:
                    record = json.loads(json.dumps(self.record))
                    record["state"] = "reserved"
                    record.pop("result")
                    self.put(record)
                with self.assertRaisesRegex(TimeoutError, "mutations must not be replayed"):
                    self.wait(0.001)

    def test_rejects_mismatches_failures_and_ambiguous_evidence(self):
        cases = (("binding", "worktreeID", self.creation), ("binding", "action", "projects.provision"),
                 ("admission", "id", self.creation), ("admission", "action", "projects.provision"),
                 ("admission", "profileID", "scoped"), ("admission", "sourceProjectID", "other"),
                 ("admission", "projectID", "other"), ("admission", "upstreamName", "other"),
                 ("admission", "reference", {"serverID": "codex", "toolName": "other"}),
                 ("result", "worktree_id", self.creation.lower()), ("result", "oid", "b" * 40),
                 ("record", "state", "failed"), ("record", "state", "recovery_required"))
        for section, key, value in cases:
            with self.subTest(section=section, key=key, value=value):
                record = json.loads(json.dumps(self.record))
                target = {"binding": record["binding"], "admission": record["binding"]["admission"],
                          "result": record["result"], "record": record}[section]
                target[key] = value
                self.put(record, invocation=self.invocation)
                with self.assertRaises(AssertionError):
                    self.wait()
        self.put(self.record)
        duplicate = json.loads(json.dumps(self.record))
        duplicate["id"] = self.creation
        duplicate["binding"]["admission"]["id"] = self.worktree_id
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.execute("INSERT INTO hostOperations VALUES (?, ?, ?, ?)",
                       (duplicate["id"], self.worktree_id, "completed", json.dumps(duplicate).encode()))
            db.commit()
        with self.assertRaisesRegex(AssertionError, "multiple"):
            self.wait()

    def test_rejects_malformed_records_and_wrong_gateway_identity(self):
        self.put(self.record, row_id=self.creation)
        with self.assertRaises(AssertionError):
            self.wait()
        self.put(self.record, state="running")
        with self.assertRaises(AssertionError):
            self.wait()
        self.put(self.record)
        self.response["structuredContent"]["gateway_execution"]["profile_id"] = "scoped"
        with self.assertRaisesRegex(AssertionError, "gateway execution metadata"):
            self.wait()
        self.response["structuredContent"]["gateway_execution"]["profile_id"] = "acceptance"
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.execute("UPDATE hostOperations SET payload = ?", (b"{invalid",))
            db.commit()
        with self.assertRaisesRegex(RuntimeError, "operation store"):
            self.wait()

    def test_operation_identity_cannot_change_while_pending(self):
        pending = json.loads(json.dumps(self.record))
        pending["state"] = "running"
        pending.pop("result")
        self.put(pending)
        changed = json.loads(json.dumps(self.record))
        changed["id"] = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
        with patch.object(acceptance.time, "sleep", side_effect=lambda _: self.put(changed)):
            with self.assertRaisesRegex(AssertionError, "identity changed"):
                self.wait()

    def test_interrupted_removal_waits_before_catalog_and_read_without_replay(self):
        self.put(self.record)
        fixture = object.__new__(acceptance.Fixture)
        fixture.root = Path(self.temporary.name)
        child = fixture.root / "child"
        primary = fixture.root / "primary"
        child.mkdir()
        primary.mkdir()
        (child / "fixture-edit.txt").write_text("edited by the registered peer\n")
        fixture.projects = {"child": child, "primary": primary}
        fixture.options = SimpleNamespace(timeout_seconds=1)
        fixture.vendor_receipt = Mock(return_value={"pid": 1})
        fixture.git = Mock(side_effect=lambda args, *rest: self.oid if args[0] == "rev-parse" else "")
        host = Mock()
        host.processes.return_value = [2, 3]
        events = []

        def tool(name, *args, **kwargs):
            if name == "codex.worktree.managed.read":
                return {"state": "active", "operation_id": self.creation, "project_id": "child"}
            if name == "thread.loaded.list":
                return {"data": []}
            if name == "codex.worktree.leases.list":
                return {"leases": [{"id": "lease", "revision": 1}]}
            if name == "codex.worktree.remove.plan":
                return {"state": "removal_planned", "perform_arguments": {"plan": "one"}}
            return {}

        host.call.side_effect = tool
        host.raw.return_value = {"isError": True, "message": "Unknown Computer MCP-managed worktree"}
        host.select_project.side_effect = lambda project: events.append("catalog:" + project)
        host.dispatch.side_effect = lambda *args: events.append("mutation") or self.response
        original_wait = acceptance.wait_for_host_removal

        def barrier(*args, **kwargs):
            events.append("barrier")
            result = original_wait(*args, **kwargs)
            events.append("completed")
            return result

        def read(*args):
            events.append("read")
            raise StopIteration

        worktree = dict(self.worktree, lease={"lease_id": "lease"})
        with patch.object(acceptance, "wait_for_host_removal", side_effect=barrier), \
             patch.object(acceptance, "read_completed_worktree_removal", side_effect=read), \
             patch.object(acceptance, "exited", return_value=True), self.assertRaises(StopIteration):
            fixture.remove_worktree(host, worktree, {"id": "parent", "revision": 1})
        self.assertEqual(events, ["catalog:other", "catalog:child", "mutation", "barrier", "completed",
                                  "catalog:primary", "read"])
        host.dispatch.assert_called_once_with("codex.worktree.remove.perform", {"plan": "one"})

    def test_recovery_read_uses_actual_plugin_envelope_and_propagates_denial(self):
        self.put(self.record)
        completion = self.wait()
        removed = {"id": "managed", "project_id": "child", "source_project_id": "primary",
                   "operation_id": self.operation.upper(), "invocation_id": self.invocation,
                   "state": "removed", "host_state": "completed",
                   "host_response": {"structuredContent": {"result": completion}}}
        host = Mock()
        host.raw.return_value = {"structuredContent": {"gateway_execution": {
            "capability_id": "mcp.tools.call", "project_id": "primary"},
            "result": {"structuredContent": {"result": removed}}}}
        selector = {"managed_worktree_id": "managed"}
        self.assertEqual(acceptance.read_completed_worktree_removal(host, selector, "child", completion), removed)
        host.raw.assert_called_once_with("codex.worktree.managed.read", selector, gateway_envelope=True, phase="recovery")
        for code, message in (("permission.unavailable", "invalidBinding"),
                              ("permission.invalid_authorization", "invalidAuthorization")):
            denial = {"isError": True, "content": [{"type": "text", "text": f"{code}: {message}"}],
                      "structuredContent": {"error": {"code": code, "message": message},
                                            "gateway_execution": {"capability_id": "mcp.tools.call",
                                                                  "project_id": "primary"}}}
            host.raw.return_value = denial
            with self.subTest(code=code), self.assertRaises(RuntimeError) as raised:
                acceptance.read_completed_worktree_removal(host, selector, "child", completion)
            self.assertEqual(json.loads(str(raised.exception)), denial)


if __name__ == "__main__":
    unittest.main()
