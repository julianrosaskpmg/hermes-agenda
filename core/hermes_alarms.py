"""Hermes alarms for agenda items: `hermes wake` (the wake plugin) or one-shot `hermes cron` jobs.

The Hermes adapter sets alarms with these. Other adapters use cancel_only=True: they can't set a
Hermes alarm, but closing an item from any agent still cancels the alarm Hermes set for it.
Alarm ids are "<wake id>@<Hermes home>" or "cron:<job id>@<Hermes home>", so an alarm is always
cancelled in the profile that set it. Ids from before 1.1 have no "@" and use the current home.
"""
import os, re, subprocess, time
from pathlib import Path


class HermesAlarms:
    def __init__(self, home, backend="wake", deliver="local", cron_blocked=lambda: False, cancel_only=False):
        """home: callable -> active Hermes home. backend ("wake" | "cron" | "off") and deliver: callable or str."""
        self.home, self.backend, self.deliver = home, backend, deliver
        self.cron_blocked, self.cancel_only = cron_blocked, cancel_only

    def _run(self, argv, home=None):
        """Run a hermes CLI command in a profile, by default the active one (the context-local home is
        not inherited by children). Hermes trusts HERMES_HOME only for a profiles/<name> dir; for a
        root home it follows the sticky active_profile instead, so pin that case with -p default.
        15s per command keeps a tool call within the Pi adapter's 60s limit."""
        home = str(home or self.home())
        pin = [] if Path(home).parent.name == "profiles" else ["-p", "default"]
        return subprocess.run([argv[0], *pin, *argv[1:]], capture_output=True, text=True, timeout=15,
                              env={**os.environ, "HERMES_HOME": home})

    def _backend(self):
        return self.backend() if callable(self.backend) else self.backend

    def _deliver(self):
        return self.deliver() if callable(self.deliver) else self.deliver

    def set(self, when, prompt):
        if self.cancel_only:
            return None, "reminder not set: alarms only work inside Hermes; the item still comes up when due"
        backend = self._backend()
        if backend == "off":
            return None, ""
        home = str(self.home())
        try:
            if backend == "cron":
                if self.cron_blocked():
                    return None, "reminder not set: this is a cron run and cron.allow_agent_scheduling is off"
                out = self._run(["hermes", "cron", "create", when.isoformat(timespec="minutes"), prompt,
                                 "--name", "agenda-reminder", "--repeat", "1", "--deliver", self._deliver()], home).stdout
                m = re.search(r"Created job: ([0-9a-f]{12})", out)
                wid = f"cron:{m[1]}" if m else None
            else:
                out = self._run(["hermes", "wake", "add", when.isoformat(timespec="minutes"), prompt], home).stdout
                m = re.search(r"wake ([0-9a-f]{12})", out)
                wid = m[1] if m else None
        except Exception:
            wid = None
        return (f"{wid}@{home}", "") if wid else (None, "reminder not set: the reminder backend did not confirm it")

    def _homes(self):
        """Every Hermes profile home on this machine: the root and every directory under profiles/
        (Hermes runs cron and wake in a profile dir even without a config.yaml). Raises OSError if
        the profiles dir exists but can't be listed, so the caller keeps the alarm id."""
        home = Path(str(self.home()))
        root = home.parent.parent if home.parent.name == "profiles" else home
        profiles = root / "profiles"
        named = sorted(p for p in profiles.iterdir() if p.is_dir() and not p.name.startswith(".")) \
            if profiles.is_dir() else []
        return [str(h) for h in dict.fromkeys([home, root, *named])]

    def _cancel_in(self, job, cron, home):
        """'gone', or a reason the alarm may still be there."""
        argv = ["hermes", "cron", "remove", job] if cron else ["hermes", "wake", "cancel", job]
        try:
            r = self._run(argv, home)
        except FileNotFoundError:
            return "the hermes command isn't on PATH"
        except subprocess.TimeoutExpired:
            return f"`{' '.join(argv[:3])}` timed out"
        except Exception as e:
            return str(e) or type(e).__name__
        out = (r.stdout + r.stderr).strip()
        if cron:
            if r.returncode == 0:
                return "gone"
            if f"'{job}' not found" in out:
                return "missing"
        else:
            last = (r.stdout.strip().splitlines() or [""])[-1].strip().lower()
            if last in ("cancelled", "no such wake"):
                return "gone" if last == "cancelled" else "missing"
        return out.splitlines()[-1][:160] if out else f"exit {r.returncode}"

    def cancel(self, wid, deadline=None):
        """Whatever the backend is now, an alarm for a closed item must go. Returns None only when the
        backend says it's gone (cancelled now, or already fired or removed), else a short reason.
        Ids from before 1.1 don't say which profile set them, so every profile is asked, and the id
        only counts as gone when one cancels it or all of them answer that it's missing."""
        alarm, _, home = str(wid).partition("@")
        cron = alarm.startswith("cron:")
        job = alarm[5:] if cron else alarm
        errors = []
        try:
            homes = [home] if home else self._homes()
        except OSError as e:
            return f"couldn't list Hermes profiles ({e.strerror or e})"
        for n, h in enumerate(homes):
            if n and deadline is not None and time.monotonic() > deadline:
                errors.append("not tried in every profile yet: out of time")
                break
            res = self._cancel_in(job, cron, h)
            if res == "gone" or (res == "missing" and home):
                return None
            if res != "missing":
                errors.append(res)
        return errors[0] if errors else None
