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
        self.env.pop("AGENDA_PROJECT", None)
        self.core = load_core()
        self.core.configure(data_dir=lambda: self.dir, setting=lambda k: None)

    def tearDown(self):
        os.chmod(self.dir, 0o755) if self.dir.exists() else None
        self.tmp.cleanup()

    def run_bin(self, *args, stdin="", env=None):
        return subprocess.run([sys.executable, str(BIN), *args], input=stdin, capture_output=True,
                              text=True, env=env or self.env, timeout=30, cwd=ROOT)  # the plugin folder: personal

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
        ids = iter(["aaaa", "aaaa", "bbbb"])
        with mock.patch.object(self.core.secrets, "token_hex", side_effect=lambda n: next(ids) if n == 2 else os.urandom(n).hex()):
            self.assertEqual(self.add(), "aaaa")
            self.assertEqual(self.add(), "bbbb")

    def test_arguments_are_validated(self):
        h = self.core.handle
        self.assertTrue(h({"action": "add", "text": 5, "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertTrue(h({"action": "add", "text": "   ", "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertTrue(h({"action": "nope"}).startswith("error:"))
        self.assertTrue(h(None).startswith("error:"))
        self.assertTrue(h({"action": "add", "text": "x", "when": "+1h", "context": "c", "owner": "bob"}).startswith("error:"))


    def test_reused_short_id_still_archives_both(self):
        ids = iter(["aaaa", "aaaa"])
        with mock.patch.object(self.core.secrets, "token_hex", side_effect=lambda n: next(ids) if n == 2 else os.urandom(n).hex()):
            for text in ("first", "second"):
                self.add(text)
                self.assertEqual(self.core.handle({"action": "done", "id": "aaaa"}), "done [aaaa] archived")
        self.assertEqual(len((self.dir / "archive.jsonl").read_text().splitlines()), 2)

    def test_partial_archive_tail_does_not_swallow_the_next_close(self):
        iid = self.add("kept")
        (self.dir / "archive.jsonl").write_text('{"id": "dead", "text": "cut')
        self.core.handle({"action": "done", "id": iid})
        self.assertIn("kept", self.core.handle({"action": "search", "query": "kept"}))

    def test_failed_close_is_rolled_back_so_later_edits_count(self):
        iid = self.add("old text")
        with mock.patch.object(self.core, "_save", side_effect=OSError(28, "No space left on device")):
            self.assertTrue(self.core.handle({"action": "done", "id": iid}).startswith("error:"))
        self.assertFalse((self.dir / "archive.jsonl").exists())
        self.core.handle({"action": "edit", "id": iid, "text": "new text"})
        self.core.handle({"action": "drop", "id": iid, "note": "moot"})
        recs = [json.loads(l) for l in (self.dir / "archive.jsonl").read_text().splitlines()]
        self.assertEqual([(r["text"], r["status"]) for r in recs], [("new text", "dropped")])

    def legacy(self, iid, text, created):
        return {"id": iid, "text": text, "owner": "me", "created": created, "when": created, "context": "c",
                "history": [[created, "added", ""]]}

    def test_legacy_item_with_a_reused_id_is_still_archived(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        old = {**self.legacy("aaaa", "first", t), "status": "done", "closed": t, "note": ""}
        old["history"].append([t, "done", ""])
        (self.dir / "archive.jsonl").write_text(json.dumps(old) + "\n")
        (self.dir / "open.json").write_text(json.dumps([self.legacy("aaaa", "second", t)]))
        self.assertEqual(self.core.handle({"action": "done", "id": "aaaa"}), "done [aaaa] archived")
        self.assertEqual([r["text"] for r in self.core._records()], ["first", "second"])
        self.assertEqual(self.items(), [])

    def test_interrupted_legacy_close_is_not_closed_twice(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        item = self.legacy("abcd", "shipped", t)
        rec = {**item, "status": "done", "closed": t, "note": "shipped", "history": item["history"] + [[t, "done", "shipped"]]}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")  # 1.0 appended, then died
        (self.dir / "open.json").write_text(json.dumps([item]))
        self.assertTrue(self.core.handle({"action": "drop", "id": "abcd", "note": "cancelled"}).startswith("no open item"))
        self.assertEqual([r["note"] for r in self.core._records()], ["shipped"])

    def test_reused_id_with_a_different_client_is_not_taken_for_a_closed_copy(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        a = {**self.legacy("abcd", "Submit invoice", t), "context": "client A"}
        rec = {**a, "status": "done", "closed": t, "note": "", "history": a["history"] + [[t, "done", ""]]}
        b = {**self.legacy("abcd", "Submit invoice", t), "context": "client B", "owner": "user"}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")
        (self.dir / "open.json").write_text(json.dumps([b]))
        self.assertTrue(self.core.handle({"action": "edit", "id": "abcd", "text": "Submit invoice B"}).startswith("edited"))
        self.assertEqual(self.items()[0]["context"], "client B")

    def test_same_details_but_a_different_alarm_is_a_different_item(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        a = {**self.legacy("abcd", "Submit invoice", t), "wake_id": "cron:aaaaaaaaaaaa"}
        rec = {**a, "status": "done", "closed": t, "note": "", "history": a["history"] + [[t, "done", ""]]}
        b = {**self.legacy("abcd", "Submit invoice", t), "wake_id": "cron:bbbbbbbbbbbb"}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")
        (self.dir / "open.json").write_text(json.dumps([b]))
        self.assertTrue(self.core.handle({"action": "edit", "id": "abcd", "text": "x"}).startswith("edited"))

    def test_adopted_items_alarm_is_queued_for_cancel(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"cron:aaaaaaaaaaaa"}))
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        a = {**self.legacy("abcd", "x", t), "wake_id": "cron:aaaaaaaaaaaa"}
        rec = {**a, "status": "done", "closed": t, "note": "", "history": a["history"] + [[t, "done", ""]]}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")
        (self.dir / "open.json").write_text(json.dumps([a]))
        self.add("other")
        self.assertEqual([e["id"] for e in json.loads((self.dir / "cancels.json").read_text())], ["cron:aaaaaaaaaaaa"])

    def test_close_waiting_for_the_archive_is_searchable(self):
        iid = self.add("pending close")
        items = self.items()
        items[0].update(status="done", closed=items[0]["created"], note="outcome here")
        (self.dir / "open.json").write_text(json.dumps(items))
        self.assertIn("outcome here", self.core.handle({"action": "search", "query": "pending"}))
        self.assertIn("waiting to move to the archive", self.core.handle({"action": "list"}))

    def test_close_committed_before_a_crash_is_final_and_finishes_later(self):
        iid = self.add("shipped item")
        items = self.items()
        items[0].update(status="done", closed=items[0]["created"], note="shipped")
        (self.dir / "open.json").write_text(json.dumps(items))  # crashed right after the commit
        self.assertTrue(self.core.handle({"action": "drop", "id": iid, "note": "cancelled"}).startswith("no open item"))
        self.assertEqual(self.core.handle({"action": "list"}), "agenda empty")
        self.add("other")
        recs = list(self.core._records())
        self.assertEqual([(r["text"], r["status"], r["note"]) for r in recs], [("shipped item", "done", "shipped")])

    def test_crash_between_archive_and_save_does_not_duplicate(self):
        iid = self.add("once")
        items = self.items()
        items[0].update(status="done", closed=items[0]["created"], note="")
        (self.dir / "open.json").write_text(json.dumps(items))
        (self.dir / "archive.jsonl").write_text(json.dumps(items[0]) + "\n")  # appended, then crashed
        self.add("other")
        self.assertEqual(len(list(self.core._records())), 1)

    def test_torn_utf8_tail_and_line_separator(self):
        iid = self.add("caf\u00e9 \u2028 note")
        (self.dir / "archive.jsonl").write_bytes('{"id": "dead", "text": "caf\u00e9'.encode()[:-1])
        self.core.handle({"action": "done", "id": iid})
        self.assertIn("note", self.core.handle({"action": "search", "query": "note"}))

    def test_bad_bytes_and_bad_fields_are_store_errors(self):
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_bytes(b"[\xff]")
        self.assertTrue(self.core.handle({"action": "list"}).startswith("error:"))
        self.assertEqual(self.run_bin("hook", "text", "s").returncode, 0)
        t = datetime.now(timezone.utc).isoformat()
        (self.dir / "open.json").write_text(json.dumps([{**self.legacy("abcd", "x", t), "history": None}]))
        self.assertTrue(self.core.handle({"action": "edit", "id": "abcd", "text": "y"}).startswith("error:"))

    def test_bad_seen_entries_are_ignored(self):
        self.add()
        h = self.core.hashlib.sha1(self.core.due_now()[0].encode()).hexdigest()[:10]
        (self.dir / "seen.json").write_text('{"s": 5, "t": {"h": 1}, "u": {"h": "%s", "t": 1%s}}' % (h, "0" * 400))
        r = self.run_bin("hook", "text", "u")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[agenda]", r.stdout)

    def test_malformed_record_is_an_error_and_hooks_survive(self):
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_text('[{"id": "bad", "when": 123}]')
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertEqual((self.dir / "open.json").read_text(), '[{"id": "bad", "when": 123}]')
        self.assertEqual(self.run_bin("hook", "text", "s").returncode, 0)

    def test_huge_duration_is_a_validation_error(self):
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+99999999999d", "context": "c"}).startswith("error:"))

    def test_busy_store_gives_up_with_an_error(self):
        self.add()
        with open(self.dir / ".lock", "a") as f, mock.patch.object(self.core, "LOCK_WAIT", 0.2):
            self.core.fcntl.flock(f, self.core.fcntl.LOCK_EX)
            self.assertIn("busy", self.core.handle({"action": "list"}))


class FakeAlarms:
    def __init__(self, cancel_error=None, fail_ids=()):
        self.cancel_error, self.fail_ids, self.cancelled, self.n = cancel_error, set(fail_ids), [], 0
        self.off = False

    def set(self, when, prompt):
        if self.off:
            return None, ""
        self.n += 1
        return f"w{self.n}", ""

    def cancel(self, wid, deadline=None):
        self.cancelled.append(wid)
        return "exit 1" if wid in self.fail_ids else self.cancel_error


class Alarms(Store):
    def test_failed_cancel_keeps_the_alarm_id(self):
        self.core.configure(alarms=FakeAlarms(cancel_error="exit 1"))
        iid = self.add(remind_at="+30m")
        out = self.core.handle({"action": "done", "id": iid})
        self.assertIn("alarm w1 may still fire", out)
        rec = json.loads((self.dir / "archive.jsonl").read_text())
        self.assertEqual(rec["stale_alarms"], ["w1"])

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

    def test_replaced_alarm_that_wont_cancel_is_kept_and_retried(self):
        alarms = FakeAlarms(fail_ids={"w1"})
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.assertIn("alarm w1 may still fire", self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"}))
        self.assertEqual(self.items()[0]["stale_alarms"], ["w1"])
        out = self.core.handle({"action": "done", "id": iid})
        self.assertIn("alarm w1 may still fire", out)
        rec = json.loads((self.dir / "archive.jsonl").read_text())
        self.assertEqual(rec["stale_alarms"], ["w1"])
        self.assertNotIn("wake_id", rec)
        self.assertEqual(alarms.cancelled, ["w1", "w1", "w2"])

    def failing_save_after(self, n):
        real, calls = self.core._save, []
        def save(items):
            calls.append(1)
            if len(calls) > n:
                raise OSError(28, "No space left on device")
            real(items)
        return mock.patch.object(self.core, "_save", side_effect=save)

    def test_no_alarm_is_set_when_the_item_cannot_be_saved(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        with self.failing_save_after(0):
            out = self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "remind_at": "+30m"})
        self.assertTrue(out.startswith("error:"))
        self.assertEqual(alarms.n, 0)

    def test_alarm_is_taken_back_when_its_id_cannot_be_saved(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        with self.failing_save_after(1):
            out = self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "remind_at": "+30m"})
        self.assertTrue(out.startswith("error:"))
        self.assertEqual(alarms.cancelled, ["w1"])
        self.assertEqual(self.items()[0]["text"], "x")  # the item itself was saved first

    def test_alarm_prompt_says_to_check_the_agenda_first(self):
        prompts = []
        class Recorder(FakeAlarms):
            def set(self, when, prompt):
                prompts.append(prompt)
                return super().set(when, prompt)
        self.core.configure(alarms=Recorder())
        iid = self.add(remind_at="+30m")
        tok = self.items()[0]["remind_token"]
        self.assertIn(f"act only if [{iid}] is still open and its line shows '#{tok}'", prompts[0])
        self.assertIn(f"#{tok}", self.core.handle({"action": "list"}))
        self.core.configure(setting=lambda k: "America/New_York" if k == "timezone" else None)
        self.assertIn(f"#{tok}", self.core.handle({"action": "list"}))  # a zone change doesn't break the match

    def test_a_superseded_or_retired_reminder_no_longer_matches(self):
        self.core.configure(alarms=FakeAlarms())
        iid = self.add(remind_at="+30m")
        first = self.items()[0]["remind_token"]
        self.core.handle({"action": "edit", "id": iid, "remind_at": "+30m"})  # same time, new schedule
        self.assertNotIn(f"#{first}", self.core.handle({"action": "list"}))
        self.core.handle({"action": "snooze", "id": iid})
        self.assertNotIn("| reminder", self.core.handle({"action": "list"}))

    def test_interrupted_reminder_is_reported_and_still_shown(self):
        self.core.configure(alarms=FakeAlarms())
        iid = self.add()
        items = self.items()
        items[0].update(remind_at=items[0]["when"], alarm_pending=True)  # died after planning it
        (self.dir / "open.json").write_text(json.dumps(items))
        self.assertIn("reminder", self.core.handle({"action": "list"}))
        self.assertIn("was interrupted", self.core.handle({"action": "add", "text": "y", "when": "+1h", "context": "c"}))
        self.assertNotIn("alarm_pending", self.items()[0])
        self.assertEqual(self.items()[0]["remind_at"], items[0]["when"])

    def test_close_and_snooze_cancel_nothing_until_saved(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        with mock.patch.object(self.core, "_save", side_effect=OSError(28, "No space left on device")):
            self.assertTrue(self.core.handle({"action": "done", "id": iid}).startswith("error:"))
            self.assertTrue(self.core.handle({"action": "snooze", "id": iid}).startswith("error:"))
        self.assertEqual(alarms.cancelled, [])
        self.assertEqual(self.items()[0]["wake_id"], "w1")

    def test_failed_take_back_names_the_alarm(self):
        self.core.configure(alarms=FakeAlarms(cancel_error="exit 1"))
        with self.failing_save_after(1):
            out = self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "remind_at": "+30m"})
        self.assertIn("w1", out)
        self.assertIn("by hand", out)

    def test_cleanup_failure_after_commit_is_a_note_not_an_error(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        with self.failing_save_after(2):  # the edit and the new alarm id are saved; tidying up isn't
            out = self.core.handle({"action": "edit", "id": iid, "text": "new", "remind_at": "+1h"})
        self.assertTrue(out.startswith("edited"), out)
        self.assertIn("next change", out)
        self.assertEqual(self.items()[0]["text"], "new")

    def test_closed_items_alarm_is_retried_until_it_cancels(self):
        alarms = FakeAlarms(fail_ids={"w1"})
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.assertIn("may still fire", self.core.handle({"action": "done", "id": iid}))
        self.assertEqual([e["id"] for e in json.loads((self.dir / "cancels.json").read_text())], ["w1"])
        self.add("other")  # still failing: stays queued
        self.assertTrue((self.dir / "cancels.json").exists())
        alarms.fail_ids.clear()
        self.add("another")
        self.assertFalse((self.dir / "cancels.json").exists())
        self.assertEqual(alarms.cancelled.count("w1"), 3)

    def test_queued_cancel_gives_up_after_the_limit(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"w1"}))
        iid = self.add(remind_at="+30m")
        self.core.handle({"action": "done", "id": iid})
        out = ""
        for n in range(self.core.RETRY_MAX):
            out = self.core.handle({"action": "add", "text": f"x{n}", "when": "+1h", "context": "c"})
            if "gave up" in out:
                break
        self.assertIn("gave up cancelling alarm w1", out)
        self.assertFalse((self.dir / "cancels.json").exists())

    def test_skipped_retries_are_not_counted(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"w1"}))
        iid = self.add(remind_at="+30m")
        with mock.patch.object(self.core, "CALL_BUDGET", -1):
            self.core.handle({"action": "done", "id": iid})
            for n in range(self.core.RETRY_MAX + 2):
                self.core.handle({"action": "add", "text": f"x{n}", "when": "+1h", "context": "c"})
        self.assertEqual(json.loads((self.dir / "cancels.json").read_text())[0]["tries"], 0)

    def test_misshapen_queue_is_kept_not_overwritten(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"w2"}))
        self.dir.mkdir(parents=True)
        (self.dir / "cancels.json").write_text('{"id": "w1", "item": "x", "tries": 1}')
        iid = self.add(remind_at="+30m")
        self.core.handle({"action": "done", "id": iid})
        self.assertEqual((self.dir / "cancels.json").read_text(), '{"id": "w1", "item": "x", "tries": 1}')
        self.assertEqual(self.items()[0]["status"], "done")  # committed; finishes once the file is fixed

    def test_interrupted_replacement_retires_the_old_alarm(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        items = self.items()
        items[0].update(remind_token="new123", alarm_pending=True)  # died while replacing w1
        (self.dir / "open.json").write_text(json.dumps(items))
        self.add("other")
        self.assertIn("w1", alarms.cancelled)
        self.assertEqual(self.items()[0]["remind_token"], "new123")

    def test_out_of_time_alarms_wait_for_the_next_call(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        with mock.patch.object(self.core, "CALL_BUDGET", -1):
            self.assertIn("not tried yet", self.core.handle({"action": "snooze", "id": iid}))
        self.assertEqual(self.items()[0]["stale_alarms"], ["w1"])
        self.core.handle({"action": "edit", "id": iid, "text": "y"})
        self.assertNotIn("stale_alarms", self.items()[0])

    def test_hermes_cli_is_pinned_to_the_profile(self):
        spec = importlib.util.spec_from_file_location("ha", ROOT / "core" / "hermes_alarms.py")
        ha = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ha)
        log = Path(self.tmp.name) / "argv.log"
        fake = Path(self.tmp.name) / "pinbin"
        fake.mkdir()
        (fake / "hermes").write_text(f'#!/bin/sh\necho "$*" >> {log}\necho cancelled\n')
        (fake / "hermes").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{fake}:{os.environ['PATH']}"}):
            ha.HermesAlarms(home=lambda: "/h").cancel("0123456789ab@/h/.hermes")
            ha.HermesAlarms(home=lambda: "/h").cancel("0123456789ab@/h/.hermes/profiles/work")
        lines = log.read_text().splitlines()
        self.assertTrue(lines[0].startswith("-p default wake cancel"), lines)
        self.assertTrue(lines[1].startswith("wake cancel"), lines)

    def test_untagged_alarm_is_looked_for_in_every_profile(self):
        spec = importlib.util.spec_from_file_location("ha", ROOT / "core" / "hermes_alarms.py")
        ha = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ha)
        root = Path(self.tmp.name) / "hroot"
        (root / "profiles" / "work").mkdir(parents=True)  # no config.yaml: Hermes still runs cron/wake here
        log = Path(self.tmp.name) / "u.log"
        env = self.fake_hermes(f'echo "$HERMES_HOME" >> {log}\n'
                               f'[ "$HERMES_HOME" = "{root}/profiles/work" ] && echo cancelled || echo "no such wake"\n')
        with mock.patch.dict(os.environ, env):
            a = ha.HermesAlarms(home=lambda: str(root), cancel_only=True)
            self.assertIsNone(a.cancel("0123456789ab"))
            self.assertEqual(log.read_text().split(), [str(root), f"{root}/profiles/work"])
        env = self.fake_hermes("echo 'wake is not a hermes command' >&2; exit 1\n")
        with mock.patch.dict(os.environ, env):
            self.assertIsNotNone(a.cancel("0123456789ab"))  # can't confirm: keep the id

    def test_reschedule_with_reminders_off_says_the_old_alarm_stands(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        alarms.off = True
        self.assertIn("earlier alarm still stands", self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"}))

    def fake_hermes(self, body):
        fake = Path(self.tmp.name) / "fakebin"
        fake.mkdir(exist_ok=True)
        (fake / "hermes").write_text('#!/bin/sh\n[ "$1" = -p ] && shift 2\n' + body)
        (fake / "hermes").chmod(0o755)
        return {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}

    def test_hermes_alarms_cancel_in_the_profile_that_set_them(self):
        spec = importlib.util.spec_from_file_location("ha", ROOT / "core" / "hermes_alarms.py")
        ha = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ha)
        log = Path(self.tmp.name) / "h.log"
        env = self.fake_hermes(f'echo "$HERMES_HOME $*" >> {log}\n'
                               'case "$1 $2" in "wake add") echo "wake 0123456789ab at x: t";; '
                               '"wake cancel") [ "$HERMES_HOME" = /p/a ] && echo cancelled || echo "profile not found" >&2; exit 1;; esac\n')
        with mock.patch.dict(os.environ, env):
            a = ha.HermesAlarms(home=lambda: "/p/a")
            wid, _ = a.set(datetime(2026, 5, 12, 12, 0, tzinfo=timezone(timedelta(hours=9))), "x")
            self.assertEqual(wid, "0123456789ab@/p/a")
            self.assertIn("wake add 2026-05-12T12:00+09:00", log.read_text())  # the zone travels with the time
            b = ha.HermesAlarms(home=lambda: "/p/b", cancel_only=True)
            self.assertIsNone(b.cancel(wid))
            self.assertEqual(log.read_text().splitlines()[-1].split()[0], "/p/a")
            self.assertEqual(b.cancel("0123456789ab"), "profile not found")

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

    def test_snooze_that_ended_between_turns_is_fresh(self):
        iid = self.add()
        self.assertTrue(self.core.due_now("s")[1])
        items = self.items()
        items[0]["snooze_until"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.dir / "open.json").write_text(json.dumps(items))
        seen = json.loads((self.dir / "seen.json").read_text())
        seen["s"]["t"] -= 60
        (self.dir / "seen.json").write_text(json.dumps(seen))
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

    def test_mcp_checks_the_envelope_and_answers_batches(self):
        batch = [{"jsonrpc": "2.0", "id": 7, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"},
                 {"jsonrpc": "2.0", "id": 8, "method": "ping"}]
        out = self.mcp({"id": 1, "method": "tools/call", "params": {"name": "agenda", "arguments": {"action": "list"}}},
                       "\n", {"jsonrpc": "2.0", "id": {"x": 1}, "method": "ping"},
                       "\n", {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": 17},
                       "\n", batch,
                       "\n", {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                       "\n", batch)
        self.assertEqual(out[0]["error"]["code"], -32600)
        self.assertEqual(out[1]["error"]["code"], -32600)
        self.assertEqual(out[2]["error"]["code"], -32602)
        self.assertEqual(out[3]["error"]["code"], -32600)
        self.assertEqual([r["id"] for r in out[5]], [7, 8])

    def test_cli_rejects_unknown_and_reserved_options(self):
        self.assertNotEqual(self.run_bin("list", "--action", "drop").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when", "+1h", "--context", "c", "--typo").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when", "+2h", "--context", "--typo").returncode, 0)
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


def git(cwd, *args):
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   cwd=cwd, check=True, capture_output=True)


class Projects(Store):
    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name).resolve()
        self.a, self.b = base / "work" / "alpha", base / "work" / "beta"
        for d, url in ((self.a, "git@github.com:me/Alpha.git"), (self.b, None)):
            (d / "src").mkdir(parents=True)
            git(d, "init", "-q")
            if url:
                git(d, "remote", "add", "origin", url)
        self.A, self.B = self.core.project_of(self.a), self.core.project_of(self.b)

    def test_project_is_the_repo_by_remote_else_folder(self):
        self.assertEqual(self.A, ("project", "github.com/me/alpha", "Alpha"))
        self.assertEqual(self.B, ("project", str(self.b), "beta"))
        self.assertEqual(self.core.project_of(self.a / "src"), self.A)  # a subfolder is the same project
        clone = Path(self.tmp.name).resolve() / "elsewhere" / "alpha-copy"
        clone.mkdir(parents=True)
        git(clone, "init", "-q")
        git(clone, "remote", "add", "origin", "https://github.com/me/alpha")
        self.assertEqual(self.core.project_of(clone).key, self.A.key)  # https and ssh clones share a list
        git(self.b, "commit", "-q", "--allow-empty", "-m", "x")
        wt = Path(self.tmp.name).resolve() / "beta-wt"
        git(self.b, "worktree", "add", "-q", str(wt))
        self.assertEqual(self.core.project_of(wt), self.B)  # a worktree is its repo
        plain = Path(self.tmp.name).resolve() / "notes"
        plain.mkdir()
        self.assertEqual(self.core.project_of(plain), ("project", str(plain), "notes"))
        for none in (Path.home(), "/", Path(self.tmp.name) / "missing"):
            self.assertEqual(self.core.project_of(none), self.core.PERSONAL)

    def fill(self):
        self.add("alpha task", scope=self.A)
        self.add("beta task", scope=self.B)
        self.add("buy milk")
        self.add("alpha later", when="+3d", scope=self.A)

    def add(self, text="t", when="+1h", scope=None, **kw):
        out = self.core.handle({"action": "add", "text": text, "when": when, "context": "c", **kw}, scope=scope)
        self.assertTrue(out.startswith("added ["), out)
        return out[7:11]

    def test_a_project_sees_only_its_own_items(self):
        self.fill()
        text, _ = self.core.due_now("s", scope=self.A)
        self.assertIn("alpha task", text)
        self.assertNotIn("beta", text)
        self.assertNotIn("milk", text)
        self.assertTrue(text.startswith("[agenda] Alpha: 1 due"), text)
        out = self.core.handle({"action": "list"}, scope=self.A)
        self.assertIn("alpha later", out)
        self.assertNotIn("milk", out)
        self.assertNotIn("personal", out)  # nothing about other lists

    def test_personal_view_counts_projects(self):
        self.fill()
        text, _ = self.core.due_now("h")
        self.assertIn("buy milk", text)
        self.assertNotIn("alpha task", text)
        self.assertIn("Also due in projects: Alpha 1, beta 1", text)
        out = self.core.handle({"action": "list"})
        self.assertIn("Projects: Alpha 2, beta 1 open", out)
        self.assertNotIn("alpha task", out)

    def test_only_project_items_due_gives_one_count_line_then_unchanged(self):
        self.add("alpha task", scope=self.A)
        text, fresh = self.core.due_now("h")
        self.assertTrue(fresh)
        self.assertTrue(text.startswith("[agenda] nothing personal due; due within 24h in projects: Alpha 1"), text)
        text, fresh = self.core.due_now("h")
        self.assertFalse(fresh)
        self.assertIn("unchanged", text)

    def test_ids_work_from_any_project(self):
        iid = self.add("beta task", scope=self.B)
        self.assertTrue(self.core.handle({"action": "done", "id": iid}, scope=self.A).startswith("done"))

    def test_project_argument(self):
        self.fill()
        out = self.core.handle({"action": "list", "project": "all"})
        self.assertIn("(Alpha) alpha task", out)
        self.assertIn("(beta) beta task", out)
        out = self.core.handle({"action": "list", "project": "alpha"})  # by name, as Hermes would ask
        self.assertIn("alpha later", out)
        self.assertNotIn("milk", out)
        out = self.core.handle({"action": "list", "project": str(self.b / "src")}, scope=self.A)  # by path
        self.assertIn("beta task", out)
        self.assertNotIn("alpha", out)
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "project": "all"}).startswith("error"))
        self.assertTrue(self.core.handle({"action": "list", "project": "/no/such/dir"}).startswith("error"))
        iid = self.add("move me", scope=self.A)
        self.core.handle({"action": "edit", "id": iid, "project": "personal"})
        self.assertIn("move me", self.core.handle({"action": "list"}))

    def test_a_project_named_by_hand_joins_the_repo(self):
        self.add("from hermes", project="Alpha")  # no Alpha items yet: a name-only project
        self.add("from hermes 2", project="gamma")
        self.assertIn("from hermes", self.core.handle({"action": "list"}, scope=self.A))
        self.assertNotIn("from hermes 2", self.core.handle({"action": "list"}, scope=self.A))

    def test_search_covers_every_project(self):
        iid = self.add("alpha task", scope=self.A)
        self.core.handle({"action": "done", "id": iid, "note": "ok"}, scope=self.A)
        self.assertIn("done (Alpha): alpha task", self.core.handle({"action": "search", "query": "alpha"}))
        self.assertEqual(self.core.handle({"action": "search", "query": "alpha", "project": "personal"}), "no archived match")

    def test_hooks_use_the_agents_working_directory(self):
        self.fill()
        cases = [("claude", {"session_id": "c", "cwd": str(self.a / "src")}, lambda o: o["hookSpecificOutput"]["additionalContext"]),
                 ("copilot", {"sessionId": "p", "workingDirectory": str(self.a)}, lambda o: o["additionalContext"]),
                 ("agy", {"conversationId": "g", "cwd": str(ROOT), "workspacePaths": [str(self.a)]},
                  lambda o: o["injectSteps"][0]["systemMessage"]["systemMessage"]),
                 ("cursor", {"conversation_id": "u", "workspace_roots": [f"file://{self.a}"]}, lambda o: o["additional_context"])]
        for host, data, get in cases:
            text = get(json.loads(self.run_bin("hook", host, stdin=json.dumps(data)).stdout))
            self.assertIn("alpha task", text, host)
            self.assertNotIn("milk", text, host)
        out = self.run_bin("hook", "text", "--cwd", str(self.b)).stdout
        self.assertIn("beta task", out)
        self.assertNotIn("alpha", out)

    def test_cli_and_call_default_to_the_current_project(self):
        self.fill()
        r = subprocess.run([sys.executable, str(BIN), "list"], cwd=self.b, capture_output=True, text=True, env=self.env)
        self.assertIn("beta task", r.stdout)
        self.assertNotIn("milk", r.stdout)
        r = self.run_bin("call", '{"action": "list"}', env={**self.env, "AGENDA_PROJECT": str(self.a)})
        self.assertIn("alpha task", r.stdout)
        self.assertNotIn("beta", r.stdout)

    def test_mcp_asks_the_client_for_its_roots(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {"roots": {}}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": "agenda-roots", "result": {"roots": [{"uri": f"file://{self.a}", "name": "a"}]}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "agenda", "arguments": {"action": "add", "text": "via mcp", "when": "+1h", "context": "c"}}}]
        r = self.run_bin("mcp", stdin="\n".join(json.dumps(m) for m in msgs) + "\n")
        out = [json.loads(l) for l in r.stdout.splitlines()]
        self.assertEqual(out[1], {"jsonrpc": "2.0", "id": "agenda-roots", "method": "roots/list"})
        self.assertIn("to Alpha", out[2]["result"]["content"][0]["text"])
        self.assertEqual(self.items()[0]["project"], "github.com/me/alpha")

    def test_tool_description_says_whether_to_pass_project(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        ask = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}

        def desc(env=None, caps=None):
            i = json.loads(json.dumps(init))
            if caps:
                i["params"]["capabilities"] = caps
            r = self.run_bin("mcp", stdin=json.dumps(i) + "\n" + json.dumps(ask) + "\n", env=env)
            return json.loads(r.stdout.splitlines()[-1])["result"]["tools"][0]["description"]
        self.assertIn("pass `project` = the absolute path", desc())  # started in the plugin folder, as Codex does
        self.assertIn("here Alpha, and you see only", desc(env={**self.env, "AGENDA_PROJECT": str(self.a)}))
        roots = desc(caps={"roots": {}})
        self.assertIn("don't pass `project`", roots)
        self.assertNotIn("absolute path", roots)
        self.assertNotIn("absolute path", self.core.SCHEMA["description"])  # Hermes: personal, by name

    def test_mcp_in_its_own_plugin_folder_is_personal(self):
        r = subprocess.run([sys.executable, str(BIN), "call", '{"action": "add", "text": "x", "when": "+1h", "context": "c"}'],
                           cwd=ROOT, capture_output=True, text=True, env=self.env)
        self.assertIn("(personal)", r.stdout)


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
