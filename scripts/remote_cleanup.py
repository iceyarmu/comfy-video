"""Per-attempt cleanup of ComfyUI asset references and prompt history."""

import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid
from urllib.parse import quote

import requests


def _lock(handle):
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def state_directory(url):
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return root / "comfy-video" / hashlib.sha256(url.encode()).hexdigest()


class RemoteCleanup:
    def __init__(self, session, url, directory):
        self.session = session
        self.url = url
        self.directory = directory
        self.state = {"assets": [], "prompt": None, "terminal": False}

    def save(self):
        tmp = self.directory / "pending.tmp"
        tmp.write_text(json.dumps(self.state), encoding="utf-8")
        tmp.replace(self.directory / "pending.json")

    def remember_asset(self, asset_id):
        if (
            isinstance(asset_id, str)
            and asset_id
            and asset_id not in self.state["assets"]
        ):
            self.state["assets"].append(asset_id)
            self.save()

    def submitting(self, prompt_id):
        self.state.update(prompt=prompt_id, submitted_at=time.time())
        self.save()

    def completed(self, entry):
        for output in (entry.get("outputs") or {}).values():
            for items in output.values():
                if isinstance(items, list):
                    for item in items:
                        if (
                            isinstance(item, dict)
                            and item.get("type") == "temp"
                            and item.get("filename")
                        ):
                            self.remember_asset(item.get("id"))
        self.state["terminal"] = True
        self.save()

    def get_json(self, path):
        response = self.session.get(self.url + path, timeout=15)
        response.raise_for_status()
        return response.json()

    def ready(self):
        pid = self.state["prompt"]
        if not pid or self.state["terminal"]:
            return True
        path = "/history/" + quote(pid, safe="")
        entry = self.get_json(path).get(pid)
        if entry:
            self.completed(entry)
            return True
        # Submission may have reached the server even if its HTTP reply was lost.
        queue = self.get_json("/queue")
        if any(
            row[1] == pid
            for key in ("queue_running", "queue_pending")
            for row in queue[key]
        ):
            return False
        if time.time() - self.state["submitted_at"] < 300:
            return False
        # The job may have finished between the first history and queue reads.
        self.completed(self.get_json(path).get(pid, {}))
        return True

    def clean(self):
        if not self.ready():
            return False
        for asset in self.state["assets"].copy():
            try:
                response = self.session.delete(
                    self.url + "/api/assets/" + quote(asset, safe=""), timeout=15
                )
                if response.status_code != 404:
                    response.raise_for_status()
            except requests.RequestException:
                # Other assets and the prompt can still be removed independently.
                continue
            self.state["assets"].remove(asset)
            self.save()
        if self.state["prompt"]:
            response = self.session.post(
                self.url + "/history",
                json={"delete": [self.state["prompt"]]},
                timeout=15,
            )
            response.raise_for_status()
            self.state["prompt"] = None
            self.save()
        return not self.state["assets"]

    def finish(self):
        try:
            if self.clean():
                (self.directory / "pending.json").unlink(missing_ok=True)
                return True
        except (requests.RequestException, OSError, ValueError, KeyError) as error:
            print(f"Remote cleanup deferred ({type(error).__name__}).", file=sys.stderr)
        print(
            "Pending cleanup will retry on the next run for this server.",
            file=sys.stderr,
        )
        return False

    def __enter__(self):
        self.directory.mkdir(mode=0o700, parents=True)
        self.handle = (self.directory / "lock").open("a+b")
        _lock(self.handle)
        return self

    def __exit__(self, *exc):
        try:
            self.finish()
        finally:
            self.handle.close()
            remove_finished(self.directory)


def remove_finished(directory):
    if not (directory / "pending.json").exists():
        (directory / "lock").unlink(missing_ok=True)
        try:
            directory.rmdir()
        except OSError:
            pass


def retry_pending(session, url):
    root = state_directory(url)
    for path in root.glob("*/pending.json"):
        try:
            with (path.parent / "lock").open("r+b") as handle:
                _lock(handle)
                job = RemoteCleanup(session, url, path.parent)
                job.state = json.loads(path.read_text(encoding="utf-8"))
                job.finish()
            remove_finished(path.parent)
        except (UnicodeError, json.JSONDecodeError) as error:
            print(
                f"Unreadable cleanup journal {path} ({type(error).__name__}); retained for recovery.",
                file=sys.stderr,
            )
        except (BlockingIOError, FileNotFoundError, PermissionError):
            continue


def new_attempt(session, url):
    retry_pending(session, url)
    return RemoteCleanup(session, url, state_directory(url) / uuid.uuid4().hex)
