"""Regression tests for the shared core and bin/agenda. Stdlib only: python3 -m unittest discover tests"""
import importlib.util, json, os, stat, subprocess, sys, tempfile, unittest
from unittest import mock
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agenda"


def load_core():
    spec = importlib.util.spec_from_file_location("agenda_core_test", ROOT / "core" / "agenda.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "agenda"
        self.env = {**os.environ, "AGENDA_DIR": str(self.dir), "HERMES_HOME": str(Path(self.tmp.name) / "hermes")}
        self.core = load_core()
        self.core.configure(data_dir=lambda: self.dir, setting=lambda k: None)

    def tearDown(self):
        os.chmod(self.dir, 0o755) if self.dir.exists() else None
        self.tmp.cleanup()

    def run_bin(self, *args, stdin="", env=None):
        return subprocess.run([sys.executable, str(BIN), *args], input=stdin, capture_output=True,
                              text=True, env=env or self.env, timeout=30)

    def add(self, text="t", when="+1h", **kw):
        out = self.core.handle({"action": "add", "text": text, "when": when, "context": "c", **kw})
        self.assertTrue(out.startswith("added ["), out)
        return out[7:11]

    def items(self):
        return json.loads((self.dir / "open.json").read_text())


class StoreSafety(Store):
    def test_corrupt_store_is_an_error_and_untouched(self):
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_text('[{"id": "ab')
        self.assertTrue(self.core.handle({"action": "list"}).startswith("error:"))
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertEqual((self.dir / "open.json").read_text(), '[{"id": "ab')
        self.assertEqual(self.core.due_now("s"), (None, False))

    def test_list_does_not_create_the_store(self):
        self.assertEqual(self.core.handle({"action": "list"}), "agenda empty")
        self.assertFalse(self.dir.exists())

    def test_read_only_store_still_lists(self):
        self.add("readable")
        os.chmod(self.dir / ".lock", stat.S_IRUSR)
        os.chmod(self.dir, stat.S_IRUSR | stat.S_IXUSR)
        self.assertIn("readable", self.core.handle({"action": "list"}))
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c"}).startswith("error:"))

    def test_close_is_idempotent_after_a_failed_save(self):
        iid = self.add()
        real = self.core._save
        self.core._save = lambda items: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        self.assertTrue(self.core.handle({"action": "done", "id": iid}).startswith("error:"))
        self.core._save = real
        self.assertEqual(self.core.handle({"action": "done", "id": iid}), f"done [{iid}] archived")
        lines = (self.dir / "archive.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(self.items(), [])

    def test_ids_are_unique(self):
        with mock.patch.object(self.core.secrets, "token_hex", side_effect=["aaaa", "aaaa", "bbbb"]):
            self.assertEqual(self.add(), "aaaa")
            self.assertEqual(self.add(), "bbbb")

    def test_arguments_are_validated(self):
        h = self.core.handle
        self.assertTrue(h({"action": "add", "text": 5, "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertTrue(h({"action": "add", "text": "   ", "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertTrue(h({"action": "nope"}).startswith("error:"))
        self.assertTrue(h(None).startswith("error:"))
        self.assertTrue(h({"action": "add", "text": "x", "when": "+1h", "context": "c", "owner": "bob"}).startswith("error:"))


class FakeAlarms:
    def __init__(self, cancel_error=None):
        self.cancel_error, self.cancelled, self.n = cancel_error, [], 0

    def set(self, when, prompt):
        self.n += 1
        return f"w{self.n}", ""

    def cancel(self, wid):
        self.cancelled.append(wid)
        return self.cancel_error


class Alarms(Store):
    def test_failed_cancel_keeps_the_alarm_id(self):
        self.core.configure(alarms=FakeAlarms(cancel_error="exit 1"))
        iid = self.add(remind_at="+30m")
        out = self.core.handle({"action": "done", "id": iid})
        self.assertIn("alarm w1 may still fire", out)
        rec = json.loads((self.dir / "archive.jsonl").read_text())
        self.assertEqual(rec["wake_id"], "w1")

    def test_cancel_drops_the_id(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.assertEqual(self.core.handle({"action": "done", "id": iid}), f"done [{iid}] archived")
        self.assertNotIn("wake_id", json.loads((self.dir / "archive.jsonl").read_text()))
        self.assertEqual(alarms.cancelled, ["w1"])

    def test_edit_without_alarms_keeps_the_old_alarm(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.core.configure(alarms=self.core.NoAlarms())
        out = self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"})
        self.assertIn("earlier alarm still stands", out)
        self.assertEqual(self.items()[0]["wake_id"], "w1")

    def test_edit_replaces_then_cancels(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"})
        self.assertEqual(self.items()[0]["wake_id"], "w2")
        self.assertEqual(alarms.cancelled, ["w1"])

    def test_bin_cancels_in_hermes_home_not_store_parent(self):
        fake = Path(self.tmp.name) / "fakebin"
        fake.mkdir()
        log = Path(self.tmp.name) / "hermes.log"
        (fake / "hermes").write_text(f'#!/bin/sh\necho "$HERMES_HOME $*" >> {log}\necho cancelled\n')
        (fake / "hermes").chmod(0o755)
        self.dir.mkdir(parents=True)
        when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="minutes")
        (self.dir / "open.json").write_text(json.dumps([{"id": "abcd", "text": "t", "owner": "me", "created": when,
                                                          "when": when, "context": "c", "wake_id": "0123456789ab"}]))
        env = {**self.env, "PATH": f"{fake}:{os.environ['PATH']}"}
        r = self.run_bin("done", "abcd", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(log.read_text().split()[0], self.env["HERMES_HOME"])


class DueList(Store):
    def test_sorted_by_instant_across_offsets(self):
        now = datetime.now(timezone.utc)
        items = []
        for n in range(6):
            t = (now + timedelta(hours=2 + n)).isoformat(timespec="minutes")
            items.append({"id": f"{n:04x}", "text": f"later{n}", "owner": "me", "created": t, "when": t, "context": "c"})
        early = (now + timedelta(hours=1)).astimezone(timezone(timedelta(hours=9))).isoformat(timespec="minutes")
        items.append({"id": "eeee", "text": "earliest", "owner": "me", "created": early, "when": early, "context": "c"})
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_text(json.dumps(items))
        text, _ = self.core.due_now()
        self.assertIn("earliest", text)

    def test_bad_max_tokens_falls_back(self):
        self.add()
        self.core.configure(setting=lambda k: "abc" if k == "max_tokens" else None)
        self.assertIsNotNone(self.core.due_now()[0])
        r = self.run_bin("hook", "text", env={**self.env, "AGENDA_MAX_TOKENS": "abc"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_output_stays_within_budget(self):
        for n in range(8):
            self.add(f"item {n} " + "x" * 100)
        self.core.configure(setting=lambda k: "80" if k == "max_tokens" else None)
        self.assertLessEqual(len(self.core.due_now()[0]), 80 * 4)

    def test_snoozed_item_coming_back_is_fresh(self):
        iid = self.add()
        self.assertTrue(self.core.due_now("s")[1])
        self.assertFalse(self.core.due_now("s")[1])
        self.core.handle({"action": "snooze", "id": iid, "until": "+30m"})
        self.assertEqual(self.core.due_now("s"), (self.core.CLEARED, True))
        self.assertEqual(self.core.due_now("s"), (None, False))
        self.core.handle({"action": "edit", "id": iid, "when": "+1h"})
        items = self.items()
        items[0].pop("snooze_until")
        (self.dir / "open.json").write_text(json.dumps(items))
        self.assertTrue(self.core.due_now("s")[1])

    def test_new_session_with_nothing_due_says_nothing(self):
        self.assertEqual(self.core.due_now("fresh"), (None, False))

    def test_parallel_hooks_keep_every_session(self):
        self.add()
        with ThreadPoolExecutor(16) as ex:
            list(ex.map(lambda n: self.run_bin("hook", "text", f"s{n}"), range(40)))
        self.assertEqual(len(json.loads((self.dir / "seen.json").read_text())), 40)


class Runner(Store):
    def mcp(self, *msgs):
        r = self.run_bin("mcp", stdin="".join(m if isinstance(m, str) else json.dumps(m) for m in msgs).replace("}{", "}\n{") + "\n")
        return [json.loads(l) for l in r.stdout.splitlines()]

    def test_mcp_survives_bad_messages(self):
        out = self.mcp("null\n", "not json\n",
                       {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "agenda", "arguments": {"action": "add", "text": 5}}},
                       "\n", {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(out[0]["error"]["code"], -32600)
        self.assertEqual(out[1]["error"]["code"], -32700)
        self.assertTrue(out[2]["result"]["isError"])
        self.assertEqual(out[3], {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_mcp_errors(self):
        out = self.mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}},
                       "\n", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "other"}},
                       "\n", {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "agenda", "arguments": {"action": "done", "id": "zzzz"}}})
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(out[1]["error"]["code"], -32602)
        self.assertTrue(out[2]["result"]["isError"])

    def test_cli_rejects_unknown_and_reserved_options(self):
        self.assertNotEqual(self.run_bin("list", "--action", "drop").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when", "+1h", "--context", "c", "--typo").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when").returncode, 0)
        self.assertEqual(self.run_bin("add", "x", "--when", "+1h", "--context", "c").returncode, 0)

    def test_call_exit_codes(self):
        self.assertEqual(self.run_bin("call", '{"action": "list"}').returncode, 0)
        self.assertEqual(self.run_bin("call", '{"action": "done", "id": "zzzz"}').returncode, 1)
        self.assertEqual(self.run_bin("call", "{").returncode, 1)

    def test_hook_replies(self):
        self.add("due soon")
        r = self.run_bin("hook", "claude", stdin=json.dumps({"session_id": "c1", "hook_event_name": "UserPromptSubmit"}))
        self.assertIn("due soon", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        r = self.run_bin("hook", "claude", stdin=json.dumps({"session_id": "c1", "hook_event_name": "UserPromptSubmit"}))
        self.assertEqual(r.stdout, "")
        r = self.run_bin("hook", "copilot", stdin=json.dumps({"sessionId": "p1"}))
        self.assertIn("due soon", json.loads(r.stdout)["additionalContext"])
        r = self.run_bin("hook", "agy", stdin=json.dumps({"conversationId": "a1"}))
        self.assertIn("due soon", json.loads(r.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])
        r = self.run_bin("hook", "cursor", stdin=json.dumps({"conversation_id": "u1"}))
        self.assertIn("due soon", json.loads(r.stdout)["additional_context"])


class Manifests(unittest.TestCase):
    def test_hook_commands_quote_the_plugin_root(self):
        claude = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
        copilot = json.loads((ROOT / "com.github.copilot" / "hooks" / "hooks.json").read_text())
        for cmd in (claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
                    copilot["hooks"]["userPromptSubmitted"][0]["command"]):
            self.assertTrue(cmd.startswith('"${'), cmd)

    def test_versions_match(self):
        versions = {json.loads((ROOT / p).read_text())["version"]
                    for p in ("plugin.json", "package.json", ".claude-plugin/plugin.json", ".cursor-plugin/plugin.json")}
        versions.add(next(l.split(":", 1)[1].strip().strip('"') for l in (ROOT / "plugin.yaml").read_text().splitlines() if l.startswith("version:")))
        self.assertEqual(len(versions), 1, versions)


if __name__ == "__main__":
    unittest.main()
