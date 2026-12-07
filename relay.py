"""Laptop helper for the website: YouTube and Instagram block cloud servers, so the website hands those
links to the laptop. The laptop asks the website for work (so no tunnel or open port is needed), downloads
on the home internet, and uploads the finished file back to the website.

Website side: set RELAY_KEY on Render.   Laptop side: "relay_url" + "relay_key" in settings.json.
"""
import hmac
import ipaddress
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import uuid
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlparse

import engine

KEY = os.environ.get("RELAY_KEY", "").strip().strip("\"'`").strip()   # forgive pasted spaces/quotes
# sites that always block cloud servers -> straight to the laptop when it's online
LAPTOP_SITES = ("youtube.com", "youtu.be", "instagram.com", "tiktok.com", "facebook.com", "fb.watch",
                "x.com", "twitter.com", "threads.net")

# ---------------- website side ----------------

_tasks = []                     # waiting for the laptop
_cond = threading.Condition()
_answers = {}                   # info task id -> result from the laptop
_last_seen = 0.0
# the website is public, so protect the laptop's hotspot: per-visitor limit, file size limit, 2 at a time
PER_HOUR = 6
MAX_BYTES = 500 * 1024 ** 2
_used = {}                      # visitor IP -> times of their laptop downloads
VIA_LAPTOP = {}                 # url -> True when its info came from the laptop (its download goes there too)


def enabled():
    return engine.CLOUD and len(KEY) >= 16


def check_key(given):
    return enabled() and hmac.compare_digest(str(given or ""), KEY)


def online():
    return enabled() and time.time() - _last_seen < 40


def wants_laptop(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in LAPTOP_SITES)


def next_task(wait=25):
    """The laptop's long-poll: hand out the next task, or None after `wait` seconds."""
    global _last_seen
    _last_seen = time.time()
    with _cond:
        _cond.wait_for(lambda: _tasks, timeout=wait)
        _last_seen = time.time()
        return _tasks.pop(0) if _tasks else None


def _push(task):
    with _cond:
        _tasks.append(task)
        _cond.notify_all()


def info_via_laptop(url, timeout=90):
    tid = uuid.uuid4().hex
    _answers[tid] = None
    _push({"type": "info", "id": tid, "url": url})
    end = time.time() + timeout
    while time.time() < end and _answers.get(tid) is None:
        time.sleep(0.3)
    answer = _answers.pop(tid, None)
    if answer is None:
        with _cond:
            _tasks[:] = [t for t in _tasks if t.get("id") != tid]
        raise RuntimeError("The laptop didn't answer in time. Is it on and connected to the internet?")
    if answer.get("error"):
        raise RuntimeError(answer["error"])
    VIA_LAPTOP[url] = True
    return answer["info"]


def save_answer(tid, body):
    if tid in _answers:
        _answers[tid] = body


def allow(visitor):
    if visitor is None:              # private website (PIN): no hourly limit
        return True
    now = time.time()
    times = [t for t in _used.get(visitor, []) if now - t < 3600]
    if len(times) >= PER_HOUR:
        _used[visitor] = times
        return False
    _used[visitor] = times + [now]
    return True


def download_via_laptop(url, option, title, count, label, visitor):
    """Returns the job id, or None when this visitor has used up their hourly laptop downloads."""
    for job in list(engine.JOBS.values()):       # same video asked again (impatient retry) -> join the running one
        if job.get("laptop") and job.get("url") == url and job["option"] == option and job["status"] not in ("done", "error"):
            return job["id"]
    if not allow(visitor):
        return None
    job_id = uuid.uuid4().hex[:10]
    job = {"id": job_id, "status": "starting", "percent": 0, "speed": "", "eta": "", "title": title,
           "label": label, "option": option, "count": count or 1, "stage": 0, "stages": 1,
           "started": time.time(), "laptop": True, "url": url}
    engine.JOBS[job_id] = job
    _push({"type": "download", "id": job_id, "url": url, "option": option, "title": title,
           "count": count, "label": label, "max_bytes": MAX_BYTES})
    return job_id


def job_update(job_id, body):
    job = engine.JOBS.get(job_id)
    if job and job.get("laptop") and job["status"] not in ("done", "error"):
        for k in ("status", "percent", "speed", "eta", "error"):
            if k in body:
                job[k] = body[k]


def receive_file(job_id, name, length, stream):
    """The laptop uploads the finished file; it then downloads to the visitor like any other."""
    job = engine.JOBS.get(job_id)
    if not job or not job.get("laptop"):
        return False
    if length > MAX_BYTES:
        job.update(status="error", error="That file is too big for the online version (limit 500 MB). Pick a lower quality.")
        return False
    name = "".join(c for c in Path(name).name if c not in '<>:"/\\|?*').strip()[:150] or "download"
    engine.OUT_DIR.mkdir(parents=True, exist_ok=True)
    dest = engine._unique(engine.OUT_DIR / name)
    part = dest.with_name(dest.name + ".part")
    left = length
    with open(part, "wb") as f:
        while left > 0:
            chunk = stream.read(min(1 << 20, left))
            if not chunk:
                break
            f.write(chunk)
            left -= len(chunk)
    if left:
        part.unlink(missing_ok=True)
        job.update(status="error", error="The upload from the laptop broke off. Try again.")
        return False
    part.rename(dest)
    job.update(status="done", percent=100, file=dest.name, size=engine.human_size(length))
    return True


