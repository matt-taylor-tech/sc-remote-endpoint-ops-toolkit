"""Tests for sc.py against a local stub of the RESTful API Manager extension.

Run from the repo root:  python -m unittest discover -s tests -v
No live ScreenConnect instance, network access or third-party packages needed.
"""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "skills", "screenconnect", "scripts")
SC = os.path.join(SCRIPTS, "sc.py")
sys.path.insert(0, HERE)
sys.path.insert(0, SCRIPTS)

import diag  # noqa: E402
import sc  # noqa: E402
from stub import Stub, make_session  # noqa: E402

SID_A = "11111111-1111-1111-1111-111111111111"
SID_B = "22222222-2222-2222-2222-222222222222"
SID_C = "33333333-3333-3333-3333-333333333333"


def echo_exit(code=0, text="hello"):
    """Responder: print `text`, then the exit-code line if sc.py asked for one."""
    def responder(sid, cmd):
        return text + ("\n" + sc.EXIT_MARK + str(code) if sc.EXIT_MARK in cmd else "")
    return responder


class Base(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.stub.add(make_session("PC-ONE", SID_A))
        self.stub.responder = echo_exit()
        self.tmp = tempfile.mkdtemp()
        self.audit = os.path.join(self.tmp, "audit.log")

    def tearDown(self):
        self.stub.close()

    def sc(self, *args, stdin=None, env=None):
        return self.cli(SC, *args, stdin=stdin, env=env)

    def cli(self, script, *args, stdin=None, env=None):
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("SC_", "CLAUDE_PLUGIN_OPTION_SC_"))}
        e.update({"SC_URL": self.stub.url, "SC_AUTH_SECRET": "test-secret",
                  "SC_POLL_INTERVAL": "0.05", "SC_RETRY_BASE": "0.01",
                  "SC_AUDIT_LOG": self.audit})
        e.update(env or {})
        return subprocess.run([sys.executable, script] + list(args), input=stdin, env=e,
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    def sent(self):
        return self.stub.commands[-1][1]


class TestDoctor(Base):
    def test_reports_version_and_only_uses_a_read(self):
        result = self.sc("doctor")
        with open(os.path.join(HERE, "..", ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
            version = json.load(f)["version"]
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Toolkit version: {version}", result.stdout)
        self.assertIn("Configuration source: environment", result.stdout)
        self.assertEqual(self.stub.calls, ["GetSessionsByFilter"])
        self.assertFalse(os.path.exists(self.audit))

    def test_local_only_preserves_config_precedence_without_network(self):
        result = self.sc("doctor", "--local-only", env={
            "CLAUDE_PLUGIN_OPTION_SC_URL": "https://ignored.example",
            "CLAUDE_PLUGIN_OPTION_SC_AUTH_SECRET": "ignored-secret",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Configuration source: environment", result.stdout)
        self.assertEqual(self.stub.calls, [])
        self.assertNotIn("secret", result.stdout)

        result = self.sc("doctor", "--local-only", env={
            "SC_AUTH_SECRET": "", "CLAUDE_PLUGIN_OPTION_SC_AUTH_SECRET": "test-secret",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Configuration source: environment + plugin user config", result.stdout)

    def test_invalid_file_reports_source_without_echoing_contents(self):
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("private-test-content")
        result = self.sc("doctor", "--local-only", env={
            "SC_URL": "", "SC_AUTH_SECRET": "", "SC_CONFIG": path,
        })
        self.assertEqual(result.returncode, sc.EXIT_ERROR)
        self.assertIn("Configuration source: SC_CONFIG", result.stdout)
        self.assertIn("invalid", result.stderr)
        self.assertNotIn("private-test-content", result.stdout + result.stderr)
        self.assertEqual(self.stub.calls, [])

    def test_http_rejection_and_proxy_errors_are_distinct(self):
        self.stub.fail.append(("GetSessionsByFilter", 403))
        result = self.sc("doctor")
        self.assertEqual(result.returncode, sc.EXIT_ERROR)
        self.assertIn("API access rejected (HTTP 403)", result.stderr)
        self.assertNotIn("stub failure", result.stderr)

        cfg = {"url": self.stub.url, "extension_id": sc.DEFAULT_EXTENSION_ID, "auth_secret": "test-secret"}
        for reason, message in (("Tunnel connection failed: 403 Forbidden", "Proxy tunnel failed"),
                                ("host unreachable", "Could not connect")):
            with self.subTest(reason=reason), patch.object(sc, "config_source", return_value=("SC_CONFIG", cfg)), \
                 patch.object(sc.urllib.request, "urlopen", side_effect=sc.urllib.error.URLError(reason)), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as failure:
                    sc.do_doctor([])
                self.assertEqual(failure.exception.code, sc.EXIT_ERROR)
                self.assertIn(message, errors.getvalue())


class TestAuditList(Base):
    def test_filters_old_records_and_ignores_partial_tail(self):
        first = {"time": "2026-01-02T10:00:00Z", "target": "PC-ONE", "name": "Example Windows",
                 "session": SID_A, "action": "run", "status": "ok", "exit": 7, "sha256": "a" * 64}
        without_config = {"SC_URL": "", "SC_AUTH_SECRET": "", "SC_CONFIG": self.audit}
        with open(self.audit, "w", encoding="utf-8") as f:
            for record in (first | {"time": "2026-01-01T10:00:00Z"},
                           first | {"target": "OTHER", "name": "Other", "session": SID_B},
                           first | {"action": "run-many"},
                           first | {"exit": 0},
                           first | {"command": "private-test-content"}):
                f.write(json.dumps(record) + "\n")
            f.write('{"time":')
        result = self.sc("audit", "list", "--json", "--since", "2026-01-02T05:00:00-05:00",
                         "--until", "2026-01-02T10:00:00Z", "--target", "example windows",
                         "--action", "RUN", "--result", "7", env=without_config)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()], [first])
        self.assertIn("skipped 1 malformed", result.stderr)
        self.assertEqual(self.stub.calls, [])

        result = self.sc("audit", "list", "--target", SID_A, "--result", "ok", env=without_config)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('status="ok"', result.stdout)
        self.assertNotIn("private-test-content", result.stdout)

    def test_missing_disabled_and_invalid_bounds(self):
        for env, message in (({}, "no audit log"), ({"SC_AUDIT_LOG": "off"}, "disabled")):
            result = self.sc("audit", "list", "--json", env=env)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn(message, result.stderr)
        for bounds in (("--since", "yesterday"), ("--since", "2026-01-02", "--until", "2026-01-01")):
            result = self.sc("audit", "list", *bounds)
            self.assertEqual(result.returncode, sc.EXIT_USAGE)


class TestHealthJson(Base):
    def reply(self, status):
        def respond(sid, script):
            marker = re.search(r"\$marker = '(SC_HEALTH_[0-9a-f]+ )'", script)[1]
            probes = {name: {"status": "ok", "data": {}} for name in diag.HEALTH_PROBES}
            probes["uptime"] = {"status": "ok", "data": {"seconds": 42}}
            if status == "partial":
                probes["commit"] = {"status": "unavailable"}
                probes["pending_updates"] = {"status": "failed"}
            elif status == "failed":
                probes = {name: {"status": "failed"} for name in diag.HEALTH_PROBES}
            return marker + json.dumps({"collected_at": "2026-01-02T10:00:00.123Z", "probes": probes})
        return respond

    def test_complete_partial_and_all_failed_reports(self):
        for status, code in (("ok", 0), ("partial", 0), ("failed", 1)):
            with self.subTest(status=status):
                self.stub.responder = self.reply(status)
                result = self.cli(diag.__file__, "health", "PC-ONE", "--json", "--timeout", "8")
                self.assertEqual(result.returncode, code, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["schema_version"], 1)
                self.assertEqual(report["status"], status)
                self.assertEqual(report["collected_at"], "2026-01-02T10:00:00.123Z")
                if status == "partial":
                    self.assertEqual(report["probes"]["commit"], {"status": "unavailable"})
                    self.assertEqual(report["probes"]["pending_updates"], {"status": "failed"})
                    self.assertEqual(report["probes"]["uptime"]["data"]["seconds"], 42)
                self.assertIn("#timeout=8000", self.sent())

    def test_unmatched_output_and_offline_target(self):
        self.stub.responder = echo_exit(text="unrelated diagnostic output")
        result = self.cli(diag.__file__, "health", "PC-ONE", "--json")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["error"], "invalid_health_output")
        self.assertIsNone(report["collected_at"])
        self.assertEqual(report["probes"]["uptime"], {"status": "not_collected"})

        self.stub.set_online(SID_A, False)
        result = self.cli(diag.__file__, "health", "PC-ONE", "--json")
        self.assertEqual(result.returncode, sc.EXIT_TARGET)
        self.assertEqual(json.loads(result.stdout)["error"], "collection_failed")

    def test_text_default_and_json_is_health_only(self):
        result = self.cli(diag.__file__, "health", "PC-ONE")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("hello", result.stdout)
        self.assertIn("Uptime:", self.sent())
        result = self.cli(diag.__file__, "network", "PC-ONE", "--json")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.stub.commands), 1)


class TestRun(Base):
    def test_run_basic_and_directives(self):
        r = self.sc("run", "PC-ONE", "ipconfig")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("hello", r.stdout)
        self.assertNotIn(sc.EXIT_MARK, r.stdout)
        cmd = self.sent()
        self.assertIn("#timeout=60000", cmd)
        self.assertIn("#maxlength=100000", cmd)
        self.assertIn("@echo " + sc.EXIT_MARK + "%ERRORLEVEL%", cmd)

    def test_powershell_prefix_and_exit_line(self):
        self.sc("run", "PC-ONE", "Get-Date", "--shell", "powershell", "--timeout", "30",
                "--max-output", "2000")
        cmd = self.sent()
        self.assertTrue(cmd.startswith("#!ps\n#timeout=30000\n#maxlength=2000\n"))
        self.assertIn("$__sc_ok = $?", cmd)

    def test_remote_exit_code_passes_through(self):
        self.stub.responder = echo_exit(3)
        r = self.sc("run", "PC-ONE", "whatever")
        self.assertEqual(r.returncode, 3)
        self.assertIn("remote exit code: 3", r.stderr)

    def test_no_exit_code(self):
        self.sc("run", "PC-ONE", "hostname", "--no-exit-code")
        self.assertNotIn(sc.EXIT_MARK, self.sent())

    def test_file_keeps_backslashes_and_implies_powershell(self):
        path = os.path.join(self.tmp, "t.ps1")
        with open(path, "w", encoding="utf-8-sig") as f:  # with a BOM, as some editors write
            f.write("Test-Path '\\\\server\\share'\n")
        r = self.sc("run", "PC-ONE", "--file", path)
        self.assertEqual(r.returncode, 0, r.stderr)
        cmd = self.sent()
        self.assertIn("Test-Path '\\\\server\\share'", cmd)
        self.assertTrue(cmd.startswith("#!ps\n"))
        self.assertNotIn("\ufeff", cmd)

    def test_powershell_body_is_a_dot_sourced_block(self):
        # issue #21: param() must be the block's first statement, and the $? capture sits
        # inside the block so a top-level `return` still reaches the exit-code line.
        path = os.path.join(self.tmp, "p.ps1")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("param([switch]$Final)\nif ($Final) { return }\n'x'\n")
        r = self.sc("run", "PC-ONE", "--file", path)
        self.assertEqual(r.returncode, 0, r.stderr)
        cmd = self.sent()
        self.assertIn(". {\nparam([switch]$Final)\n", cmd)
        self.assertIn("'x'\n$__sc_ok = $?\n}\n", cmd)
        self.assertLess(cmd.index("$__sc_ok = $true"), cmd.index(". {"))
        self.assertGreater(cmd.index(sc.EXIT_MARK), cmd.index("}\n"))

    def test_script_args_after_double_dash(self):
        path = os.path.join(self.tmp, "p.ps1")
        with open(path, "w", encoding="utf-8") as f:
            f.write("param([switch]$Final, $Name)\n$Name\n")
        r = self.sc("run", "PC-ONE", "--file", path, "--timeout", "30",
                    "--", "-Final", "-Name", "it's $(x)", "--timeout")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("} -Final -Name 'it''s $(x)' '--timeout'\n", self.sent())
        self.assertIn("#timeout=30000", self.sent())

    def test_script_args_need_powershell(self):
        r = self.sc("run", "PC-ONE", "dir", "--", "-Final")
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertIn("only for PowerShell", r.stderr)
        self.assertEqual(self.stub.commands, [])

    def test_script_args_are_denylist_checked(self):
        r = self.sc("run", "PC-ONE", "--shell", "powershell", "& $args[0]", "--", "Restart-Computer")
        self.assertEqual(r.returncode, sc.EXIT_REFUSED)
        self.assertEqual(self.stub.commands, [])

    def test_stdin(self):
        r = self.sc("run", "PC-ONE", "-", stdin="echo from-stdin\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("echo from-stdin", self.sent())

    def test_inline_and_file_together_is_usage_error(self):
        path = os.path.join(self.tmp, "x.cmd")
        open(path, "w").close()
        r = self.sc("run", "PC-ONE", "dir", "--file", path)
        self.assertEqual(r.returncode, sc.EXIT_USAGE)

    def test_non_windows_defaults_to_sh(self):
        self.stub.add(make_session("MAC-ONE", SID_B, os_name="macOS 15.1"))
        self.sc("run", "MAC-ONE", "uname -a")
        self.assertIn('echo "' + sc.EXIT_MARK + '$?"', self.sent())

    def test_unicode_output_on_legacy_code_page(self):
        self.stub.responder = echo_exit(text="left\u200eright \u2192 done")
        r = self.sc("run", "PC-ONE", "x", env={"PYTHONIOENCODING": "cp1252"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("done", r.stdout)

    def test_truncation_and_kill_are_reported(self):
        self.stub.responder = lambda sid, cmd: "partial\nTruncated output at 5000 characters."
        r = self.sc("run", "PC-ONE", "x")
        self.assertIn("truncated the output at 5000", r.stderr)
        self.stub.responder = lambda sid, cmd: "Killed after 10000 milliseconds."
        r = self.sc("run", "PC-ONE", "x")
        self.assertEqual(r.returncode, sc.EXIT_TIMEOUT)
        self.assertIn("KILLED", r.stderr)

    def test_ignores_another_runs_output(self):
        # Another caller's command finishes on the same session before ours does.
        def responder(sid, cmd):
            self.stub.post_event(sid, 70, sc.RUN_MARK + "0123456789abcdef\nnot mine\n" + sc.EXIT_MARK + "0")
            nonce = sc.RUN_RE.search(cmd).group(0)
            return nonce + "\nmine\n" + sc.EXIT_MARK + "0"
        self.stub.responder = responder
        r = self.sc("run", "PC-ONE", "Get-Date", "--shell", "powershell")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mine", r.stdout)
        self.assertNotIn("not mine", r.stdout)
        self.assertNotIn(sc.RUN_MARK, r.stdout)

    def test_each_run_prints_its_own_nonce_first(self):
        for shell, line in (("powershell", '"' + sc.RUN_MARK), ("cmd", "@echo " + sc.RUN_MARK)):
            self.sc("run", "PC-ONE", "x", "--shell", shell)
            body = self.sent().split("#maxlength=100000", 1)[1]
            self.assertTrue(body.lstrip("\r\n").startswith(line), body[:60])
        first = sc.RUN_RE.search(sc.wrap_command("x", "sh", 5)).group(1)
        self.assertNotEqual(first, sc.RUN_RE.search(sc.wrap_command("x", "sh", 5)).group(1))

    def test_timeout_while_online(self):
        self.stub.responder = lambda sid, cmd: None
        r = self.sc("run", "PC-ONE", "x", "--timeout", "1")
        self.assertEqual(r.returncode, sc.EXIT_TIMEOUT)
        self.assertIn("still online", r.stderr)

    def test_machine_goes_offline_while_waiting(self):
        self.stub.responder = lambda sid, cmd: None
        self.stub.after_command = lambda stub, sid: stub.set_online(sid, False)
        r = self.sc("run", "PC-ONE", "x", "--timeout", "1")
        self.assertEqual(r.returncode, sc.EXIT_TARGET)
        self.assertIn("OFFLINE", r.stderr)

    def test_bad_numbers_and_missing_values(self):
        self.assertEqual(self.sc("run", "PC-ONE", "x", "--timeout", "soon").returncode, sc.EXIT_USAGE)
        self.assertEqual(self.sc("run", "PC-ONE", "x", "--timeout").returncode, sc.EXIT_USAGE)
        self.assertEqual(self.sc("chat", "PC-ONE", "--since").returncode, sc.EXIT_USAGE)
        self.assertEqual(self.sc("run", "PC-ONE", "x", "--bogus").returncode, sc.EXIT_USAGE)


class TestResolution(Base):
    def test_apostrophe_in_name(self):
        self.stub.add(make_session("O'BRIEN-PC", SID_B))
        r = self.sc("run", "O'BRIEN-PC", "hostname")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.stub.commands[-1][0], SID_B)

    def test_empty_lookup_is_retried(self):
        self.stub.empty_lookups = 2
        r = self.sc("run", SID_A, "hostname")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_not_found(self):
        r = self.sc("run", "NOPE-PC", "hostname")
        self.assertEqual(r.returncode, sc.EXIT_TARGET)
        self.assertIn("no session found", r.stderr)

    def test_ambiguous(self):
        self.stub.add(make_session("PC-ONE", SID_B))
        r = self.sc("run", "PC-ONE", "hostname")
        self.assertEqual(r.returncode, sc.EXIT_TARGET)
        self.assertIn("AMBIGUOUS", r.stderr)

    def test_http_429_is_retried(self):
        self.stub.fail = [("GetSessionsByFilter", 429)]
        r = self.sc("run", "PC-ONE", "hostname")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_send_command_not_retried_on_502(self):
        self.stub.fail = [("SendCommandToSession", 502)]
        r = self.sc("run", "PC-ONE", "hostname")
        self.assertEqual(r.returncode, sc.EXIT_ERROR)
        self.assertEqual(self.stub.calls.count("SendCommandToSession"), 1)


class TestDenylist(unittest.TestCase):
    def cats(self, text, allow=()):
        return {c for c, _, _ in sc.denied(text, allow)}

    def test_categories(self):
        cases = {
            "shutdown /r /t 0": "power",
            "Restart-Computer -Force": "power",
            "format C: /q": "disk",
            "Remove-Item C:\\Temp\\x -Recurse -Force": "delete",
            "del /s /q C:\\x": "delete",
            "vssadmin delete shadows /all": "backups",
            "bcdedit /set safeboot minimal": "boot",
            "reg delete HKLM\\Software\\X /f": "registry",
            "net user bob P@ss /add": "accounts",
            "Set-ExecutionPolicy Unrestricted": "execpolicy",
            "Set-MpPreference -DisableRealtimeMonitoring $true": "defender",
            "Add-MpPreference -ExclusionPath C:\\x": "defender",
            "sc stop WinDefend": "defender",
            "Set-NetFirewallProfile -All -Enabled False": "firewall",
            "netsh advfirewall set allprofiles state off": "firewall",
            "Disable-NetFirewallRule -DisplayGroup 'Remote Desktop'": "firewall",
            "Set-ItemProperty 'HKLM:\\x' -Name fDenyTSConnections -Value 0": "rdp",
            "reg add HKLM\\x /v fDenyTSConnections /t REG_DWORD /d 0 /f": "rdp",
            "sc.exe delete SomeService": "services",
            "wevtutil cl Security": "logs",
            "Clear-EventLog -LogName System": "logs",
        }
        for text, cat in cases.items():
            self.assertIn(cat, self.cats(text), text)

    def test_benign_commands_pass(self):
        for text in ["ipconfig /all", "Get-Service WinDefend",
                     "Set-MpPreference -DisableRealtimeMonitoring $false",
                     "Set-ItemProperty 'HKLM:\\x' -Name fDenyTSConnections -Value 1",
                     "del C:\\stuff\\file.txt", "Get-NetFirewallRule -Enabled True",
                     "Set-NetFirewallProfile -All -Enabled True", "net user bob",
                     "rm /tmp/file.txt", "rm -f /tmp/x.log", "rm -v r.txt",
                     "grep -r foo /etc", "ls -lr /var; rm /tmp/a", "docker rm -f web"]:
            self.assertEqual(self.cats(text), set(), text)

    def test_bcdedit_read_only_allowed(self):
        for text in ["bcdedit", "bcdedit /enum", "bcdedit.exe /enum all", "bcdedit /enum {current}",
                     "bcdedit /enum all /v", "bcdedit /enum | findstr /i setup",
                     "$b = bcdedit /enum; $b"]:
            self.assertNotIn("boot", self.cats(text), text)

    def test_bcdedit_changes_refused(self):
        for text in ["bcdedit /set safeboot minimal", "bcdedit /delete {abc}", "bcdedit /enum; bcdedit /set x y",
                     "bcdedit /default {current}", "bcdedit /enum /set x", "bcdedit /import C:\\b.bak",
                     "bcdedit /bootsequence {abc}", "bcdedit /store C:\\x /enum"]:
            self.assertIn("boot", self.cats(text), text)

    def test_recursive_rm_any_spelling(self):
        for text in ['rm -rf "/etc"', "rm -r -f /etc", "rm --recursive /etc", "rm -rf $DIR",
                     "rm -fr ~/x", "rm -rf *", "sudo rm -R /srv/data", "cd /x && rm -rf ./build",
                     "find /x -name y -exec rm -rf {} +", "rm -rf '/tmp/it''s'", "rm -r /tmp/a"]:
            self.assertIn("delete", self.cats(text), text)

    def test_refusal_snippet_shows_whole_rm_command(self):
        hit = [s for c, _, s in sc.denied("cd /; rm -rf /tmp/sc-push-live; echo done") if c == "delete"]
        self.assertEqual(hit, ["rm -rf /tmp/sc-push-live"])

    def test_allow_skips_only_named_category(self):
        text = "Restart-Computer; wevtutil cl System"
        self.assertEqual(self.cats(text, allow={"power"}), {"logs"})


class TestDenylistCli(Base):
    def test_refusal_names_category_and_allow_works(self):
        r = self.sc("run", "PC-ONE", "shutdown /r /t 60")
        self.assertEqual(r.returncode, sc.EXIT_REFUSED)
        self.assertIn("[power]", r.stderr)
        self.assertIn("--allow power", r.stderr)
        self.assertEqual(self.stub.commands, [])
        r = self.sc("run", "PC-ONE", "shutdown /r /t 60", "--allow", "power")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_unknown_allow_category(self):
        self.assertEqual(self.sc("run", "PC-ONE", "x", "--allow", "nope").returncode, sc.EXIT_USAGE)

    def test_raw_send_command_is_checked(self):
        r = self.sc("SendCommandToSession", SID_A, "shutdown /s")
        self.assertEqual(r.returncode, sc.EXIT_REFUSED)
        self.assertEqual(self.stub.commands, [])


class TestRunMany(Base):
    def test_summary_and_exit(self):
        self.stub.add(make_session("PC-TWO", SID_B))
        self.stub.add(make_session("PC-OFF", SID_C, online=False))
        r = self.sc("run-many", "PC-ONE,PC-TWO,PC-OFF,PC-GONE", "hostname", "--pace", "0")
        self.assertEqual(r.returncode, 1)
        self.assertIn("SUMMARY: 4 target(s), 2 succeeded, 2 did not", r.stdout)
        self.assertEqual([c[0] for c in self.stub.commands], [SID_A, SID_B])

    def test_all_ok_and_list_file(self):
        self.stub.add(make_session("PC-TWO", SID_B))
        lst = os.path.join(self.tmp, "targets.txt")
        with open(lst, "w") as f:
            f.write("PC-ONE  # first\n\nPC-TWO\npc-one\n")
        r = self.sc("run-many", "@" + lst, "hostname", "--pace", "0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.stub.commands), 2)

    def test_missing_exit_code_is_not_success(self):
        # e.g. a PowerShell script that threw before the exit-code line could run
        self.stub.add(make_session("PC-TWO", SID_B))
        self.stub.responder = lambda sid, cmd: "boom" if sid == SID_B else echo_exit()(sid, cmd)
        r = self.sc("run-many", "PC-ONE,PC-TWO", "hostname", "--pace", "0")
        self.assertEqual(r.returncode, 1)
        self.assertIn("1 succeeded, 1 did not (1 reported no exit code", r.stdout)
        self.assertRegex(r.stdout, r"PC-TWO\s+unknown")

    def test_no_exit_code_flag_still_counts_output_as_success(self):
        self.stub.responder = lambda sid, cmd: "done"
        r = self.sc("run-many", "PC-ONE", "hostname", "--pace", "0", "--no-exit-code")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_script_args(self):
        self.stub.add(make_session("PC-TWO", SID_B))
        r = self.sc("run-many", "PC-ONE,PC-TWO", "--shell", "powershell",
                    "param($N) $N", "--pace", "0", "--", "-N", "5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.stub.commands), 2)
        self.assertTrue(all("} -N '5'\n" in c for _, c in self.stub.commands))

    def test_script_args_skip_non_powershell_targets(self):
        self.stub.add(make_session("MAC-ONE", SID_B, os_name="macOS 15.1"))
        r = self.sc("run-many", "PC-ONE,MAC-ONE", "echo hi", "--pace", "0", "--", "-N")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"PC-ONE\s+not run")
        self.assertRegex(r.stdout, r"MAC-ONE\s+not run")
        self.assertEqual(self.stub.commands, [])

    def test_denylist_checked_before_anything_is_sent(self):
        r = self.sc("run-many", "PC-ONE", "Restart-Computer", "--pace", "0")
        self.assertEqual(r.returncode, sc.EXIT_REFUSED)
        self.assertEqual(self.stub.commands, [])


class TestOnline(Base):
    def test_list_all_online(self):
        self.stub.add(make_session("PC-OFF", SID_C, online=False))
        r = self.sc("online")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PC-ONE", r.stdout)
        self.assertNotIn("PC-OFF", r.stdout)

    def test_named_targets(self):
        self.stub.add(make_session("PC-OFF", SID_C, online=False))
        r = self.sc("online", "PC-ONE", "PC-OFF", "PC-GONE", "--json")
        rows = {x["target"]: x["status"] for x in json.loads(r.stdout)}
        self.assertEqual(rows, {"PC-ONE": "online", "PC-OFF": "offline", "PC-GONE": "not found"})
        self.assertEqual(r.returncode, 1)

    def test_wide_adds_build_and_addresses(self):
        s = self.stub.sessions[0]
        s["GuestNetworkAddress"] = "203.0.113.7"
        s["GuestInfo"].update({"OperatingSystemVersion": "10.0.26100", "PrivateNetworkAddress": "192.168.1.20"})
        r = self.sc("online", "--wide")
        self.assertEqual(r.returncode, 0, r.stderr)
        for v in ("Build", "10.0.26100", "203.0.113.7", "192.168.1.20"):
            self.assertIn(v, r.stdout)
        self.assertNotIn("Public IP", self.sc("online").stdout)


class TestVersion(Base):
    def test_version_flag_and_run_banner(self):
        with open(os.path.join(HERE, "..", ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
            ver = json.load(f)["version"]
        r = self.sc("--version")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("sc.py " + ver, r.stdout)
        r = self.sc("run", "PC-ONE", "hostname")
        self.assertIn("sc.py " + ver, r.stderr)
        self.assertNotIn("sc.py " + ver, r.stdout)


class PushEndpoint:
    """Plays the endpoint side of `push`: decodes each script and keeps the file."""

    def __init__(self):
        self.files = {}

    def __call__(self, sid, cmd):
        path = base64.b64decode(re.search(r"FromBase64String\('([^']*)'\)\)", cmd).group(1)).decode()
        part = path + ".sc-part"
        if "'SC_PUSH_READY'" in cmd:
            overwrite = "-not $true" in cmd
            if path in self.files and not overwrite:
                return "SC_PUSH_EXISTS"
            self.files[part] = b""
            return "SC_PUSH_READY"
        if "SC_PUSH_OK" in cmd:
            chunk = re.search(r"\$b = \[Convert\]::FromBase64String\('([^']*)'\)", cmd).group(1)
            self.files[part] += base64.b64decode(chunk)
            return "SC_PUSH_OK " + str(len(self.files[part]))
        expected = re.search(r"if \(\$h -ne '([0-9A-F]+)'\)", cmd).group(1)
        got = hashlib.sha256(self.files[part]).hexdigest().upper()
        if got != expected:
            del self.files[part]
            return "SC_PUSH_BADHASH " + got
        self.files[path] = self.files.pop(part)
        return "SC_PUSH_DONE " + got


class TestPush(Base):
    def test_push_round_trip(self):
        ep = PushEndpoint()
        self.stub.responder = ep
        data = os.urandom(40000)
        local = os.path.join(self.tmp, "payload.bin")
        with open(local, "wb") as f:
            f.write(data)
        remote = "C:\\ProgramData\\Test Folder\\payload.bin"
        r = self.sc("push", "PC-ONE", local, remote, "--chunk-kb", "16")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(ep.files[remote], data)
        self.assertEqual(len(self.stub.commands), 1 + 3 + 1)  # preflight, 3 chunks, verify
        r = self.sc("push", "PC-ONE", local, remote)
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertIn("already exists", r.stderr)
        r = self.sc("push", "PC-ONE", local, remote, "--overwrite")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_relative_remote_path_refused(self):
        local = os.path.join(self.tmp, "a.txt")
        open(local, "w").close()
        self.assertEqual(self.sc("push", "PC-ONE", local, "a.txt").returncode, sc.EXIT_USAGE)

    @unittest.skipUnless(shutil.which("sh"), "needs a POSIX sh with base64 and sha256sum/shasum")
    def test_push_posix_runs_in_real_sh(self):
        """Linux/macOS endpoint: the scripts are run by a real sh, not parsed."""
        self.stub.add(make_session("LNX-ONE", SID_B, os_name="Debian GNU/Linux 13 (trixie)"))
        sh = shutil.which("sh")

        def run_sh(sid, cmd):  # stdin, not -c: Windows mangles a 20 KB argument
            return subprocess.run([sh], input=cmd, capture_output=True, text=True).stdout
        self.stub.responder = run_sh
        root = "/tmp/sc-push-test-" + os.urandom(4).hex()
        self.addCleanup(subprocess.run, [sh, "-c", 'rm -rf "$1"', "sh", root])
        data = os.urandom(40000)
        local = os.path.join(self.tmp, "payload.bin")
        with open(local, "wb") as f:
            f.write(data)
        remote = root + "/it's a dir/payload.bin"
        r = self.sc("push", "LNX-ONE", local, remote, "--chunk-kb", "16")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("#!ps", self.sent())
        got = subprocess.run([sh, "-c", 'cat "$1"', "sh", remote], capture_output=True).stdout
        self.assertEqual(got, data)
        r = self.sc("push", "LNX-ONE", local, remote)
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertIn("already exists", r.stderr)
        r = self.sc("push", "LNX-ONE", local, remote, "--overwrite")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_path_must_match_endpoint_os(self):
        self.stub.add(make_session("LNX-ONE", SID_B, os_name="Ubuntu 24.04"))
        local = os.path.join(self.tmp, "a.txt")
        open(local, "w").close()
        r = self.sc("push", "LNX-ONE", local, "C:\\a.txt")
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertIn("POSIX path", r.stderr)
        r = self.sc("push", "PC-ONE", local, "/tmp/a.txt")
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertIn("Windows path", r.stderr)
        self.assertEqual(self.stub.commands, [])

    def test_git_bash_path_conversion_hint(self):
        self.stub.add(make_session("LNX-ONE", SID_B, os_name="Debian GNU/Linux 13"))
        local = os.path.join(self.tmp, "a.txt")
        open(local, "w").close()
        mangled = "C:/Users/me/AppData/Local/Temp/a.txt"  # what Git Bash makes of /tmp/a.txt
        r = self.sc("push", "LNX-ONE", local, mangled, env={"MSYSTEM": "MINGW64"})
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertIn("MSYS_NO_PATHCONV=1", r.stderr)
        r = self.sc("push", "LNX-ONE", local, mangled, env={"MSYSTEM": ""})
        self.assertNotIn("MSYS_NO_PATHCONV", r.stderr)

    def test_size_cap(self):
        local = os.path.join(self.tmp, "big.bin")
        with open(local, "wb") as f:
            f.write(b"x" * (2 * 1024 * 1024))
        r = self.sc("push", "PC-ONE", local, "C:\\x.bin", "--max-mb", "1")
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertEqual(self.stub.commands, [])


class TestDetachAndJob(Base):
    def test_detach_writes_payload_and_runner(self):
        self.stub.responder = lambda sid, cmd: "SC_JOB_STARTED Running"
        r = self.sc("run", "PC-ONE", "Get-Date", "--shell", "powershell", "--detach")
        self.assertEqual(r.returncode, 0, r.stderr)
        job = re.search(r"Started job (sc-\d{8}-\d{6}-[0-9a-f]{4})", r.stdout).group(1)
        cmd = self.sent()
        self.assertIn("Register-ScheduledTask -TaskName '" + job + "'", cmd)
        self.assertIn("SetAccessRuleProtection", cmd)
        payload = re.search(r"'" + job + r"\.ps1'\), \[Convert\]::FromBase64String\('([^']*)'", cmd).group(1)
        self.assertEqual(base64.b64decode(payload), b"\xef\xbb\xbfGet-Date")

    def test_detach_passes_script_args_to_the_file(self):
        self.stub.responder = lambda sid, cmd: "SC_JOB_STARTED Running"
        r = self.sc("run", "PC-ONE", "param([switch]$Final) $Final", "--shell", "powershell",
                    "--detach", "--", "-Final")
        self.assertEqual(r.returncode, 0, r.stderr)
        job = re.search(r"Started job (sc-\d{8}-\d{6}-[0-9a-f]{4})", r.stdout).group(1)
        runner = re.search(r"'" + job + r"\.run\.ps1'\), \[Convert\]::FromBase64String\('([^']*)'",
                           self.sent()).group(1)
        self.assertIn(".ps1') -Final *>&1", base64.b64decode(runner).decode("utf-8-sig"))

    def test_detach_is_denylist_checked(self):
        r = self.sc("run", "PC-ONE", "Restart-Computer", "--detach")
        self.assertEqual(r.returncode, sc.EXIT_REFUSED)
        self.assertEqual(self.stub.commands, [])

    def test_detach_refuses_unsafe_folder(self):
        self.stub.responder = lambda sid, cmd: "SC_JOB_UNSAFE owner S-1-5-21-1-2-3-1001"
        r = self.sc("run", "PC-ONE", "Get-Date", "--detach")
        self.assertEqual(r.returncode, sc.EXIT_ERROR)
        self.assertIn("tamper", r.stderr)

    def test_job_finished(self):
        self.stub.responder = lambda sid, cmd: ("SC_JOB_STATE finished\nSC_JOB_EXIT 4\n"
                                                "SC_JOB_LOGSIZE 11\nSC_JOB_LOG\nline1\nline2")
        r = self.sc("job", "PC-ONE", "sc-20260101-120000-ab12")
        self.assertEqual(r.returncode, 4)
        self.assertIn("finished (exit 4)", r.stdout)
        self.assertIn("line2", r.stdout)

    def test_job_id_validated(self):
        r = self.sc("job", "PC-ONE", "../../evil")
        self.assertEqual(r.returncode, sc.EXIT_USAGE)
        self.assertEqual(self.stub.commands, [])

    def test_job_cleanup_busy(self):
        self.stub.responder = lambda sid, cmd: "SC_JOB_BUSY"
        r = self.sc("job", "PC-ONE", "sc-20260101-120000-ab12", "--cleanup")
        self.assertEqual(r.returncode, sc.EXIT_USAGE)


class TestAudit(Base):
    def test_audit_has_hash_not_text(self):
        secret_cmd = "net use Z: \\\\srv\\share Sup3rS3cret /user:someone"
        self.sc("run", "PC-ONE", secret_cmd)
        with open(self.audit, encoding="utf-8") as f:
            rec = json.loads(f.readlines()[-1])
        self.assertEqual(rec["sha256"], hashlib.sha256(secret_cmd.encode()).hexdigest())
        self.assertEqual(rec["session"], SID_A)
        self.assertEqual(rec["status"], "ok")
        with open(self.audit, encoding="utf-8") as f:
            self.assertNotIn("Sup3rS3cret", f.read())

    def test_audit_off(self):
        self.sc("run", "PC-ONE", "hostname", env={"SC_AUDIT_LOG": "off"})
        self.assertFalse(os.path.exists(self.audit))


class TestUnits(unittest.TestCase):
    def test_split_exit(self):
        self.assertEqual(sc.split_exit("a\nb\n__SC_EXIT__=7\n"), ("a\nb", 7))
        self.assertEqual(sc.split_exit("no marker"), ("no marker", None))

    def test_ps_args(self):
        self.assertEqual(sc.ps_args(["-Final", "-Name", "a b", "-1", "x’y", "$env:X"]),
                         "-Final -Name 'a b' '-1' 'x’’y' '$env:X'")

    def test_split_script_args(self):
        self.assertEqual(sc.split_script_args(["a", "--", "-x", "--"]), (["a"], ["-x", "--"]))
        self.assertEqual(sc.split_script_args(["a"]), (["a"], []))

    def test_quote(self):
        self.assertEqual(sc.q("O'BRIEN"), "'O''BRIEN'")

    def test_parse_targets(self):
        self.assertEqual(sc.parse_targets("a, b,,A  c"), ["a", "b", "c"])

    def test_load_config_sops(self):
        plain = {"url": "https://x.example", "extension_id": "e", "auth_secret": "s"}
        enc = {"url": "https://x.example", "extension_id": "ENC[x]", "auth_secret": "ENC[y]",
               "sops": {"mac": "ENC[z]", "age": []}}
        d = tempfile.mkdtemp()
        try:
            p_plain, p_enc = os.path.join(d, "plain.json"), os.path.join(d, "enc.json")
            for p, c in ((p_plain, plain), (p_enc, enc)):
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(c, f)
            ran = subprocess.CompletedProcess([], 0, json.dumps(plain).encode(), b"")
            with patch.object(sc.shutil, "which", return_value="sops"),                     patch.object(sc.subprocess, "run", return_value=ran) as run:
                self.assertEqual(sc.load_config(p_plain), plain)
                run.assert_not_called()
                self.assertEqual(sc.load_config(p_enc), plain)
                self.assertEqual(run.call_args[0][0][:2], ["sops", "decrypt"])
            bad = subprocess.CompletedProcess([], 1, b"", b"no identity matched")
            with patch.object(sc.shutil, "which", return_value="sops"),                     patch.object(sc.subprocess, "run", return_value=bad),                     redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                sc.load_config(p_enc)
            self.assertIn("no identity matched", err.getvalue())
            with patch.object(sc.shutil, "which", return_value=None),                     redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                sc.load_config(p_enc)
            self.assertIn("not installed", err.getvalue())
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
