# Spec: Sonos-Durchsage als Docker-Dienst (NAS)

Stand: 2026-12-12 · Version 6 (Audio-Aufnahme vom iPhone) · Status: freigegeben

> Öffentliches Repo: Raumnamen, IPs und Player-IDs in diesem Dokument sind **Platzhalter**. Die echten Werte stehen
> nur in der lokalen `.env` (nie eingecheckt).

## 1. Ziel

Einseitige Sprechanlage: Ein iPhone-Kurzbefehl („Hey Siri, Durchsage“) schickt diktierten Text und eine
Raumauswahl an einen Dienst im Heimnetz (Synology DS1823xs+). Der Dienst erzeugt daraus Sprache (Piper, Stimme
*thorsten*) und spielt sie als native Sonos-Ansage. Laufende Musik läuft danach weiter.

## 2. Belegte Fakten (2026-12-12)

| Fakt | Beleg |
|---|---|
| `audioClip:1/loadAudioClip`: laufende Musik pausiert nicht, Lautstärke danach unverändert. Ob/wie stark sie während der Ansage abgesenkt wird, ist **nicht gemessen**. | Kind2: Track 0:17 → 0:22, vol 18 → 18 |
| Pausierte/gestoppte Boxen bleiben pausiert/gestoppt | Kind1, Kind2, Schlafzimmer vorher/nachher identisch |
| Alle vier Zielboxen melden `AUDIO_CLIP` | `/api/v1/players/local/info` |
| Getestet wurde nur **MP3** (macOS `say` bzw. Piper→ffmpeg), vom Mac, mit mDNS-Host + Player-ID | 5 Live-Tests `ok` (Play:1 + Play:3) |
| `sonos-websocket` 0.2.0: `play_clip` meldet nur „Befehl angenommen“, nicht „abgeholt/gespielt“; Timeout 6 s × 2 Versuche, bei Timeout wird `loadAudioClip` **erneut gesendet**; ohne `player_id` zwei Zusatzbefehle pro Aufruf | Quellcode |
| `get_player_id()` per IP liefert die richtige RINCON-ID für alle vier Boxen | Test |
| `piper-tts` 1.9.1: Wheels Linux x86_64 (cp39-abi3); Import `piper_tts`; `PiperVoice.load(model)`, `voice.synthesize_wav(text, wave.Wave_write)` | PyPI, `inspect` |
| DS1823xs+ = AMD Ryzen V1780B (x86_64) | Modell |

**Spike D0 (2026-12-12):** Piper-WAV (22,05 kHz, mono, 16 bit, im Speicher erzeugt) auf Kind2 (Play:1) und Küche (Play:3): `success=True`, je **ein** `GET` nach der Befehlsbestätigung, kein `HEAD`, kein `Range`, User-Agent `Sonos/… (ZPS12|ZPS3)`; von dir in beiden Räumen gehört.

## 3. Räume und Voraussetzungen

| Raum | Modell | IP | Player-ID |
|---|---|---|---|
| Kind1 | Play:1 | 192.168.1.101 | RINCON_000000000001 |
| Kind2 | Play:1 | 192.168.1.100 | RINCON_000000000002 |
| Schlafzimmer | Play:3 | 192.168.1.106 | RINCON_000000000003 |
| Küche | Play:3 | 192.168.1.102 | RINCON_000000000004 |
| Wohnzimmer | Playbar (+ Sub) | 192.168.1.99 | RINCON_000000000005 |

Wohnzimmer (seit 2026-12-12 dabei): Ansagen gehen an die **Playbar** (Hauptgerät mit `AUDIO_CLIP`); der Sub hat
kein `AUDIO_CLIP` und wird nicht angesprochen. Voraussetzungen (README):
- feste IP im Router für die vier Boxen **und das NAS** (die NIC im selben Subnetz wie die Boxen)
- Port 8080 auf dem NAS frei und in der DSM-Firewall für das LAN offen; keine Client-Isolation im WLAN
- **keine** Portfreigabe ins Internet; von unterwegs nur per VPN

## 4. Schnittstelle

