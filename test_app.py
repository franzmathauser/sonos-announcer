"""Unit-Tests (D2): ohne Netzwerk zu Boxen, ohne Piper. `synth` und `play` werden ersetzt."""
import asyncio, http.client, json, socket, sys, threading, time, types, unittest, urllib.request
from unittest import mock

import app

ROOMS = ("Kind1=192.168.1.101:40:RINCON_000000000001, Kind2=192.168.1.100:40:RINCON_000000000002,"
         " Schlafzimmer=192.168.1.106:25:RINCON_000000000003,Küche=192.168.1.102:40:RINCON_000000000004")
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt fake-wav-bytes"


class ConfigTest(unittest.TestCase):
    def test_valid(self):
        c = app.load_config({"ROOMS": ROOMS, "BASE_URL": "http://192.168.1.10:8080/"})
        self.assertEqual(c.base_url, "http://192.168.1.10:8080")
        self.assertEqual([r.name for r in c.rooms.values()], ["Kind1", "Kind2", "Schlafzimmer", "Küche"])
        k = c.rooms[app.norm("küche")]
        self.assertEqual((k.ip, k.volume, k.player_id), ("192.168.1.102", 40, "RINCON_000000000004"))

    def test_invalid(self):
        ok_room = "Kind2=192.168.1.100:40:RINCON_000000000002"
        cases = {
            "ROOMS fehlt": {"BASE_URL": "http://h:1"},
            "BASE_URL fehlt": {"ROOMS": ok_room},
            "https": {"ROOMS": ok_room, "BASE_URL": "https://h:1"},
            "BASE_URL Query": {"ROOMS": ok_room, "BASE_URL": "http://h:1?x"},
            "BASE_URL Userinfo": {"ROOMS": ok_room, "BASE_URL": "http://u:p@h:1"},
            "BASE_URL Port": {"ROOMS": ok_room, "BASE_URL": "http://h:abc"},
            "leer": {"ROOMS": " ", "BASE_URL": "http://h:1"},
            "IP": {"ROOMS": "Kind2=192.168.1.300:40:RINCON_1", "BASE_URL": "http://h:1"},
            "Volume 0": {"ROOMS": "Kind2=192.168.1.100:0:RINCON_1", "BASE_URL": "http://h:1"},
            "Volume 101": {"ROOMS": "Kind2=192.168.1.100:101:RINCON_1", "BASE_URL": "http://h:1"},
            "Volume keine Zahl": {"ROOMS": "Kind2=192.168.1.100:x:RINCON_1", "BASE_URL": "http://h:1"},
            "Player-ID": {"ROOMS": "Kind2=192.168.1.100:40:XYZ", "BASE_URL": "http://h:1"},
            "Teile fehlen": {"ROOMS": "Kind2=192.168.1.100:40", "BASE_URL": "http://h:1"},
            "Name leer": {"ROOMS": "=192.168.1.100:40:RINCON_1", "BASE_URL": "http://h:1"},
            "Name alle": {"ROOMS": "Alle=192.168.1.100:40:RINCON_1", "BASE_URL": "http://h:1"},
            "doppelt": {"ROOMS": f"{ok_room},kind2=192.168.1.101:40:RINCON_2", "BASE_URL": "http://h:1"},
        }
        for name, env in cases.items():
            with self.subTest(name), self.assertRaises(app.ConfigError):
                app.load_config(env)


class ClipStoreTest(unittest.TestCase):
    def test_expiry_and_limit(self):
        now = [0.0]
        s = app.ClipStore(ttl=300, max_clips=20, clock=lambda: now[0])
        first = s.put(b"a")
        self.assertEqual(s.get(first), b"a")
        now[0] = 301
        self.assertIsNone(s.get(first))
        ids = [s.put(bytes([i])) for i in range(21)]
        self.assertIsNone(s.get(ids[0]))  # ältester verdrängt
        self.assertEqual(s.get(ids[20]), bytes([20]))
        self.assertGreaterEqual(len(ids[0]), 20)  # token_urlsafe(16) ≈ 22 Zeichen

    def test_wait_fetched(self):
        s = app.ClipStore()
        cid = s.put(b"x")
        self.assertFalse(s.wait_fetched(cid, 0.05))
        threading.Timer(0.05, s.get, (cid,)).start()
        self.assertTrue(s.wait_fetched(cid, 2))


