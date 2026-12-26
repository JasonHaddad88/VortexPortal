import json
import unittest

from websockets.sync.client import connect

from .harness import Stack, free_port, wait_for


class Reachability(unittest.TestCase):
    def setUp(self):
        self.s = Stack()

    def tearDown(self):
        self.s.close()

    def test_phone_can_find_dial_and_download_from_a_pc(self):
        port = free_port()
        files = self.s.home / "files"
        files.mkdir()
        (files / "note.txt").write_bytes(b"hello from the pc")
        me = self.s.start_hub().register("owner")
        phone = self.s.as_device(self.s.enroll(me, "phone"))
        self.s.start_agent(self.s.enroll(me, "pc"), STORAGE_ROOT=str(files),
                           VORTEX_DIRECT_PORT=str(port))
        peers = wait_for(
            lambda: phone.get("/api/account/peers").json()["peers"])
        self.assertTrue(peers, self.s.log("agent"))
        self.assertTrue(peers[0]["hosts"][0].endswith(f":{port}"))
        # From here on, the same steps as PeerClient.kt.
        ticket = peers[0]["ticket"]
        with connect(f"ws://127.0.0.1:{port}/ws/direct?ticket={ticket}") as ws:
            ws.send(json.dumps({"type": "hello", "ticket": ticket}))
            self.assertEqual(json.loads(ws.recv(timeout=10))["type"],
                             "hello_ok")
            ws.send(json.dumps({
                "type": "request", "id": "1", "op": "read_file_stream",
                "args": {"path": "note.txt"}}))
            data = b""
            while True:
                m = ws.recv(timeout=10)
                if isinstance(m, bytes):
                    data += m
                    continue
                m = json.loads(m)
                self.assertNotEqual(m["type"], "response", m)
                if m["type"] == "stream_end":
                    break
        self.assertEqual(data, b"hello from the pc")

    def test_pc_with_own_db_settings_is_listed_without_a_hub(self):
        self.s.start_agent({"device_id": "pc", "token": "t"},
                           VORTEX_DIRECT_PORT=str(free_port()),
                           **self.s.db_env)
        self.s.turso.query("CREATE TABLE IF NOT EXISTS device_peers ("
                           "device_id TEXT PRIMARY KEY, hosts TEXT, "
                           "port INTEGER, ticket TEXT, updated_at INTEGER)")
        self.assertTrue(wait_for(lambda: self.s.turso.query(
            "SELECT 1 FROM device_peers WHERE device_id = 'pc'")),
            self.s.log("agent"))

    def test_agent_deletes_a_database_token_from_an_older_version(self):
        cfg = self.s.start_agent({"device_id": "pc", "token": "t",
                                  "sync_url": "libsql://x",
                                  "sync_token": "old-secret"})
        self.assertTrue(wait_for(
            lambda: "old-secret" not in cfg.read_text()), self.s.log("agent"))
        self.assertEqual(json.loads(cfg.read_text())["device_id"], "pc")

    def test_public_url_file_with_byte_order_mark(self):
        f = self.s.home / "url"
        f.write_bytes(b"\xef\xbb\xbfhttps://abc.trycloudflare.com")
        self.s.env["VORTEX_PUBLIC_URL_FILE"] = str(f)
        self.s.start_hub()
        urls = wait_for(
            lambda: self.s.turso.query("SELECT url FROM node_endpoints"))
        self.assertEqual(urls, [("https://abc.trycloudflare.com",)])


if __name__ == "__main__":
    unittest.main()