### `POST /announce`
Prüfreihenfolge (jeder Schritt bricht ab):
Keine Authentifizierung (Entscheidung 2026-12-12, siehe §9).
0. `Origin`-Header vorhanden → `403` (wird geloggt), dann `Content-Type: application/json` → sonst `415` (s. u.)
1. `Content-Length` vorhanden, Ganzzahl, `1 ≤ n ≤ 4096` → sonst `400`
2. Body lesen, JSON-Objekt → sonst `400`
3. `text`: String, nach `strip()` 1–300 Zeichen → sonst `400`
4. `rooms` (**Pflicht**): JSON-Array von Strings **oder** String mit Zeilenumbruch/Komma als Trenner
   (so liefert der Kurzbefehl Listen). Vergleich nach `unicodedata.normalize("NFC", s).strip().casefold()`.
   Wert `alle` = alle konfigurierten Räume. Leer/unbekannter Raum → `400`. Duplikate werden entfernt.

Ablauf: Text → WAV (Piper, im Speicher, globaler Lock) → Clip-Store → `play_clip(url, volume)` an alle Zielräume
parallel, je Raum `asyncio.timeout(8)` → danach bis 5 s warten, bis der Clip **mindestens einmal abgerufen** wurde
(Zähler pro Clip-ID; Quell-IP wird nicht ausgewertet, da hinter Docker-NAT unzuverlässig).

Antwort: Body `{"results": {"<Raum>": "ok" | "<Fehler>"}}`, Fehlertexte: `"timeout"`, `"nicht erreichbar"`,
`"abgelehnt: <errorCode>"`, `"nicht abgeholt"` (kein Abruf binnen 5 s → betrifft alle angenommenen Räume).
Status `200` wenn alle `ok`, sonst `502`. `503`, wenn die Sprachausgabe > 10 s belegt ist (Stau → keine verspäteten
Durchsagen). `500`, wenn Piper scheitert.

### `POST /announce/audio?rooms=…` – eigene Aufnahme abspielen (nur Heimnetz)

Zweck: Im iPhone-Kurzbefehl eingesprochene Aufnahme (echte Elternstimme) auf Sonos abspielen. Nur im LAN – der
Cloudflare-Tunnel veröffentlicht weiterhin nur `/mcp` (Entscheidung 2026-12-12).

**Belegt (Live 2026-12-12):** dieselbe AAC-M4A-Aufnahme über `/announce/audio` (→ WAV) auf Kind2 (Play:1): `200 ok`,
von dir **gehört**. **Spike davor:** Kind2 (Play:1) nimmt einen M4A/AAC-Clip an (`success=True`) und holt ihn ab (`GET`),
spielt ihn aber **nicht** ab (von dir bestätigt). „Abgeholt“ beweist also nur bei MP3/WAV „gespielt“. Deshalb wird
**jede** Aufnahme serverseitig nach WAV (PCM 16 bit, mono, 22,05 kHz) umgewandelt – nie die Originaldatei ausgeliefert.

Prüfreihenfolge:
1. `Origin`-Header → `403`.
2. `Content-Type` beginnt mit `audio/` oder ist `application/octet-stream` → sonst `415`. (Beide sind keine
   CORS-„einfachen“ Typen → Browser bräuchten einen Preflight; `multipart/form-data` wird bewusst **nicht** angenommen.)
3. `Content-Length` 1 Byte … 10 MiB → sonst `400`.
4. Query-Parameter `rooms` Pflicht, gleiche Regeln wie `/announce` (Komma/Zeilen getrennt, `alle`, Groß/klein egal).
5. Umwandlung mit **PyAV** (FFmpeg-Bibliotheken im Wheel): erster Audio-Stream → WAV. Nicht lesbar/kein Audio → `400`
   „keine lesbare Audiodatei“. Länger als **60 s** → `400` (Abbruch beim Decodieren, nicht erst danach).
   Härtung (Code-Review 2026-12-12): Abtastrate je Frame 8–192 kHz und Sekunden **vor** dem Hochrechnen prüfen
   (sonst: 64-KiB-ADPCM mit 10 Hz → > 3 GB RAM); `protocol_whitelist=none` (sonst öffnet eine hochgeladene SDP-Datei
   UDP-Ports); nur **ein** Upload gleichzeitig (sonst `503`); unvollständiger Body → `400`; mehrfaches `rooms` wird
   zusammengeführt.