class ServerBase(unittest.TestCase):
    """Test-Server mit Fake-Synth und Fake-Boxen; auch von test_mcp genutzt."""

    def setUp(self):
        patcher = mock.patch.multiple(app, ROOM_TIMEOUT=0.5, FETCH_WAIT=0.5, SYNTH_WAIT=0.5)  # Produktion: 8/5/10 s
        patcher.start()
        self.addCleanup(patcher.stop)
        self.played = []
        self.behaviour = {}  # Raumname -> "ok" (holt ab) | "nofetch" | "hang" | Fehlertext
        self.synth_texts = []
        cfg = app.load_config({"ROOMS": ROOMS, "BASE_URL": "http://placeholder"})

        def synth(text):
            self.synth_texts.append(text)
            return WAV

        async def play(room, url):
            self.played.append((room.name, room.volume, url))
            b = self.behaviour.get(room.name, "ok")
            if b == "hang":
                await asyncio.sleep(30)
            if b in ("ok", "nofetch"):
                if b == "ok":  # wie eine echte Box: Clip per HTTP abholen
                    await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=2).read())
                return "ok"
            return b

        self.srv = app.make_server(cfg, synth, play, host="127.0.0.1", port=0)
        self.port = self.srv.server_address[1]
        cfg.base_url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    # --- Helfer
    def post(self, body, raw=False):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = body if raw else json.dumps(body).encode()
        c.request("POST", "/announce", data, {"Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, r.read().decode()

    def raw(self, request: bytes):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(request)
            return s.recv(4096).decode(errors="replace")


class ServerTest(ServerBase):
    def test_announce_rejects_origin(self):  # DNS-Rebinding: Angreiferseite wäre „same origin“, CT-Prüfung hilft dann nicht
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/announce", json.dumps({"text": "Hallo", "rooms": ["Kind2"]}),
                  {"Content-Type": "application/json", "Origin": "http://192.168.1.10:8080"})
        self.assertEqual(c.getresponse().status, 403)
        self.assertEqual(self.played, [])

    def test_announce_requires_json_content_type(self):  # CSRF: Browser dürfen text/plain ohne Preflight senden
        for ctype in ("text/plain", None):
            with self.subTest(ctype):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                c.request("POST", "/announce", json.dumps({"text": "Hallo", "rooms": ["Kind2"]}),
                          {"Content-Type": ctype} if ctype else {})
                self.assertEqual(c.getresponse().status, 415)
        self.assertEqual(self.played, [])
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/announce", json.dumps({"text": "Hallo", "rooms": ["Kind2"]}),
                  {"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(c.getresponse().status, 200)

    # --- Validierung
    def test_content_length_missing_negative_too_big(self):
        ct = b"Content-Type: application/json\r\n"
        self.assertIn(" 400 ", self.raw(b"POST /announce HTTP/1.1\r\nHost: x\r\n" + ct + b"\r\n"))
        self.assertIn(" 400 ", self.raw(b"POST /announce HTTP/1.1\r\nHost: x\r\n" + ct + b"Content-Length: -1\r\n\r\n"))
        self.assertIn(" 400 ", self.raw(b"POST /announce HTTP/1.1\r\nHost: x\r\n" + ct + b"Content-Length: abc\r\n\r\n"))
        status, _ = self.post(b"x" * 4097, raw=True)
        self.assertEqual(status, 400)

    def test_bad_json(self):
        for body in (b"kein json", b"[1,2]", b'"text"'):
            with self.subTest(body):
                self.assertEqual(self.post(body, raw=True)[0], 400)

    def test_text_validation(self):
        for text in (None, 5, "", "   ", "x" * 301):
            with self.subTest(text=text):
                self.assertEqual(self.post({"text": text, "rooms": ["Kind2"]})[0], 400)
        self.assertEqual(self.post({"text": "x" * 300, "rooms": ["Kind2"]})[0], 200)

    def test_rooms_validation(self):
        for rooms in (None, [], "", " \n ", ["Wohnzimmer"], [5], {"Kind2": 1}):
            with self.subTest(rooms=rooms):
                body = {"text": "Hallo"} if rooms is None else {"text": "Hallo", "rooms": rooms}
                self.assertEqual(self.post(body)[0], 400)
        self.assertIn("Wohnzimmer", self.post({"text": "Hallo", "rooms": ["Wohnzimmer"]})[1])
        self.assertEqual(self.post({"text": "Hallo", "rooms": ["alle", "Wohnzimmer"]})[0], 400)
        status, body = self.post({"text": "Hallo", "rooms": ["\ud800"]})  # einzelnes Surrogat
        self.assertEqual(status, 400)
        self.assertEqual(self.played, [])

    def test_rooms_formats(self):
        cases = {
            "Array": (["Kind2", "Kind1"], ["Kind2", "Kind1"]),
            "Zeilen-String": ("Kind2\nKind1", ["Kind2", "Kind1"]),
            "Komma-String": ("Kind2, Kind1", ["Kind2", "Kind1"]),
            "klein + NFD-Umlaut": (["küche"], ["Küche"]),
            "Duplikate": (["Kind2", "kind2", " KIND2 "], ["Kind2"]),
            "alle": (["alle"], ["Kind1", "Kind2", "Schlafzimmer", "Küche"]),
            "Alle als String": ("Alle", ["Kind1", "Kind2", "Schlafzimmer", "Küche"]),
        }
        for name, (rooms, expected) in cases.items():
            with self.subTest(name):
                self.played.clear()
                status, body = self.post({"text": "Hallo", "rooms": rooms})
                self.assertEqual(status, 200, body)
                self.assertCountEqual([p[0] for p in self.played], expected)
                self.assertCountEqual(json.loads(body)["results"], expected)

    # --- Ablauf
    def test_success(self):
        status, body = self.post({"text": "  Essen ist fertig  ", "rooms": ["Kind2", "Schlafzimmer"]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"results": {"Kind2": "ok", "Schlafzimmer": "ok"}})
        self.assertEqual(self.synth_texts, ["Essen ist fertig"])
        self.assertEqual({(n, v) for n, v, _ in self.played}, {("Kind2", 40), ("Schlafzimmer", 25)})
        url = self.played[0][2]
        self.assertRegex(url, rf"^http://127\.0\.0\.1:{self.port}/clips/[A-Za-z0-9_-]{{20,}}\.wav$")

    def test_partial_failure_502(self):
        self.behaviour["Kind1"] = "nicht erreichbar"
        status, body = self.post({"text": "Hallo", "rooms": ["Kind2", "Kind1"]})
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["results"], {"Kind2": "ok", "Kind1": "nicht erreichbar"})

    def test_hanging_room_does_not_block_others(self):
        self.behaviour["Kind1"] = "hang"
        t0 = time.monotonic()
        status, body = self.post({"text": "Hallo", "rooms": ["Kind2", "Kind1"]})
        self.assertLess(time.monotonic() - t0, app.ROOM_TIMEOUT + 0.4)
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["results"], {"Kind2": "ok", "Kind1": "timeout"})

    def test_not_fetched(self):
        for name in ("Kind2", "Kind1"):
            self.behaviour[name] = "nofetch"
        status, body = self.post({"text": "Hallo", "rooms": ["Kind2", "Kind1"]})
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["results"], {"Kind2": "nicht abgeholt", "Kind1": "nicht abgeholt"})

    def test_play_exception_is_reported_not_raised(self):
        async def boom(room, url):
            raise OSError("kaputt")
        self.srv.play = boom
        status, body = self.post({"text": "Hallo", "rooms": ["Kind2"]})
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["results"], {"Kind2": "nicht erreichbar"})

    def test_busy_synth_returns_503(self):
        self.srv.synth_lock.acquire()
        try:
            status, body = self.post({"text": "Hallo", "rooms": ["Kind2"]})
        finally:
            self.srv.synth_lock.release()
        self.assertEqual(status, 503)
        self.assertEqual(self.played, [])

    def test_log_has_no_text(self):
        with self.assertLogs("sonos-announcer", "INFO") as logs:
            self.post({"text": "GEHEIMER-TEXT", "rooms": ["Kind2"]})
        joined = "\n".join(logs.output)
        self.assertIn("Kind2", joined)
        self.assertNotIn("GEHEIMER-TEXT", joined)

    # --- Clips
    def test_clip_get_head_404(self):
        cid = self.srv.store.put(WAV)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", f"/clips/{cid}.wav")
        r = c.getresponse()
        self.assertEqual((r.status, r.getheader("Content-Type"), r.getheader("Content-Length")), (200, "audio/wav", str(len(WAV))))
        self.assertEqual(r.read(), WAV)
        c.request("HEAD", f"/clips/{cid}.wav")
        r = c.getresponse()
        self.assertEqual((r.status, r.getheader("Content-Length")), (200, str(len(WAV))))
        self.assertEqual(r.read(), b"")
        c.request("HEAD", "/clips/unbekannt.wav")
        r = c.getresponse()
        self.assertEqual((r.status, r.read()), (404, b""))
        for path in ("/clips/unbekannt.wav", f"/clips/{cid}.mp3", "/", "/announce", f"/clips/{cid}.wav?x=1"):
            with self.subTest(path):
                c.request("GET", path)
                r = c.getresponse()
                r.read()
                self.assertEqual(r.status, 404)


