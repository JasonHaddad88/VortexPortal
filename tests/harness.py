"""Runs a real hub / agent as subprocesses with a throwaway home folder, so
tests can't read or change this machine's own Vortex settings."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from websockets.sync.client import connect

from .fake_turso import TOKEN, FakeTurso

REPO = Path(__file__).resolve().parent.parent
PASSWORD = "correct-horse-1"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(check, timeout=20.0, every=0.2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = check()
        except (httpx.HTTPError, OSError):
            value = None
        if value:
            return value
        time.sleep(every)
    return None


class Stack:
    def __init__(self, remote=True, **env):
        self.home = Path(tempfile.mkdtemp(prefix="vortex-test-"))
        self.turso = FakeTurso() if remote else None
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self._procs = []
        self._clients = []
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("VORTEX_")
                    and k not in ("HUB_URL", "PAIRING_CODE", "STORAGE_ROOT")}
        self.env.update(
            HOME=str(self.home), USERPROFILE=str(self.home),
            PYTHONPATH=str(REPO), PYTHONUNBUFFERED="1",
            VORTEX_CONFIG_FILE=str(self.home / "config.json"),
            VORTEX_HUB_DB=str(self.home / "hub.db"), **env)
        self.db_env = {}
        if remote:
            self.db_env = {"VORTEX_SYNC_URL": self.turso.url,
                           "VORTEX_SYNC_TOKEN": TOKEN}

    def spawn(self, name, *args, **env):
        log = open(self.home / f"{name}.log", "w", encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-m", *args], cwd=self.home,
                             env={**self.env, **env}, stdout=log,
                             stderr=subprocess.STDOUT)
        log.close()
        self._procs.append(p)
        return p

    def log(self, name):
        return (self.home / f"{name}.log").read_text("utf-8", "replace")

    def start_hub(self):
        self.spawn("hub", "uvicorn", "hub.app:app", "--host", "127.0.0.1",
                   "--port", str(self.port), "--proxy-headers",
                   "--forwarded-allow-ips=*", **self.db_env)
        if not wait_for(lambda: httpx.get(self.base + "/health").is_success):
            raise RuntimeError("hub didn't start:\n" + self.log("hub"))
        return self

    def start_agent(self, creds, **env):
        cfg = self.home / "agent.json"
        cfg.write_text(json.dumps({"hub_url": self.base, **creds}))
        env.setdefault("VORTEX_DIRECT_PORT", "0")
        self.spawn("agent", "agent.agent", VORTEX_AGENT_CONFIG=str(cfg), **env)
        return cfg

    def client(self, **headers):
        c = httpx.Client(base_url=self.base, timeout=20, headers=headers)
        self._clients.append(c)
        return c

    def visitor(self, ip="203.0.113.9"):
        """Someone on the internet, i.e. arriving through the tunnel."""
        return self.client(**{"X-Forwarded-For": ip, "CF-Connecting-IP": ip})

    def register(self, name, invite=""):
        c = self.client()
        r = c.post("/api/session-register", json={
            "username": name, "password": PASSWORD, "invite": invite})
        assert r.status_code == 200, r.text
        return c

    def invite_and_register(self, admin, name):
        admin.post("/admin/invites")
        code = self.turso.query(
            "SELECT code FROM invites WHERE used_by IS NULL")[0][0]
        return self.register(name, code)

    @staticmethod
    def enroll(client, name="device"):
        r = client.post("/api/session-enroll", json={"device_name": name})
        assert r.status_code == 200, r.text
        return {k: r.json()[k] for k in ("device_id", "token")}

    def as_device(self, creds):
        return self.client(**{"X-Vortex-Device": creds["device_id"],
                              "X-Vortex-Token": creds["token"]})

    def agent_hello(self, creds):
        """Connect like an agent would and return the hub's first reply."""
        with connect(f"ws://127.0.0.1:{self.port}/ws/agent") as ws:
            ws.send(json.dumps({"type": "auth", **creds}))
            return json.loads(ws.recv(timeout=15))

    def close(self):
        for c in self._clients:
            c.close()
        for p in self._procs:
            p.kill()
        for p in self._procs:
            p.wait()
        if self.turso:
            self.turso.close()
        shutil.rmtree(self.home, ignore_errors=True)
