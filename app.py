"""Sonos-Durchsage: Text per HTTP annehmen, mit Piper sprechen, als native Sonos-Ansage abspielen. Siehe SPEC.md."""
import asyncio, io, ipaddress, json, logging, os, re, secrets, sys, threading, time, unicodedata, urllib.parse, wave
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("sonos-announcer")

ROOM_TIMEOUT = 8  # s je Box; die Lib bekommt 10 s, damit dieser Timeout zuerst greift
FETCH_WAIT = 5  # s, bis mindestens eine Box den Clip abgeholt haben muss
SYNTH_WAIT = 10  # s Warten auf die Sprachausgabe, danach 503 – verhindert verspätete Durchsagen bei Stau
MAX_BODY = 4096
MAX_MCP_BODY = 65536  # claude.ai schickt _meta (clientInfo, Capabilities) mit
MAX_AUDIO_BODY = 10 * 1024 * 1024  # iPhone-Aufnahme, 60 s AAC sind deutlich kleiner
MAX_AUDIO_SECONDS = 60
AUDIO_RATE = 22050  # WAV für Sonos: 16 bit mono; Sprache braucht nicht mehr
MAX_TEXT = 300
DEFAULT_MODEL = "/app/voice/de_DE-thorsten-medium.onnx"
CLIP_PATH = re.compile(r"^/clips/([A-Za-z0-9_-]+)\.wav$")


class ConfigError(ValueError):
    pass


class BadRequest(ValueError):
    pass


@dataclass(frozen=True)
class Room:
    name: str
    ip: str
    volume: int
    player_id: str


@dataclass
class Config:
    base_url: str
    rooms: dict  # norm(name) -> Room, in Konfigurationsreihenfolge


def norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).strip().casefold()


def load_config(env) -> Config:
    base = env.get("BASE_URL", "").strip().rstrip("/")
    if not re.fullmatch(r"http://[A-Za-z0-9.-]+(:\d{1,5})?", base):
        raise ConfigError("BASE_URL muss http://<NAS-IP>:<Port> sein (ohne Pfad, kein https)")
    rooms = {}
    for part in filter(None, (p.strip() for p in env.get("ROOMS", "").split(","))):
        name, sep, rest = (x.strip() for x in part.partition("="))
        fields = [f.strip() for f in rest.split(":")]
        if not sep or not name or len(fields) != 3:
            raise ConfigError(f"ROOMS: '{part}' hat nicht das Format Name=IP:Lautstärke:PlayerID")
        ip, vol, pid = fields
        try:
            ipaddress.IPv4Address(ip)
            vol = int(vol)
        except ValueError:
            raise ConfigError(f"ROOMS: ungültige IP oder Lautstärke in '{part}'") from None
        if not 1 <= vol <= 100:
            raise ConfigError(f"ROOMS: Lautstärke 1–100 in '{part}'")
        if not re.fullmatch(r"RINCON_[0-9A-Za-z]+", pid):
            raise ConfigError(f"ROOMS: Player-ID muss mit RINCON_ beginnen in '{part}'")
        key = norm(name)
        if key == "alle" or key in rooms:
            raise ConfigError(f"ROOMS: Name '{name}' ist reserviert oder doppelt")
        rooms[key] = Room(name, ip, vol, pid)
    if not rooms:
        raise ConfigError("ROOMS fehlt oder ist leer")
    return Config(base, rooms)


def parse_rooms(value, cfg: Config) -> list:
    if isinstance(value, str):
        items = re.split(r"[\n,]", value)  # Kurzbefehl schickt Listen oft als Zeilen-Text
    elif isinstance(value, list) and all(isinstance(x, str) for x in value):
        items = value
    else:
        raise BadRequest("rooms fehlt oder ist weder Liste noch Text")
    given = {}  # norm -> erste Original-Schreibweise (für Fehlermeldungen), entfernt zugleich Duplikate
    for x in items:
        if x.strip():
            given.setdefault(norm(x), x.strip())
    keys = list(given)
    if not keys:
        raise BadRequest("rooms ist leer")
    unknown = [given[k] for k in keys if k != "alle" and k not in cfg.rooms]
    if unknown:
        allowed = ", ".join(["alle"] + [r.name for r in cfg.rooms.values()])
        raise BadRequest(f"Unbekannter Raum: {', '.join(unknown)}. Erlaubt: {allowed}")
    if "alle" in keys:
        return list(cfg.rooms.values())
    return [cfg.rooms[k] for k in keys]


