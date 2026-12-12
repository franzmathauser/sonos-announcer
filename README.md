# sonos-announcer

Einseitige Sprechanlage für Sonos: Text per HTTP schicken → [Piper](https://github.com/OHF-Voice/piper1-gpl)
spricht ihn (Stimme *thorsten*, offline) → die gewählten Sonos-Boxen spielen ihn als native Ansage.
Laufende Musik läuft danach weiter, pausierte Boxen bleiben pausiert.

Gedacht für: „Hey Siri, Durchsage“ → „Essen ist fertig!“ → Kinderzimmer.

Voraussetzung: Sonos-Boxen mit S2-Firmware, die `AUDIO_CLIP` unterstützen (getestet: Play:1, Play:3).

## Einrichtung auf dem NAS (Synology Container Manager)

1. **Feste IPs** im Router für das NAS und jede Ziel-Box vergeben.
2. **Player-IDs** der Boxen ermitteln (von einem Rechner im Heimnetz):
   ```sh
   curl -sk https://<Box-IP>:1443/api/v1/players/local/info \
     -H "X-Sonos-Api-Key: 123e4567-e89b-12d3-a456-426655440000" | grep -o '"id":"RINCON_[^"]*"' | head -1
   ```
   Prüfen, dass `capabilities` `AUDIO_CLIP` enthält.
3. Ordner anlegen, z. B. `/volume1/docker/sonos-announcer`, dort hinein:
   - [`compose.yaml`](compose.yaml)
   - `.env` nach Vorlage [`.env.example`](.env.example) mit `BASE_URL` (NAS-IP + Port) und `ROOMS`
4. **Container Manager → Projekt → Erstellen**, Pfad = dieser Ordner, vorhandene `compose.yaml` verwenden.
5. DSM-Firewall (falls aktiv): Port 8080 aus dem Heimnetz erlauben. **Keine** Portfreigabe ins Internet.
6. Test von einem Rechner im Heimnetz:
   ```sh
   curl -X POST http://<NAS-IP>:8080/announce -H 'Content-Type: application/json' \
     -d '{"text": "Test", "rooms": ["Küche"]}'
   ```

Bei einem Konfigurationsfehler beendet sich der Container mit Meldung und wird wegen `restart: unless-stopped`
immer wieder gestartet – Log lesen, `.env` korrigieren, Projekt neu starten.

**Update** auf eine neue Version: per SSH im Ordner `sudo docker compose pull && sudo docker compose up -d`,
oder in Container Manager das Projekt stoppen, das Image aktualisieren und das Projekt neu erstellen
(Bezeichnungen je nach DSM-Version).

## iPhone-Kurzbefehl „Durchsage“

1. Kurzbefehle → neuer Kurzbefehl, Name **Durchsage** (das ist auch der Siri-Satz).
2. **Text diktieren** (Sprache: Deutsch).
3. **Liste** mit den Einträgen `alle` und euren Raumnamen aus `ROOMS`.
4. **Aus Liste auswählen**, „Mehrere auswählen“ an.
5. **Inhalte von URL abrufen**: URL `http://<NAS-IP>:8080/announce`, Methode **POST**, Anfragetext **JSON**:
   - `text` (Text) = *Diktierter Text*
   - `rooms` (Text) = *Ausgewähltes Objekt*
6. **Ergebnis anzeigen** (zeigt pro Raum `ok` oder den Fehler).

Mehrere ausgewählte Räume kommen als Text mit Zeilenumbrüchen an – das ist so vorgesehen.
Funktioniert nur im Heimnetz bzw. über VPN.

## iPhone-Kurzbefehl „Aufnahme“ (eigene Stimme)

Statt Text die eigene Stimme: Aufnahme am iPhone, der Dienst wandelt sie in WAV um (Sonos spielt M4A-Clips nicht ab)
und spielt sie auf den gewählten Boxen. Nur im Heimnetz. Höchstens 60 Sekunden.

1. Neuer Kurzbefehl, Name z. B. **Aufnahme an Kinder** (Siri-Satz).
2. **Audio aufnehmen** (Aufnahme starten: sofort, beenden: bei Tippen).
3. **Liste** mit `alle` und euren Raumnamen → **Aus Liste auswählen**, „Mehrere auswählen“ an.
4. **Text kombinieren** (Ausgewähltes Objekt, Trennzeichen: eigenes `,`) → **URL kodieren**.
5. **Inhalte von URL abrufen**: URL `http://<NAS-IP>:8080/announce/audio?rooms=` + *URL-kodierter Text*,
   Methode **POST**, Header `Content-Type: audio/mp4`, Anfragetext **Datei** = *Aufgenommenes Audio*.
6. **Ergebnis anzeigen**.

Aktionsnamen können je nach iOS-Version leicht abweichen.

## MCP (Claude)

Endpunkt `POST /mcp` mit einem Werkzeug `sonos-announce(text, rooms)` – Claude kann damit Durchsagen machen
(„Sag den Kindern, dass das Essen fertig ist“). Spricht MCP **2026-07-28** (zustandslos) und ältere Versionen
mit `initialize` (2025-03-26 … 2025-11-25); geprüft mit dem offiziellen Python-SDK 2.3.0 und 1.30.0.

- **Claude Code im Heimnetz:** `claude mcp add --transport http sonos-announcer http://<NAS-IP>:8080/mcp`
- **claude.ai, Claude-App, Claude Desktop (Connector):** diese rufen über Anthropics Server auf → Dienst per
  **Cloudflare Tunnel** veröffentlichen, **nur den Pfad `/mcp`**, und mit **Cloudflare Access** („Managed OAuth“,
  Google-Login) schützen. Connector-URL: `https://<host>/mcp`. Tunnel-Ingress (cloudflared), Beispiel:
  ```yaml
  ingress:
    - hostname: durchsage.example.org
      path: ^/mcp$
      service: http://<NAS-IP>:8080
    - service: http_status:404
  ```
- **Der Dienst selbst prüft keine Anmeldung** – auch kein Cloudflare-Access-Token. Fehlt die Access-Anwendung vor dem
  Hostnamen, ist `/mcp` offen im Internet. Nach dem Einrichten einmal ohne Login testen: `curl -i https://<host>/mcp`
  muss von Cloudflare abgewiesen werden (Login/401/403), nicht vom Dienst beantwortet.
- Requests mit `Origin`-Header (Browser) werden abgelehnt und geloggt („Origin abgelehnt …“).

## API

`POST /announce` – Body `{"text": "...", "rooms": [...]}`
- `text`: 1–300 Zeichen
- `rooms` (Pflicht): Liste oder Text (Zeilenumbruch/Komma getrennt), Groß-/Kleinschreibung egal; `alle` = alle Räume
- Antwort `{"results": {"Raum": "ok" | "timeout" | "nicht erreichbar" | "abgelehnt: …" | "nicht abgeholt"}}`,
  Status `200` wenn alle `ok`, sonst `502`; `400` bei ungültiger Anfrage (mit Fehlermeldung);
  `503`, wenn gerade zu viele Durchsagen gleichzeitig kommen; `500`, wenn die Sprachausgabe scheitert

`POST /announce/audio?rooms=Raum1,Raum2` – Body: Audiodatei (M4A, CAF, WAV, MP3 …), `Content-Type: audio/*` oder
`application/octet-stream`, max. 10 MiB und 60 s. Gleiche Antwort wie `/announce`; `400` bei unlesbarer/zu langer Aufnahme.

`GET /clips/<id>.wav` – wird von den Boxen abgerufen (5 min gültig).

Beide POST-Endpunkte verlangen `Content-Type: application/json` und lehnen einen `Origin`-Header ab (`415`/`403`) –
Schutz davor, dass eine Webseite im Heimnetz heimlich Durchsagen auslöst.

## Fehlersuche

| Symptom | Ursache / Lösung |
|---|---|
| `nicht abgeholt` | Box erreicht `BASE_URL` nicht: falsche NAS-IP/Port in `.env`, DSM-Firewall, Client-Isolation im WLAN |
| `nicht erreichbar` / `timeout` | Box aus, IP geändert (feste IP vergeben), falsche IP in `ROOMS` |
| `abgelehnt: …` | Box lehnt Clip ab (z. B. kein `AUDIO_CLIP`, falsche Player-ID) |
| `415` beim Aufnahme-Kurzbefehl | Header `Content-Type: audio/mp4` in „Inhalte von URL abrufen“ setzen |
| Container startet nicht | Log zeigt `Konfigurationsfehler: …` mit der betroffenen Variable |

Log: Container Manager → Container → Protokoll. Durchsage-Texte werden nicht geloggt.

## Sicherheit

Keine Authentifizierung – bewusst, für das Heimnetz: jedes Gerät im LAN kann Durchsagen auslösen
(die Sonos-Boxen selbst nimmt ohnehin jeder im WLAN an). Gäste ins Gäste-WLAN. Ins Internet nur `/mcp`, und nur
über Cloudflare Tunnel + Access (siehe [MCP](#mcp-claude)) – keine Portfreigabe im Router.

## Entwicklung

```sh
python3 -m unittest test_app test_mcp test_audio   # Unit-Tests, nur Standardbibliothek
uv run --no-project --with mcp==2.3.0 python check_mcp_sdk.py   # MCP-Konformität (auch 1.30.0)
docker build -t durchsage .
docker run --rm durchsage python -m unittest test_app test_mcp test_audio test_tts   # inkl. Piper + PyAV
```

Push auf `main` → GitHub Actions testet im Image und veröffentlicht `ghcr.io/franzmathauser/sonos-announcer:latest`.
Das Paket ist öffentlich (erbt die Sichtbarkeit des Repos), das NAS zieht ohne Login. Schlägt beim allerersten
Push eines neuen Pakets das Manifest mit `denied` fehl, den Lauf einfach erneut starten (`gh run rerun <id>`).
Details und Entscheidungen: [SPEC.md](SPEC.md).