6. Weiter wie `/announce`: Clip-Store, Abspielen parallel, Abruf-Prüfung, gleiche Antwort `{"results": …}`, `200`/`502`/`503`.
   Der Synthese-Lock gilt auch hier (eine Ausgabe nach der anderen, CPU-Deckel).

Logging: Räume, Ergebnis, Dauer der Aufnahme – nie der Inhalt.

### `GET|HEAD /clips/<id>.wav`
 `Content-Type: audio/wav`, `Content-Length`, kein `Range`
(immer vollständig, `200`). ID = `secrets.token_urlsafe(16)`. Ablauf 5 min (`time.monotonic`), max. 20 Clips
(älteste fliegen raus). Unbekannt/abgelaufen → `404`.

Alle anderen Pfade → `404`. Handler-Socket-Timeout 10 s.

### Logging (stdout, Container-Log)
Eine Zeile pro Durchsage (Räume, Ergebnis je Raum, Dauer) und pro Clip-Abruf (ID-Präfix, Status).
**Kein** Durchsage-Text im Log.

### `POST /mcp` – MCP-Server (Streamable HTTP, zustandslos)

Zweck: Claude kann Durchsagen auslösen – Claude Code direkt im LAN; claude.ai, App und Claude Desktop (Connectors
laufen über Anthropics Server) nur über den Cloudflare-Hostnamen (Tunnel + Access „Managed OAuth“ mit Google-Login). **Absicherung liegt komplett bei Cloudflare** (Entscheidung 2026-12-12): der Dienst
prüft **kein** `Cf-Access-Jwt-Assertion`. Der Tunnel veröffentlicht **nur den Pfad
`/mcp`**; `/announce` und `/clips` sind aus dem Internet nicht erreichbar. `BASE_URL` bleibt die LAN-Adresse.
**Akzeptiertes Restrisiko:** ist die Access-Anwendung falsch oder gar nicht vor dem Tunnel-Hostnamen, ist `/mcp`
offen im Internet (jeder kann Durchsagen auslösen) – der Dienst fällt nicht verschlossen aus. Nachrüstbar (JWT-Prüfung gegen `<team>.cloudflareaccess.com/cdn-cgi/access/certs`, Issuer, Audience).

Quelle: MCP-Spezifikation **2026-07-28** (zustandslos, kein `initialize`, Metadaten pro Request) plus
**Rückwärtskompatibilität** („dual-era“) für ältere Clients mit `initialize` (2025-03-26 … 2025-11-25), weil
unbekannt ist, welche Version claude.ai aktuell spricht. Eigene Implementierung, nur Standardbibliothek.

Gemeinsame Regeln:
- Nur `POST`; `GET`/`DELETE /mcp` → `405` mit `Allow: POST`. Ein `Origin`-Header → `403` (kein Browser-Client
  vorgesehen; DNS-Rebinding, Pflicht laut Spec). `Content-Type: application/json` Pflicht (Media-Type ohne Parameter
  verglichen). Body ≤ 64 KiB (claude.ai schickt `_meta` mit), ein JSON-RPC-Objekt (keine Batches) → sonst `400`/`-32600`. Notifications (ohne `id`) → `202` ohne Body. Antworten immer `application/json`, nie SSE.
- `Mcp-Session-Id` wird ignoriert, nie vergeben.

Ära-Erkennung pro Request:
- **Modern**: `params._meta` enthält `protocolVersion` **oder** Header `MCP-Protocol-Version` ist gesetzt und keine
  Handshake-Version (wie das offizielle SDK). Prüfreihenfolge wie im SDK:
  1. `_meta.protocolVersion`/`_meta.clientCapabilities` fehlt → `400`, `-32602`
  2. `MCP-Protocol-Version` ≠ `_meta`-Version, `Mcp-Method` ≠ `method`, bei `tools/call` `Mcp-Name` ≠ `params.name`
     → `400`, `-32020` (HeaderMismatch)
  3. Version ≠ `2026-07-28` → `400`, `-32022`, `data.supported = ["2026-07-28","2025-11-25","2025-06-18","2025-03-26"]`
     (Legacy-Versionen mit, damit Dual-Era-Clients auf `initialize` zurückfallen), `data.requested`
  - Methoden: `server/discover` (`supportedVersions: ["2026-07-28"]`, `capabilities.tools`), `tools/list`,
    `tools/call`; sonst `404` + `-32601`.
  - Ergebnisse: `"resultType": "complete"`, `_meta["io.modelcontextprotocol/serverInfo"]`; `server/discover` und
    `tools/list` zusätzlich `ttlMs: 0`, `cacheScope: "private"` (Pflichtfelder – ohne sie scheitert SDK 2.3.0).