class ClipStore:
    """Clips im RAM: zufällige ID, Ablaufzeit, Obergrenze, Abruf-Zähler."""

    def __init__(self, ttl=300, max_clips=20, clock=time.monotonic):
        self._ttl, self._max, self._clock = ttl, max_clips, clock
        self._clips = OrderedDict()  # id -> [data, expires, fetches]
        self._cond = threading.Condition()

    def _purge(self):
        now = self._clock()
        for cid in [c for c, v in self._clips.items() if v[1] <= now]:
            del self._clips[cid]

    def put(self, data: bytes) -> str:
        with self._cond:
            self._purge()
            cid = secrets.token_urlsafe(16)
            self._clips[cid] = [data, self._clock() + self._ttl, 0]
            while len(self._clips) > self._max:
                self._clips.popitem(last=False)
            return cid

    def get(self, cid: str, count=True):
        with self._cond:
            self._purge()
            entry = self._clips.get(cid)
            if entry is None:
                return None
            if count:
                entry[2] += 1
                self._cond.notify_all()
            return entry[0]

    def wait_fetched(self, cid: str, timeout: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: cid in self._clips and self._clips[cid][2] > 0, timeout)


async def _play_all(play, rooms, url) -> dict:
    async def one(room):
        try:
            async with asyncio.timeout(ROOM_TIMEOUT):
                return await play(room, url)
        except TimeoutError:  # vor OSError prüfen: TimeoutError ist eine Unterklasse
            return "timeout"
        except Exception as e:  # eine kaputte Box darf die anderen nicht stören
            log.warning("%s: %r", room.name, e)
            return "nicht erreichbar"

    return dict(zip([r.name for r in rooms], await asyncio.gather(*(one(r) for r in rooms))))


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "sonos-announcer"

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _send(self, status, body=b"", ctype="application/json", head_only=False, extra=None):
        self.send_response(status)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _json(self, status, obj, head_only=False, extra=None):
        self._send(status, json.dumps(obj).encode(), head_only=head_only, extra=extra)

    def _clip(self, head_only):
        m = CLIP_PATH.match(self.path)
        data = self.server.store.get(m.group(1), count=not head_only) if m else None
        if m:
            log.info("Clip %s… %s %s von %s", m.group(1)[:6], self.command, 200 if data else 404, self.client_address[0])
        if data is None:
            return self._json(404, {"error": "nicht gefunden"}, head_only)
        self._send(200, data, "audio/wav", head_only)

    def do_GET(self):
        if self.path.partition("?")[0] == "/mcp":  # kein Server-Push-Stream (zustandslos)
            return self._json(405, {"error": "nur POST"}, extra={"Allow": "POST"})
        self._clip(head_only=False)

    def do_HEAD(self):
        self._clip(head_only=True)

    def do_DELETE(self):
        if self.path.partition("?")[0] == "/mcp":
            return self._json(405, {"error": "nur POST"}, extra={"Allow": "POST"})
        self._json(404, {"error": "nicht gefunden"})

    def _is_json(self):
        return self.headers.get("Content-Type", "").split(";")[0].strip().lower() == "application/json"

    def _read_body(self, limit) -> bytes:
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise BadRequest("Content-Length fehlt oder ist ungültig") from None
        if not 1 <= n <= limit:
            raise BadRequest(f"Body muss 1–{limit} Bytes groß sein")
        raw = self.rfile.read(n)
        if len(raw) != n:  # Verbindung abgerissen: keine halbe Aufnahme abspielen
            raise BadRequest("Body unvollständig")
        return raw

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if path not in ("/announce", "/announce/audio", "/mcp"):
            return self._json(404, {"error": "nicht gefunden"})
        # DNS-Rebinding: Browser senden bei POST immer Origin; unsere Clients (Kurzbefehl, Claude) nicht
        if "Origin" in self.headers:
            log.warning("Origin abgelehnt auf %s: %s", path, self.headers["Origin"])
            return self._json(403, rpc_error(None, -32600, "Origin nicht erlaubt") if path == "/mcp" else {"error": "Origin nicht erlaubt"})
        if path == "/announce/audio":
            return self._announce_audio(query)
        if not self._is_json():  # CSRF: erzwingt bei Browsern einen Preflight, den wir nicht beantworten
            return self._json(415, {"error": "Content-Type muss application/json sein"})
        try:
            raw = self._read_body(MAX_MCP_BODY if path == "/mcp" else MAX_BODY)
        except BadRequest as e:
            return self._json(400, {"error": str(e)} if path == "/announce" else rpc_error(None, -32600, str(e)))
        if path == "/mcp":
            status, reply = mcp_handle(self.server, raw, self.headers)
            return self._send(202) if reply is None else self._json(status, reply)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise BadRequest("Body muss ein JSON-Objekt sein")
            text, rooms = validate(body, self.server.config)
        except ValueError as e:  # BadRequest und JSONDecodeError
            return self._json(400, {"error": str(e) if isinstance(e, BadRequest) else "Body ist kein gültiges JSON"})
        self._json(*announce(self.server, rooms, lambda: self.server.synth(text)))

    def _announce_audio(self, query):
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        # audio/* und octet-stream sind keine CORS-„einfachen“ Typen → Browser bräuchten einen Preflight
        if not (ctype.startswith("audio/") or ctype == "application/octet-stream"):
            return self._json(415, {"error": "Content-Type muss audio/* oder application/octet-stream sein"})
        # Lesen (bis 10 MiB) + Decodieren ist teuer: nur ein Upload gleichzeitig, sonst sofort 503
        if not self.server.upload_lock.acquire(blocking=False):
            return self._json(503, {"error": "beschäftigt, bitte gleich nochmal"})
        try:
            data = self._read_body(MAX_AUDIO_BODY)
            rooms = parse_rooms(",".join(urllib.parse.parse_qs(query).get("rooms", [])) or None, self.server.config)
            wav = self.server.decode(data)
        except BadRequest as e:
            return self._json(400, {"error": str(e)})
        finally:
            self.server.upload_lock.release()
        self._json(*announce(self.server, rooms, lambda: wav))


