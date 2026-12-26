import json
import unittest

from .fake_turso import TOKEN, FakeTurso
from .harness import PASSWORD, Stack, wait_for


class Accounts(unittest.TestCase):
    """One account must not be able to reach another's devices or the DB."""

    @classmethod
    def setUpClass(cls):
        cls.s = Stack().start_hub()
        cls.owner = cls.s.register("owner")
        cls.owner_dev = cls.s.enroll(cls.owner, "owner-phone")
        cls.guest = cls.s.invite_and_register(cls.owner, "guest")
        cls.guest_dev = cls.s.enroll(cls.guest, "guest-phone")

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_hub_never_sends_database_credentials(self):
        ack = self.s.agent_hello(self.guest_dev)
        self.assertEqual(ack["type"], "auth_ok")
        self.assertNotIn("sync_token", ack)
        self.assertNotIn(TOKEN, json.dumps(ack))

    def test_peer_directory_is_per_account(self):
        peer = {"hosts": ["192.168.1.7"], "port": 4000, "ticket": "t1"}
        owner, guest = map(self.s.as_device, (self.owner_dev, self.guest_dev))
        self.assertEqual(
            owner.post("/api/device/peer", json=peer).status_code, 200)
        mine = owner.get("/api/account/peers").json()["peers"]
        self.assertEqual(mine[0]["hosts"], ["192.168.1.7:4000"])
        self.assertEqual(guest.get("/api/account/peers").json()["peers"], [])
        owner.post("/api/device/peer", json={"hosts": []})
        self.assertEqual(owner.get("/api/account/peers").json()["peers"], [])

    def test_peer_addresses_must_be_plain_ips(self):
        for hosts in (["evil.example"], ["127.0.0.1"], ["1.2.3.4/x"], "x"):
            r = self.s.as_device(self.owner_dev).post(
                "/api/device/peer",
                json={"hosts": hosts, "port": 4000, "ticket": "t"})
            self.assertEqual(r.status_code, 400, hosts)

    def test_commands_only_reach_own_devices(self):
        owner, guest = map(self.s.as_device, (self.owner_dev, self.guest_dev))
        cmd = {"device_id": self.owner_dev["device_id"], "op": "play_sound",
               "args": {"duration": 5}}
        self.assertEqual(
            guest.post("/api/account/commands", json=cmd).status_code, 404)
        self.assertEqual(owner.post("/api/account/commands", json={
            **cmd, "op": "screen_stream"}).status_code, 400)
        self.assertEqual(
            owner.post("/api/account/commands", json=cmd).status_code, 200)
        todo = owner.get("/api/device/commands").json()["commands"]
        self.assertEqual([c["op"] for c in todo], ["play_sound"])
        done = f"/api/device/commands/{todo[0]['id']}/done"
        self.assertFalse(guest.post(done, json={"result": {}}).json()["ok"])
        self.assertTrue(owner.post(done, json={"result": {}}).json()["ok"])
        self.assertEqual(
            owner.get("/api/device/commands").json()["commands"], [])

    def test_device_endpoints_need_credentials(self):
        for path in ("/api/account/peers", "/api/device/commands"):
            self.assertEqual(self.s.client().get(path).status_code, 403)

    def test_phone_sign_in(self):
        c = self.s.visitor("198.51.100.77")
        r = c.post("/api/session-login",
                   json={"username": "owner", "password": PASSWORD})
        self.assertEqual((r.status_code, r.json()["is_admin"]), (200, True))
        self.assertTrue(self.s.enroll(c)["token"])