- **Legacy** (kein modernes `_meta`): `initialize` (antwortet mit angefragter Version, falls unterstützt, sonst
  `2025-11-25`; `capabilities: {tools: {}}`, `serverInfo`), `ping`, `tools/list`, `tools/call`. Alle JSON-RPC-Fehler
  **nach** der Ära-Erkennung mit HTTP `200` (SDK 1.30.0 deutet `404` als „Session terminated“ und hängt bei anderen
  4xx). Ausgenommen sind Fehler, die vor der Ära-Erkennung entstehen: `403`, `415`, Body-Größe, Parse-Fehler
  (`-32700`), ungültige Anfrage (`-32600`, auch ungültige `id`: nur String/Ganzzahl). Keine Sitzungen.
- Robustheit: Jede Anfrage bekommt eine Antwort (auch `_meta` kein Objekt, tief verschachteltes JSON). Vom Client
  gesendete JSON-RPC-*Responses* → `400`/`-32600` (kommt nicht vor: der Server stellt nie Anfragen an Clients).
- Abgelehnte `Origin`-Header werden geloggt (Diagnose, falls ein Connector doch `Origin` sendet – in D7 prüfen).

Werkzeug (einziges): `sonos-announce`
- `inputSchema`: `text` (string, 1–300 Zeichen, Pflicht), `rooms` (array, `items.enum` = `alle` + konfigurierte
  Raumnamen, `minItems: 1`, Pflicht). Beschreibung nennt Zweck und dass laufende Musik weiterläuft.
- Läuft durch **denselben Code** wie `/announce` (Validierung, Synthese-Lock, Abspielen, Abruf-Prüfung).
- Ergebnis: `content` = eine Textzeile pro Raum (`Kind2: ok`), `isError: true` wenn nicht alle `ok`.
  Ungültiger Text/Raum, „beschäftigt“, Piper-Fehler → ebenfalls Tool-Ergebnis mit `isError: true` (nicht als
  Protokollfehler, damit das Modell korrigieren kann). Unbekanntes Werkzeug → Protokollfehler `-32602`.
- Bekannte Vereinfachung: `Mcp-Name` im Base64-Sentinel-Format wird nicht dekodiert (Werkzeugname ist ASCII,
  Clients kodieren ihn daher nicht).

### CSRF-/DNS-Rebinding-Schutz (auch `/announce`)
`POST /announce` lehnt einen `Origin`-Header ab (`403`; nach DNS-Rebinding wäre die Angreiferseite „same origin“ und
bräuchte keinen Preflight – Annahme: der iPhone-Kurzbefehl sendet kein `Origin`, Prüfung in D7) und verlangt
`Content-Type: application/json` → sonst `415`. Grund: Browser dürfen `text/plain`-POSTs
ohne Preflight an beliebige Adressen schicken; jede Webseite, die im Heimnetz geöffnet wird, könnte sonst eine
Durchsage auslösen. `application/json` erzwingt einen Preflight, den der Dienst nicht beantwortet.

## 5. Konfiguration (Umgebungsvariablen, via `.env` neben `compose.yaml`)

| Variable | Pflicht | Format |
|---|---|---|
| `BASE_URL` | ja | `http://<NAS-IP>:<Port>`, nur `http://`, abschließender `/` wird entfernt |
| `ROOMS` | ja | `Name=IP:Lautstärke:PlayerID`, durch `,` getrennt, Leerzeichen um Trenner erlaubt; Name ohne `=`/`,`; IP gültige IPv4; Lautstärke 1–100; Player-ID `RINCON_…`; Name `alle` und doppelte Namen verboten |