# ---------------- laptop side ----------------

def _public_url(url):
    """Never let website visitors reach the laptop's own network (router page, local apps...)."""
    host = urlparse(url).hostname
    if not host or urlparse(url).scheme not in ("http", "https"):
        return False
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(host, None)}
    except OSError:
        return True                         # can't resolve -> yt-dlp will report it
    return all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)


class Worker:
    def __init__(self, site, key):
        self.site = site.rstrip("/")
        self.key = key
        self.status = "starting"
        self.tmp = Path(tempfile.gettempdir()) / "LinkDownloaderRelay"
        self.slots = threading.Semaphore(2)      # hotspot upload is slow: 2 website downloads at a time

    def _call(self, method, path, body=None, data=None, headers=None, timeout=40):
        h = {"X-Relay-Key": self.key} | (headers or {})
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.site + path, data=data, method=method, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")

    def run_forever(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        while True:
            try:
                task = self._call("GET", "/relay/poll", timeout=60).get("task")
                self.status = "online"
            except Exception:  # noqa: BLE001 - offline, website asleep, hotspot off... try again soon
                self.status = "offline"
                time.sleep(15)
                continue
            if task:
                handler = self._info if task["type"] == "info" else self._download
                threading.Thread(target=handler, args=(task,), daemon=True).start()

    def _info(self, task):
        try:
            if not _public_url(task["url"]):
                raise RuntimeError("That link points to a home/local network address - not allowed.")
            answer = {"info": engine.get_info(task["url"])}
        except Exception as e:  # noqa: BLE001
            answer = {"error": engine.friendly_error(e)}
        try:
            self._call("POST", "/relay/info/" + task["id"], answer)
        except Exception:  # noqa: BLE001
            pass

    def _download(self, task):
        jid = task["id"]
        out = self.tmp / jid
        if not self.slots.acquire(blocking=False):
            try:
                self._call("POST", "/relay/job/" + jid, {"status": "queued"})
            except Exception:  # noqa: BLE001
                pass
            self.slots.acquire()
        try:
            self._download_one(task, jid, out)
        finally:
            self.slots.release()

    def _download_one(self, task, jid, out):
        try:
            if not _public_url(task["url"]):
                raise RuntimeError("That link points to a home/local network address - not allowed.")
            local_id = engine.start_download(task["url"], task["option"], task.get("title", ""),
                                             int(task.get("count") or 1), task.get("label", ""), out_dir=out,
                                             max_bytes=int(task.get("max_bytes") or 500 * 1024 ** 2))
            job, sent = engine.JOBS[local_id], None
            while job["status"] not in ("done", "error"):
                now = {k: job.get(k) for k in ("status", "percent", "speed", "eta")}
                if now != sent:
                    self._call("POST", "/relay/job/" + jid, now)
                    sent = now
                time.sleep(1)
            if job["status"] == "error":
                raise RuntimeError(job["error"])
            path = Path(job["path"])
            size = path.stat().st_size
            with open(path, "rb") as f:
                counted = _Counting(f)
                done = threading.Event()
                threading.Thread(target=self._upload_progress, args=(jid, counted, size, done), daemon=True).start()
                try:
                    self._call("PUT", f"/relay/upload/{jid}?name={quote(path.name)}", data=counted, timeout=600,
                               headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"})
                finally:
                    done.set()
        except Exception as e:  # noqa: BLE001
            try:
                self._call("POST", "/relay/job/" + jid, {"status": "error", "error": engine.friendly_error(e)})
            except Exception:  # noqa: BLE001
                pass
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def _upload_progress(self, jid, counted, size, done):
        t0 = time.time()
        while not done.wait(2):
            speed = counted.sent / max(time.time() - t0, 0.1)
            try:
                self._call("POST", "/relay/job/" + jid, {
                    "status": "sending", "percent": round(min(99, counted.sent / max(size, 1) * 100), 1),
                    "speed": f"{speed / 1_048_576:.2f}MiB/s",
                    "eta": f"{int((size - counted.sent) / speed)}s" if speed else ""})
            except Exception:  # noqa: BLE001
                pass


class _Counting:
    """File wrapper that counts how much has been uploaded."""
    def __init__(self, f):
        self.f, self.sent = f, 0

    def read(self, n=-1):
        data = self.f.read(max(n, 256 * 1024) if n and n > 0 else n)
        self.sent += len(data)
        return data


def start_worker(settings):
    """Called by the laptop app: runs in the background while the app is open."""
    if not (settings.get("relay_url") and settings.get("relay_key")):
        return None
    w = Worker(settings["relay_url"], settings["relay_key"])
    threading.Thread(target=w.run_forever, daemon=True).start()
    return w
