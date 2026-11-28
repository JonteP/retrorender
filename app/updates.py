"""Tells the web UI when a newer image has been built than the one that is running.

Asks the GitHub API (public repo, no token) for the latest runs of the image workflow on
main. The newest successful run's commit is what `:latest` contains; if it differs from the
commit this image was built from, a restart of the app pulls the new version. A newer run
still going means an update is on its way ("building").

Checks every minute with an ETag: an unchanged answer (304) does not count against
GitHub's limit of 60 requests an hour without a token.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("retrorender.updates")


class UpdateCheck:
    def __init__(self, cfg: dict, build: dict):
        c = cfg.get("updates", {}) or {}
        self.enabled = c.get("check", True) and build.get("commit") not in ("", "local")
        self.repo = c.get("repo", "JonteP/retrorender")
        self.workflow = c.get("workflow", "docker.yml")
        self.interval = max(30, int(float(c.get("interval_minutes", 1)) * 60))
        self.current = build.get("commit", "")
        self.latest: dict | None = None
        self.building: dict | None = None
        self.etag = ""
        self.checked = 0.0
        self.error = ""

    def start(self):
        if not self.enabled:
            return

        def loop():
            while True:
                self.check()
                time.sleep(self.interval)
        threading.Thread(target=loop, daemon=True, name="update-check").start()

    def check(self):
        url = (f"https://api.github.com/repos/{self.repo}/actions/workflows/{self.workflow}/runs"
               "?branch=main&event=push&per_page=5")
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "retrorender"}
        if self.etag:
            headers["If-None-Match"] = self.etag
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as r:
                self.etag = r.headers.get("ETag", "")
                self.read_runs(json.load(r).get("workflow_runs", []))
            self.error = ""
        except urllib.error.HTTPError as e:
            if e.code != 304:                   # 304: nothing new since the last check
                self.error = str(e)
                log.info("update check: %s", e)
            else:
                self.error = ""
        except Exception as e:      # noqa: BLE001 - offline or rate limited: try again later
            self.error = str(e)
            log.info("update check: %s", e)
        self.checked = time.time()

    def read_runs(self, runs: list):
        """Newest first: the latest success is what :latest holds; a newer unfinished run
        is an update being built."""
        def brief(run):
            return {"commit": run["head_sha"][:7],
                    "title": (run.get("display_title") or "").split("\n")[0],
                    "date": run.get("updated_at", "")}
        self.building = None
        for run in runs:
            if run.get("status") != "completed":
                if self.building is None:
                    self.building = brief(run)
                continue
            if run.get("conclusion") == "success":
                self.latest = brief(run)
                break

    def status(self) -> dict:
        avail = bool(self.enabled and self.latest and self.latest["commit"] != self.current)
        building = bool(self.enabled and self.building and self.building["commit"] != self.current)
        return {"enabled": self.enabled, "available": avail, "current": self.current,
                "latest": self.latest, "building": self.building if building else None,
                "checked": self.checked, "error": self.error}