Beispiel:
`ROOMS=Kind1=192.168.1.101:40:RINCON_000000000001, Kind2=192.168.1.100:40:RINCON_000000000002, Schlafzimmer=192.168.1.106:25:RINCON_000000000003, Küche=192.168.1.102:40:RINCON_000000000004`

Ungültige Konfiguration → Dienst startet nicht, Fehlermeldung nennt die Variable. `.env` wird nie eingecheckt.

## 6. Technik

- Python 3.13, Standardbibliothek (`http.server.ThreadingHTTPServer`, `asyncio`, `wave`, `io`, `secrets`,
  `unicodedata`) + `piper-tts==1.9.1` + `sonos-websocket==0.2.0` + `av==19.1.0` (PyAV, Umwandlung von Aufnahmen).
- Audioformat: **WAV** (Spike D0), kein ffmpeg im Image.
- Stimme `de_DE-thorsten-medium` (`.onnx` + `.onnx.json`) beim Image-Build von Hugging Face, fester Commit, sha256 geprüft.
- `PiperVoice` einmal beim Start geladen; Synthese hinter globalem `threading.Lock` (Thread-Sicherheit + CPU-Deckel).
- Überlappende Durchsagen in denselben Raum: Verhalten überlässt der Dienst Sonos (Priority LOW).
- Docker: `python:3.13-slim`, Non-Root, Port 8080, `restart: unless-stopped`, Bridge-Netz.
- Auslieferung: **GitHub Actions** (öffentliches Repo `franzmathauser/sonos-announcer`): bei Push auf `main`
  `docker build` → Unit- + Piper-Tests **im Image** → `docker push` genau dieses Images nach
  `ghcr.io/franzmathauser/sonos-announcer` (Tags `latest`, `sha-…`). Nur `actions/checkout` (SHA-gepinnt),
  `concurrency`-Gruppe gegen Rückwärtssprünge von `latest`. Container stoppt sauber (`STOPSIGNAL SIGINT`).
  Paket öffentlich → NAS zieht ohne Login. Auf dem NAS: Ordner mit `compose.yaml` (`image: ghcr.io/…`) + `.env`,
  **Container Manager → Projekt → Erstellen**. Keine eigene Registry, kein Build auf dem NAS.

## 7. iPhone-Kurzbefehl „Durchsage“

„Text diktieren“ → „Aus Liste auswählen“ (Liste: alle, Kind1, Kind2, Schlafzimmer, Küche; Mehrfachauswahl) →
„Inhalte von URL abrufen“: POST `BASE_URL/announce`, JSON-Body `text`, `rooms`
→ „Ergebnis anzeigen“. Genaue Schritte nach dem NAS-Test im README; Liste kommt als Array oder Zeilen-String an (beides erlaubt).

## 8. Nicht im Umfang

Auth im Dienst (liegt bei Cloudflare), SSE-Antworten, MCP-Resources/Prompts, Alexa, Gong, Musik zusätzlich absenken, Web-UI, Raumliste per API, HTTPS, Auto-Discovery, mehrere Stimmen,
Ausgabe-Rate-Limit über den Synthese-Lock hinaus. **Für später vorgemerkt:** Audio direkt am iPhone erzeugen/aufnehmen
(echte Elternstimme) statt Piper – ungeprüft.

## 9. Bedrohungsmodell und Risiken

Die Boxen selbst nehmen Befehle von jedem im LAN an (öffentlicher API-Key, Sonos-App). Ein Token würde nur
diesen Dienst schützen; **auf Wunsch keine Authentifizierung**. Restrisiko akzeptiert: jedes Gerät im Heimnetz
(Gäste, Smart-TV, IoT) kann Durchsagen auslösen. Nachrüsten = Bearer-Token-Prüfung vor Schritt 1.

