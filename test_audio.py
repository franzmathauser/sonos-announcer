"""D9: eigene Aufnahme (iPhone) → WAV → Sonos. Endpunkt-Tests mit Fake-Decoder; echte Umwandlung im Container."""
import http.client, io, json, math, os, socket, time, unittest, urllib.parse, wave

import app
from test_app import WAV, ServerBase

M4A = b"\x00\x00\x00\x1cftypM4A fake-aufnahme"


class AudioEndpointTest(ServerBase):
    def setUp(self):
        super().setUp()
        self.decoded = []

        def decode(data):
            self.decoded.append(data)
            if data == b"kaputt":
                raise app.BadRequest("keine lesbare Audiodatei")
            return WAV

        self.srv.decode = decode

    def upload(self, data=M4A, rooms="Kind2", ctype="audio/x-m4a", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        query = "" if rooms is None else "?rooms=" + urllib.parse.quote(rooms)
        c.request("POST", "/announce/audio" + query, data, {"Content-Type": ctype} | (headers or {}))
        r = c.getresponse()
        return r.status, r.read().decode()

    def test_ok(self):
        status, body = self.upload(rooms="Kind2,Küche")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"results": {"Kind2": "ok", "Küche": "ok"}})
        self.assertEqual(self.decoded, [M4A])
        self.assertEqual({p[0] for p in self.played}, {"Kind2", "Küche"})
        self.assertTrue(self.played[0][2].endswith(".wav"))  # immer WAV ausliefern, nie das Original

    def test_content_types(self):
        for ctype in ("audio/mp4", "audio/x-m4a", "AUDIO/WAV", "application/octet-stream"):
            with self.subTest(ctype):
                self.assertEqual(self.upload(ctype=ctype)[0], 200)
        for ctype in ("text/plain", "application/json", "multipart/form-data; boundary=x", "application/x-www-form-urlencoded"):
            with self.subTest(ctype):
                self.assertEqual(self.upload(ctype=ctype)[0], 415)

    def test_origin_403(self):
        self.assertEqual(self.upload(headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.played, [])

    def test_rooms(self):
        self.assertEqual(self.upload(rooms=None)[0], 400)
        self.assertEqual(self.upload(rooms="")[0], 400)
        status, body = self.upload(rooms="Wohnzimmer")
        self.assertEqual(status, 400)
        self.assertIn("Wohnzimmer", body)
        self.played.clear()
        self.assertEqual(self.upload(rooms="alle")[0], 200)
        self.assertEqual(len(self.played), 4)
        self.assertEqual(self.decoded, [M4A])  # Räume vor dem Decodieren prüfen

    def test_size_limits(self):
        self.assertEqual(self.upload(data=b"")[0], 400)
        # nur der Header: der Dienst lehnt anhand Content-Length ab, ohne 10 MiB zu lesen
        head = (f"POST /announce/audio?rooms=Kind2 HTTP/1.1\r\nHost: x\r\nContent-Type: audio/mp4\r\n"
                f"Content-Length: {app.MAX_AUDIO_BODY + 1}\r\n\r\n").encode()
        self.assertIn(" 400 ", self.raw(head))
        self.assertEqual(self.decoded, [])

    def test_decode_error_400(self):
        status, body = self.upload(data=b"kaputt")
        self.assertEqual(status, 400)
        self.assertIn("keine lesbare Audiodatei", body)
        self.assertEqual(self.played, [])

    def test_parallel_upload_503(self):  # Decodieren ist teuer: immer nur ein Upload gleichzeitig
        self.srv.upload_lock.acquire()
        try:
            self.assertEqual(self.upload()[0], 503)
        finally:
            self.srv.upload_lock.release()
        self.assertEqual(self.decoded, [])
        self.assertEqual(self.upload()[0], 200)  # Lock wurde wieder freigegeben

    def test_truncated_body_400(self):  # abgerissenes WLAN: keine halbe Aufnahme abspielen
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"POST /announce/audio?rooms=Kind2 HTTP/1.1\r\nHost: x\r\nContent-Type: audio/mp4\r\n"
                      b"Content-Length: 100\r\n\r\nkaputt")
            s.shutdown(socket.SHUT_WR)
            self.assertIn(" 400 ", s.recv(4096).decode())
        self.assertEqual(self.decoded, [])

    def test_repeated_rooms_param(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/announce/audio?rooms=Kind2&rooms=K%C3%BCche", M4A, {"Content-Type": "audio/mp4"})
        self.assertEqual(c.getresponse().status, 200)
        self.assertEqual({p[0] for p in self.played}, {"Kind2", "Küche"})

    def test_partial_failure_502(self):
        self.behaviour["Kind1"] = "nicht erreichbar"
        status, body = self.upload(rooms="Kind1,Kind2")
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["results"], {"Kind1": "nicht erreichbar", "Kind2": "ok"})


