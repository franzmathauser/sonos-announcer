"""MCP-Konformität gegen den offiziellen Python-Client (nur Entwicklung, nicht im Image).

    uv run --with mcp==2.3.0 python check_mcp_sdk.py    # modern (2026-07-28)
    uv run --with mcp==1.30.0 python check_mcp_sdk.py   # legacy (initialize)
"""
import asyncio, importlib.metadata, json, threading

import app
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

def field(obj, snake, camel):  # SDK 2.x: snake_case, 1.x: camelCase
    return getattr(obj, snake) if hasattr(obj, snake) else getattr(obj, camel)


seen = []  # (Methode, MCP-Protocol-Version-Header, Ära) wie vom Server empfangen
_orig = app.mcp_handle


def spy(srv, raw, headers):
    msg = json.loads(raw)
    meta = (msg.get("params") or {}).get("_meta") or {}
    seen.append((msg.get("method"), headers.get("MCP-Protocol-Version"), "modern" if app.META + "protocolVersion" in meta else "legacy"))
    return _orig(srv, raw, headers)


async def main():
    app.mcp_handle = spy
    played = []

    async def play(room, url):
        played.append(room.name)
        await asyncio.to_thread(lambda: __import__("urllib.request").request.urlopen(url, timeout=2).read())
        return "ok"

    cfg = app.load_config({"ROOMS": "Kind1=192.168.1.101:40:RINCON_1, Kind2=192.168.1.100:40:RINCON_2", "BASE_URL": "http://x"})
    srv = app.make_server(cfg, lambda text: b"RIFF-fake", play, host="127.0.0.1", port=0)
    cfg.base_url = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    async with streamable_http_client(f"{cfg.base_url}/mcp") as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            if hasattr(session, "discover"):  # SDK 2.x: modern zuerst, wie ein Dual-Era-Client
                await session.discover()
            else:
                await session.initialize()
            tools = (await session.list_tools()).tools
            assert [t.name for t in tools] == ["sonos-announce"], tools
            ok = await session.call_tool("sonos-announce", {"text": "Essen ist fertig", "rooms": ["Kind2"]})
            bad = await session.call_tool("sonos-announce", {"text": "Hallo", "rooms": ["Wohnzimmer"]})
    srv.shutdown()

    print(f"mcp {importlib.metadata.version('mcp')}")
    for s in seen:
        print("  Server empfing:", s)
    print("  tools/list   :", [t.name for t in tools], "rooms-enum:", field(tools[0], "input_schema", "inputSchema")["properties"]["rooms"]["items"]["enum"])
    print("  call ok      :", field(ok, "is_error", "isError"), ok.content[0].text)
    print("  call ungültig:", field(bad, "is_error", "isError"), bad.content[0].text)
    assert not field(ok, "is_error", "isError") and played == ["Kind2"], (ok, played)
    assert field(bad, "is_error", "isError")
    print("KONFORM")


asyncio.run(main())