| Risiko | Gegenmaßnahme |
|---|---|
| Falsche `BASE_URL`/Firewall → stille Fehlfunktion | Abruf-Prüfung → `"nicht abgeholt"`; Log; README-Troubleshooting |
| Box hängt → lange Wartezeit / doppelte Ansage durch Lib-Retry | Player-ID in Config, Timeout 8 s je Raum; Lib-Timeout 10 s > 8 s → bei Timeout kein erneutes Senden (getestet). **Restrisiko:** schließt eine Box den Socket nach Annahme, sendet die Lib erneut → selten doppelte Ansage |
| Jedes LAN-Gerät kann Durchsagen auslösen | akzeptiert; Gäste ins Gäste-WLAN; Token nachrüstbar |
| `/mcp` aus dem Internet offen, falls Cloudflare Access fehlkonfiguriert | akzeptiert (Entscheidung); Tunnel nur `/mcp`; JWT-Prüfung (Cf-Access-Jwt-Assertion) nachrüstbar |
| Durchsage-Flut / CPU-Last | Synthese-Lock serialisiert; Textlimit 300 Zeichen |
| IP-Wechsel | feste IPs (Voraussetzung) |
| Laute Ansage nachts | Lautstärke pro Raum; `rooms` Pflicht, kein Default „alle“ |

## 10. Phasen und prüfbare Lieferergebnisse

- [x] **D0 Spike:** Piper-WAV auf Kind2 (Play:1) und Küche (Play:3) abspielen → Format entschieden, in §6 eingetragen
- [x] **D1 Code:** `app.py`, `Dockerfile`, `compose.yaml`, `requirements.txt`, `.env.example`, `.gitignore`, `.github/workflows/build.yml`, `README.md` (NAS-Setup, Kurzbefehl, Troubleshooting)
- [x] **D2 Unit-Tests** (`unittest`, ohne Netz/Boxen, `play_clip`-Aufruf als austauschbare Funktion) grün:
      Config gültig/ungültig; 400 (Content-Length fehlt/−1/zu groß, kein JSON,
      Text leer/301 Zeichen, `rooms` fehlt/leer/unbekannt); `rooms` als Array, Zeilen-String, `alle`, „küche“;
      Clip 200 (GET/HEAD, Header) / 404 / abgelaufen / Store-Limit; 200 alle ok; 502 Teilausfall;
      hängender Raum → andere ok, Antwort ≤ ~9 s; „nicht abgeholt“
- [x] **D3** Piper erzeugt im Container aus deutschem Text gültiges Audio (> 0,5 s)
- [x] **D4** Image baut (lokal arm64; `linux/amd64` in CI, Run 48962557595), Container startet; ohne `ROOMS`/`BASE_URL` Start verweigert
- [x] **D5** Live-Test aus dem Container auf dem Mac: Kind2 mit laufender Musik (Status vorher/nachher), zwei Durchsagen direkt hintereinander, eine bewusst falsche `BASE_URL` → `"nicht abgeholt"`
- [x] **D6** Code-Review (Reviewer + Adversarial + Arbitrator) gegen diese Spec, Findings behoben
- [x] **D8 MCP:** Unit-Tests (beide Ären, Header-Prüfung, Origin, 405, Notifications, Tool-Fehler) grün; Konformität
      mit offiziellem MCP-Python-SDK **2.3.0** (modern, 2026-07-28) **und 1.30.0** (legacy, `initialize`):
      Werkzeugliste + `tools/call` funktionieren (auch in CI vor dem Push); `/announce` ohne JSON-Content-Type → `415`,
      mit `Origin` → `403`; Spec-Review + Code-Review
- [x] **D6b** Veröffentlichung: grep auf private Daten leer; Repo `franzmathauser/sonos-announcer` angelegt; Workflow grün
      (erster Push: Manifest `denied` bei Paketanlage, Rerun grün); Image `linux/amd64` anonym pullbar
- [ ] **D9 Audio-Aufnahme:** Unit-Tests (403/415/400/Räume/Länge/Decode-Fehler/200/502) grün; Decode-Test im Container
      (AAC-M4A → WAV mono 16 bit, > 60 s abgelehnt, Müll abgelehnt); Live: M4A vom Mac über den Dienst auf Kind2 **hörbar** ✓
      (von dir bestätigt); Kurzbefehl-Anleitung im README; Review
- [ ] **D7** NAS-Abnahme (mit dir): Container-Manager-Projekt läuft; vom iPhone Kurzbefehl auf Play:1 + Play:3 (bestätigt: kein `Origin` → kein `403`); eine Box vom Strom → `502`, andere spielen; Cloudflare-Hostname + Access (MCP-OAuth) → Connector in claude.ai ruft `sonos-announce` auf