def audio_to_wav(data: bytes) -> bytes:
    """Beliebige Aufnahme (M4A/AAC vom iPhone, CAF, MP3, …) → WAV 16 bit mono. Sonos spielt M4A-Clips nicht ab."""
    pcm, limit, seconds = bytearray(), MAX_AUDIO_SECONDS * AUDIO_RATE * 2, 0.0
    too_long = BadRequest(f"Aufnahme ist länger als {MAX_AUDIO_SECONDS} s")
    try:
        import av

        # protocol_whitelist none: FFmpeg darf aus der Datei heraus nichts öffnen (SDP → RTP/UDP, Playlists → HTTP)
        with av.open(io.BytesIO(data), options={"protocol_whitelist": "none"}) as container:
            if not container.streams.audio:
                raise BadRequest("keine lesbare Audiodatei")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=AUDIO_RATE)
            for frame in container.decode(container.streams.audio[0]):
                # vor dem Hochrechnen prüfen: 100 Hz im Header machen aus 64 KiB sonst Hunderte MB
                if not 8000 <= frame.sample_rate <= 192000:
                    raise BadRequest("Abtastrate nicht unterstützt (8–192 kHz)")
                seconds += frame.samples / frame.sample_rate
                if seconds > MAX_AUDIO_SECONDS:
                    raise too_long
                for out in resampler.resample(frame):
                    pcm += out.to_ndarray().tobytes()
                if len(pcm) > limit:  # früh abbrechen, nicht erst alles decodieren
                    raise too_long
            for out in resampler.resample(None):  # Resampler leeren
                if out is not None:
                    pcm += out.to_ndarray().tobytes()
    except BadRequest:
        raise
    except Exception as e:  # FFmpeg-Fehler aller Art: kaputte oder keine Audiodatei
        log.warning("Aufnahme nicht lesbar: %r", e)
        raise BadRequest("keine lesbare Audiodatei") from None
    if not pcm:
        raise BadRequest("keine lesbare Audiodatei")
    if len(pcm) > limit:
        raise too_long
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO_RATE)
        w.writeframes(bytes(pcm))
    return buf.getvalue()


def validate(args: dict, cfg: Config):
    text = args.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_TEXT:
        raise BadRequest(f"text muss 1–{MAX_TEXT} Zeichen lang sein")
    return text.strip(), parse_rooms(args.get("rooms"), cfg)


