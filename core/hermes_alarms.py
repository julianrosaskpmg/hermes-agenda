"""Hermes alarms for agenda items: `hermes wake` (the wake plugin) or one-shot `hermes cron` jobs.

The Hermes adapter sets alarms with these. Other adapters use cancel_only=True: they can't set a
Hermes alarm, but closing an item from any agent still cancels the alarm Hermes set for it.
Alarm ids are a wake id, or "cron:<id>" for a cron job.
"""
import os, re, subprocess


class HermesAlarms:
    def __init__(self, home, backend="wake", deliver="local", cron_blocked=lambda: False, cancel_only=False):
        """home: callable -> active Hermes home. backend ("wake" | "cron" | "off") and deliver: callable or str."""
        self.home, self.backend, self.deliver = home, backend, deliver
        self.cron_blocked, self.cancel_only = cron_blocked, cancel_only

    def _run(self, argv):
        """Run a hermes CLI command in the active profile (the context-local home is not inherited by children)."""
        return subprocess.run(argv, capture_output=True, text=True, timeout=30,
                              env={**os.environ, "HERMES_HOME": str(self.home())})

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
        try:
            if backend == "cron":
                if self.cron_blocked():
                    return None, "reminder not set: this is a cron run and cron.allow_agent_scheduling is off"
                out = self._run(["hermes", "cron", "create", when.isoformat(timespec="minutes"), prompt,
                                 "--name", "agenda-reminder", "--repeat", "1", "--deliver", self._deliver()]).stdout
                m = re.search(r"Created job: ([0-9a-f]{12})", out)
                wid = f"cron:{m[1]}" if m else None
            else:
                out = self._run(["hermes", "wake", "add", when.strftime("%Y-%m-%d %H:%M"), prompt]).stdout
                m = re.search(r"wake ([0-9a-f]{12})", out)
                wid = m[1] if m else None
        except Exception:
            wid = None
        return wid, "" if wid else "reminder not set: the reminder backend did not confirm it"

    def cancel(self, wid):
        """Whatever the backend is now, an alarm for a closed item must go. Returns None when it's gone
        (cancelled now, or already fired or removed), else a short reason it may still fire."""
        wid = str(wid)
        argv = ["hermes", "cron", "remove", wid[5:]] if wid.startswith("cron:") else ["hermes", "wake", "cancel", wid]
        try:
            r = self._run(argv)
        except FileNotFoundError:
            return "the hermes command isn't on PATH"
        except subprocess.TimeoutExpired:
            return f"`{' '.join(argv[:3])}` timed out"
        except Exception as e:
            return str(e) or type(e).__name__
        out = (r.stdout + r.stderr).strip()
        if "no such wake" in out.lower() or "not found" in out.lower():
            return None  # already fired or removed
        if r.returncode == 0 and "not a `hermes` command" not in out:
            return None  # cancelled
        return out.splitlines()[-1][:160] if out else f"exit {r.returncode}"
