"""Keep the assistant online on this Mac, 24/7, with no one watching.

- starts the server and a Cloudflare link to it, and restarts either one if it dies
- checks every minute that the server answers through the public link
- whenever the link's address changes, points every 360dialog client's webhook at it
- keeps the Mac from sleeping while it runs (caffeinate)

Run:  .venv/bin/python watchdog.py      (start_on_login.sh installs it to start with the Mac)
Logs: data/watchdog.log
"""
import asyncio
import os
import re
import signal
import subprocess
import sys
import time

import httpx
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
load_dotenv(os.path.join(HERE, ".env"))
os.environ.setdefault("DATA_DIR", "data")
os.environ.setdefault("TENANTS_FILE", "tenants.json")

import tenants  # noqa: E402
import whatsapp  # noqa: E402

PORT = int(os.getenv("WATCHDOG_PORT", "8001"))
CHECK_EVERY = 60
LOG = os.path.join(HERE, "data", "watchdog.log")
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)
    print(line, flush=True)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def alive(proc):
    return proc is not None and proc.poll() is None


def start_server():
    out = open(os.path.join(HERE, "data", "server.log"), "a")
    log("starting server on port", PORT)
    return subprocess.Popen([os.path.join(HERE, ".venv", "bin", "uvicorn"), "app:app", "--port", str(PORT)],
                            cwd=HERE, stdout=out, stderr=subprocess.STDOUT)


def start_tunnel():
    path = os.path.join(HERE, "data", "tunnel.log")
    open(path, "w").close()
    log("starting Cloudflare link")
    proc = subprocess.Popen(["npx", "-y", "cloudflared", "tunnel", "--no-autoupdate", "--url", f"http://localhost:{PORT}"],
                            cwd=HERE, stdout=open(path, "a"), stderr=subprocess.STDOUT)
    for _ in range(90):
        time.sleep(1)
        m = URL_RE.search(open(path).read())
        if m:
            return proc, m.group(0)
        if not alive(proc):
            break
    log("Cloudflare link did not start")
    stop(proc)
    return None, None


def stop(proc):
    if alive(proc):
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


def healthy(url):
    try:
        r = httpx.get(url + "/info", timeout=15)
        return r.status_code == 200 and r.json().get("ok")
    except Exception:
        return False


def point_webhooks(url):
    """Every 360dialog client with a key gets its webhook moved to the new address."""
    tenants.load()
    for t in tenants.all_tenants():
        w = t.whatsapp
        if w.get("provider") == "360dialog" and w.get("api_key") and w.get("webhook_secret"):
            try:
                status, body = asyncio.run(whatsapp.set_360dialog_webhook(
                    w["api_key"], f"{url}/webhook/360/{t.id}", w["webhook_secret"]))
                log("webhook", t.id, "->", url, "status", status)
            except Exception as e:
                log("webhook", t.id, "failed", type(e).__name__, e)


def main():
    awake = subprocess.Popen(["caffeinate", "-s", "-w", str(os.getpid())])   # no sleep while plugged in
    server = tunnel = None
    url, misses = None, 0
    running = True

    def quit_(*_):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM, quit_)
    signal.signal(signal.SIGINT, quit_)

    while running:
        if not alive(server):
            server = start_server()
            time.sleep(5)
        if not alive(tunnel) or url is None:
            stop(tunnel)
            tunnel, new = start_tunnel()
            if new:
                for _ in range(12):   # a new link takes a few seconds to reach the server
                    if healthy(new):
                        break
                    time.sleep(5)
                url, misses = new, 0
                point_webhooks(url)
        elif healthy(url):
            misses = 0
        else:
            misses += 1
            log("public link not answering", misses)
            if misses >= 3:   # 3 minutes down: new link, webhooks follow
                stop(tunnel)
                tunnel, url = None, None
                if not healthy(f"http://localhost:{PORT}"):
                    stop(server)
                    server = None
        for _ in range(CHECK_EVERY):
            if not running:
                break
            time.sleep(1)

    log("stopping")
    stop(tunnel)
    stop(server)
    stop(awake)


if __name__ == "__main__":
    sys.exit(main())