def announce(srv, rooms: list, produce):
    """Gemeinsamer Kern für /announce, /announce/audio und MCP. `produce()` liefert das WAV.
    Rückgabe: (HTTP-Status, Antwort-Objekt)."""
    t0 = time.monotonic()
    # Piper/espeak nicht thread-sicher; der Lock deckelt zugleich die CPU-Last
    if not srv.synth_lock.acquire(timeout=SYNTH_WAIT):
        return 503, {"error": "beschäftigt, bitte gleich nochmal"}
    try:
        wav = produce()
    except Exception:
        log.exception("Sprachausgabe fehlgeschlagen")
        return 500, {"error": "Sprachausgabe fehlgeschlagen"}
    finally:
        srv.synth_lock.release()
    cid = srv.store.put(wav)
    results = asyncio.run(_play_all(srv.play, rooms, f"{srv.config.base_url}/clips/{cid}.wav"))
    accepted = [name for name, r in results.items() if r == "ok"]
    if accepted and not srv.store.wait_fetched(cid, FETCH_WAIT):
        results.update(dict.fromkeys(accepted, "nicht abgeholt"))  # meist BASE_URL/Firewall falsch
    log.info("Durchsage: %s (%.1f s)", results, time.monotonic() - t0)
    return (200 if all(r == "ok" for r in results.values()) else 502), {"results": results}


# --- MCP (Spec 2026-07-28 zustandslos + Legacy mit initialize), siehe SPEC.md §4 ---------------------------------
MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "sonos-announcer", "version": "1.0.0"}
META = "io.modelcontextprotocol/"
CACHE = {"ttlMs": 0, "cacheScope": "private"}  # Pflicht in 2026-07-28 für discover/tools/list; 0 = nicht cachen


class RpcError(Exception):
    def __init__(self, code, message, data=None, status=400):
        super().__init__(message)
        self.code, self.data, self.status = code, data, status


def rpc_error(mid, code, message, data=None):
    err = {"code": code, "message": message} | ({"data": data} if data is not None else {})
    return {"jsonrpc": "2.0", "id": mid, "error": err}


def tool_definition(cfg: Config) -> dict:
    return {
        "name": "sonos-announce",
        "title": "Sonos-Durchsage",
        "description": "Spricht einen kurzen deutschen Text als Durchsage auf Sonos-Lautsprechern im Haus, "
                       "z. B. um die Kinder zum Essen zu rufen. Laufende Musik läuft danach weiter. "
                       "Liefert pro Raum 'ok' oder einen Fehler.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT, "description": "Was gesagt werden soll"},
                "rooms": {"type": "array", "minItems": 1, "description": "Zielräume; 'alle' für alle Räume",
                          "items": {"type": "string", "enum": ["alle"] + [r.name for r in cfg.rooms.values()]}},
            },
            "required": ["text", "rooms"],
            "additionalProperties": False,
        },
    }


def _tool_result(text, is_error):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _call_tool(srv, params) -> dict:
    if params.get("name") != "sonos-announce":
        raise RpcError(-32602, f"Unknown tool: {params.get('name')}", status=200)
    args = params.get("arguments")
    if not isinstance(args, dict):
        raise RpcError(-32602, "arguments muss ein Objekt sein", status=200)
    try:
        text, rooms = validate(args, srv.config)
    except BadRequest as e:  # Eingabefehler als Tool-Ergebnis, damit das Modell korrigieren kann
        return _tool_result(str(e), True)
    status, reply = announce(srv, rooms, lambda: srv.synth(text))
    if "results" not in reply:
        return _tool_result(reply["error"], True)
    return _tool_result("\n".join(f"{room}: {r}" for room, r in reply["results"].items()), status != 200)