class LoginLimits(unittest.TestCase):
    def setUp(self):
        self.s = Stack()

    def tearDown(self):
        self.s.close()

    def attempt(self, headers, user="owner", password="wrong"):
        return self.s.client(**headers).post(
            "/login", data={"username": user, "password": password},
        ).status_code

    def test_faking_forwarded_for_does_not_help(self):
        self.s.start_hub().register("owner")
        codes = [self.attempt({"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.5"})
                 for i in range(8)]
        self.assertEqual(codes, [401] * 5 + [429] * 3)

    def test_named_header_wins_and_accounts_are_limited_too(self):
        self.s.env["VORTEX_CLIENT_IP_HEADER"] = "cf-connecting-ip"
        self.s.start_hub().register("owner")
        home = {"CF-Connecting-IP": "198.51.100.1"}
        self.assertEqual(self.attempt(home, password=PASSWORD), 303)
        same = [self.attempt({"CF-Connecting-IP": "203.0.113.5",
                              "X-Forwarded-For": f"10.0.0.{i}"})
                for i in range(6)]
        self.assertEqual(same[-1], 429)
        # Many addresses, one account.
        spread = [self.attempt({"CF-Connecting-IP": f"203.0.113.{i}"})
                  for i in range(20, 40)]
        self.assertEqual(spread[-1], 429)
        # The owner still gets in from where they usually do.
        self.assertEqual(self.attempt(home, password=PASSWORD), 303)


class DatabaseOutage(unittest.TestCase):
    def setUp(self):
        self.s = Stack()
        self.attacker = FakeTurso()

    def tearDown(self):
        self.s.close()
        self.attacker.close()

    def assert_no_leak(self):
        self.assertNotIn(f"Bearer {TOKEN}", self.attacker.seen_auth)

    def test_outage_while_running(self):
        admin = self.s.start_hub().register("owner")
        probe = {"url": self.attacker.url}
        # Even the admin's own test must not send the token elsewhere.
        admin.post("/api/settings/test-db", json=probe)
        self.assert_no_leak()
        self.s.turso.down = True
        v = self.s.visitor()
        self.assertEqual(
            v.post("/api/setup/test-db", json=probe).status_code, 403)
        self.assertEqual(v.post("/setup", data={
            "VORTEX_SYNC_URL": self.attacker.url}).status_code, 403)
        self.assert_no_leak()
        # Someone at the hub PC can still repair it...
        self.assertEqual(self.s.client().get("/setup").status_code, 200)
        # ...but not a web page open in their browser.
        self.assertEqual(self.s.client(Origin="https://evil.example").post(
            "/api/setup/test-db", json=probe).status_code, 403)

    def test_outage_at_startup_then_recovery(self):
        self.s.turso.down = True
        self.s.start_hub()
        v = self.s.visitor()
        self.assertEqual(v.post("/api/session-register", json={
            "username": "intruder", "password": PASSWORD}).status_code, 503)
        self.assertEqual(v.get("/register").status_code, 503)
        self.assertEqual(v.post(
            "/api/setup/test-db",
            json={"url": self.attacker.url}).status_code, 403)
        self.assert_no_leak()
        # Agents give up for good on "credentials" errors; this isn't one.
        err = self.s.agent_hello({"device_id": "d", "token": "t"})["error"]
        self.assertNotIn("credentials", err)
        self.s.turso.down = False
        self.assertTrue(wait_for(
            lambda: v.get("/register").status_code == 200, timeout=45))
        self.s.register("owner")
        self.assertEqual(
            self.s.turso.query("SELECT username FROM users"), [("owner",)])


class StoredToken(unittest.TestCase):
    def test_changing_the_url_forgets_the_old_token(self):
        s = Stack()
        try:
            cfg = s.home / "config.json"
            cfg.write_text(json.dumps(s.db_env))
            s.db_env = {}
            admin = s.start_hub().register("owner")
            admin.post("/settings", data={
                "VORTEX_SYNC_URL": s.turso.url, "VORTEX_SYNC_TOKEN": ""})
            self.assertEqual(
                json.loads(cfg.read_text())["VORTEX_SYNC_TOKEN"], TOKEN)
            admin.post("/settings", data={
                "VORTEX_SYNC_URL": "libsql://other.example",
                "VORTEX_SYNC_TOKEN": ""})
            self.assertNotIn("VORTEX_SYNC_TOKEN", json.loads(cfg.read_text()))
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