class SonosPlayTest(unittest.TestCase):
    """sonos_play gegen eine nachgebaute sonos_websocket-Lib."""

    def run_play(self, reply):
        calls = {"init": [], "play": 0, "close": 0}

        class FakeWS:
            def __init__(self, ip, player_id=None, timeout=6):
                calls["init"].append((ip, player_id, timeout))

            async def play_clip(self, url, volume):
                calls["play"] += 1
                return reply

            async def close(self):
                calls["close"] += 1

        room = app.Room("Kind2", "192.168.1.100", 40, "RINCON_000000000002")
        with mock.patch.dict(sys.modules, {"sonos_websocket": types.SimpleNamespace(SonosWebsocket=FakeWS)}):
            result = asyncio.run(app.sonos_play(room, "http://x/clips/a.wav"))
        return result, calls

    def test_ok_sends_once_with_long_lib_timeout(self):
        result, calls = self.run_play([{"success": True}, {}])
        self.assertEqual(result, "ok")
        self.assertEqual((calls["play"], calls["close"]), (1, 1))
        ip, pid, timeout = calls["init"][0]
        self.assertEqual((ip, pid), ("192.168.1.100", "RINCON_000000000002"))
        self.assertGreater(timeout, app.ROOM_TIMEOUT)  # Lib darf nie vor unserem Timeout erneut senden

    def test_rejected(self):
        result, calls = self.run_play([{"success": False}, {"errorCode": "ERROR_X"}])
        self.assertEqual(result, "abgelehnt: ERROR_X")
        self.assertEqual(calls["close"], 1)


if __name__ == "__main__":
    unittest.main()