def mcp_handle(srv, raw: bytes, headers):
    """Liefert (HTTP-Status, JSON-RPC-Antwort) oder (202, None) für Notifications."""
    try:
        msg = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: tief verschachteltes JSON (Python 3.13)
        return 400, rpc_error(None, -32700, "Parse error")
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return 400, rpc_error(None, -32600, "Invalid Request (keine Batches)")
    mid, method, params = msg.get("id"), msg["method"], msg.get("params", {})
    if "id" not in msg:
        return 202, None  # Notifications brauchen keine Antwort (beide Ären)
    if isinstance(mid, bool) or not isinstance(mid, (str, int)):  # MCP: id nie null; NaN/inf sind floats
        return 400, rpc_error(None, -32600, "Invalid Request: id muss String oder Ganzzahl sein")
    meta = params.get("_meta") if isinstance(params, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    header_version = headers.get("MCP-Protocol-Version")
    # wie das offizielle SDK: modern per _meta oder per Header, der keine Handshake-Version ist
    modern = META + "protocolVersion" in meta or (
        header_version is not None and header_version not in LEGACY_VERSIONS)
    try:
        if not isinstance(params, dict):
            raise RpcError(-32602, "params muss ein Objekt sein")
        if modern:  # Prüfreihenfolge wie im SDK: _meta → Header → Version
            version = meta.get(META + "protocolVersion")
            if not isinstance(version, str) or not isinstance(meta.get(META + "clientCapabilities"), dict):
                raise RpcError(-32602, "Invalid params: _meta protocolVersion/clientCapabilities fehlt")
            # shortcut: Mcp-Name im Base64-Sentinel-Format wird nicht dekodiert; unser Werkzeugname ist ASCII
            if (header_version != version or headers.get("Mcp-Method") != method
                    or (method == "tools/call" and headers.get("Mcp-Name") != params.get("name"))):
                raise RpcError(-32020, "Header mismatch: MCP-Protocol-Version/Mcp-Method/Mcp-Name passen nicht zum Body")
            if version not in MODERN_VERSIONS:
                raise RpcError(-32022, "Unsupported protocol version",
                               {"supported": [*MODERN_VERSIONS, *LEGACY_VERSIONS], "requested": version})
        if method == "tools/list":
            result = {"tools": [tool_definition(srv.config)]} | (CACHE if modern else {})
        elif method == "tools/call":
            result = _call_tool(srv, params)
        elif modern and method == "server/discover":
            result = {"supportedVersions": list(MODERN_VERSIONS), "capabilities": {"tools": {}}} | CACHE
        elif not modern and method == "initialize":
            requested = params.get("protocolVersion")
            result = {"protocolVersion": requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0],
                      "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
        elif not modern and method == "ping":
            result = {}
        else:  # Legacy: 404 hieße dort „Sitzung abgelaufen“ → 200 mit Fehler
            raise RpcError(-32601, f"Method not found: {method}", status=404 if modern else 200)
    except RpcError as e:  # Legacy-Clients (SDK 1.x) hängen bei 4xx bzw. deuten 404 als „Sitzung beendet“
        return (e.status if modern else 200), rpc_error(mid, e.code, str(e), e.data)
    if modern:
        result = {"resultType": "complete", **result, "_meta": {META + "serverInfo": SERVER_INFO}}
    return 200, {"jsonrpc": "2.0", "id": mid, "result": result}


def make_server(config, synth, play, host="0.0.0.0", port=8080) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    srv.config, srv.synth, srv.play = config, synth, play
    srv.store, srv.synth_lock, srv.decode = ClipStore(), threading.Lock(), audio_to_wav
    srv.upload_lock = threading.Lock()
    return srv


def piper_synth(model_path):
    from piper_tts import PiperVoice

    voice = PiperVoice.load(model_path)

    def synth(text: str) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:  # erst schließen, dann lesen: sonst steht Länge 0 im WAV-Header
            voice.synthesize_wav(text, w)
        return buf.getvalue()

    return synth


async def sonos_play(room: Room, url: str) -> str:
    from sonos_websocket import SonosWebsocket

    # Player-ID spart zwei Zusatzbefehle. Lib-Timeout > ROOM_TIMEOUT: unser Timeout greift zuerst,
    # die Lib sendet loadAudioClip also nie erneut (sonst doppelte Ansage bei langsamer Box).
    ws = SonosWebsocket(room.ip, player_id=room.player_id, timeout=ROOM_TIMEOUT + 2)
    try:
        header, body = await ws.play_clip(url, room.volume)
    finally:
        await ws.close()
    return "ok" if header.get("success") else f"abgelehnt: {body.get('errorCode', '?')}"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    try:
        cfg = load_config(os.environ)
    except ConfigError as e:
        log.error("Konfigurationsfehler: %s", e)
        return 2
    srv = make_server(cfg, piper_synth(os.environ.get("VOICE_MODEL", DEFAULT_MODEL)), sonos_play)
    log.info("Bereit auf :8080 – Räume: %s – Clips unter %s/clips/", ", ".join(r.name for r in cfg.rooms.values()), cfg.base_url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:  # STOPSIGNAL SIGINT im Dockerfile → sauberes Beenden
        log.info("Beendet")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