def _m4a(seconds: float, rate=44100) -> bytes:
    """Erzeugt eine echte AAC-M4A-Datei (Sinuston, stereo) – wie eine iPhone-Aufnahme."""
    import av, numpy as np

    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as out:
        stream = out.add_stream("aac", rate=rate, layout="stereo")
        n = int(seconds * rate)
        t = np.arange(n) / rate
        pcm = (0.3 * np.sin(2 * math.pi * 440 * t)).astype(np.float32)
        for start in range(0, n, 1024):
            chunk = np.stack([pcm[start:start + 1024]] * 2)  # planar float: (Kanäle, Samples)
            frame = av.AudioFrame.from_ndarray(chunk, format="fltp", layout="stereo")
            frame.sample_rate = rate
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    return buf.getvalue()


def _wav(rate: int, samples: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x10\x00" * samples)
    return buf.getvalue()


def _ima_adpcm_wav(rate: int, block_align: int) -> bytes:
    """WAV mit IMA-ADPCM (Format 0x11) und genau einem riesigen Block → ein einziger Decoder-Frame."""
    import struct
    spb = (block_align - 4) * 2 + 1  # Samples pro Block (mono, 4 bit)
    fmt = struct.pack("<HHIIHHHH", 0x11, 1, rate, rate * block_align // spb or 1, block_align, 4, 2, spb)
    data = bytes(block_align)
    body = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _has_av():
    try:
        import av  # noqa: F401
        return True
    except ImportError:
        return False


# In CI erzwungen (REQUIRE_CONTAINER_TESTS=1), damit ein fehlendes PyAV nicht als „übersprungen“ durchrutscht
@unittest.skipUnless(_has_av() or os.environ.get("REQUIRE_CONTAINER_TESTS"), "PyAV fehlt – Test läuft im Container")
class DecodeTest(unittest.TestCase):
    def test_m4a_to_wav(self):
        wav = app.audio_to_wav(_m4a(2.0))
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, app.AUDIO_RATE))
            self.assertAlmostEqual(w.getnframes() / w.getframerate(), 2.0, delta=0.2)

    def test_too_long_rejected(self):
        with self.assertRaisesRegex(app.BadRequest, "60"):
            app.audio_to_wav(_m4a(app.MAX_AUDIO_SECONDS + 2))

    def test_low_sample_rate_rejected_before_resampling(self):
        # Speicherbombe: EIN ADPCM-Block mit 65529 Samples bei 100 Hz = 655 s; hochgerechnet auf 22,05 kHz
        # wären das Hunderte MB, bevor die 60-s-Grenze greift. Muss vorher an der Abtastrate scheitern.
        with self.assertRaisesRegex(app.BadRequest, "Abtastrate"):
            app.audio_to_wav(_ima_adpcm_wav(rate=100, block_align=32768))

    def test_8khz_wav_ok(self):
        wav = app.audio_to_wav(_wav(rate=8000, samples=16000))
        with wave.open(io.BytesIO(wav)) as w:
            self.assertAlmostEqual(w.getnframes() / w.getframerate(), 2.0, delta=0.1)

    def test_sdp_does_not_open_network(self):  # FFmpeg darf keine Protokolle (RTP/UDP/HTTP) öffnen
        sdp = b"v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=x\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 45678 RTP/AVP 0\r\n"
        t0 = time.monotonic()
        with self.assertRaisesRegex(app.BadRequest, "keine lesbare Audiodatei"):
            app.audio_to_wav(sdp)
        self.assertLess(time.monotonic() - t0, 3)

    def test_garbage_rejected(self):
        for data in (b"kein audio" * 100, b"\x00" * 10):
            with self.subTest(data[:8]), self.assertRaisesRegex(app.BadRequest, "keine lesbare Audiodatei"):
                app.audio_to_wav(data)


if __name__ == "__main__":
    unittest.main()
