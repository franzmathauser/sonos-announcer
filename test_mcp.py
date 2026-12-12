"""D8: MCP-Endpunkt – moderne Ära (2026-07-28, zustandslos) und Legacy (initialize). Nur Standardbibliothek."""
import http.client, json, unittest

from test_app import ServerBase

MODERN = "2026-07-28"


class McpBase(ServerBase):
    def call(self, method, params=None, *, id=1, headers=None, modern=True, raw=None, http_method="POST"):
        params = dict(params or {}) if not isinstance(params, str) else params
        if modern and isinstance(params, dict):
            params.setdefault("_meta", {"io.modelcontextprotocol/protocolVersion": MODERN,
                                        "io.modelcontextprotocol/clientCapabilities": {}})
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if id is not None:
            msg["id"] = id
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if modern:
            h |= {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
            if method == "tools/call":
                h["Mcp-Name"] = params.get("name", "")
        h |= headers or {}
        h = {k: v for k, v in h.items() if v is not None}  # None = Header weglassen
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(http_method, "/mcp", raw if raw is not None else json.dumps(msg), h)
        r = c.getresponse()
        body = r.read()
        return r.status, (json.loads(body) if body else None), r.getheader("Content-Type")

    def tool(self, arguments, modern=True):
        return self.call("tools/call", {"name": "sonos-announce", "arguments": arguments}, modern=modern)


class ModernTest(McpBase):
    def test_discover(self):
        status, body, ctype = self.call("server/discover")
        self.assertEqual((status, ctype), (200, "application/json"))
        r = body["result"]
        self.assertEqual(r["resultType"], "complete")
        self.assertIn(MODERN, r["supportedVersions"])
        self.assertIn("tools", r["capabilities"])
        self.assertIn("io.modelcontextprotocol/serverInfo", r["_meta"])
        self.assertEqual(r["supportedVersions"], [MODERN])
        self.assertIsInstance(r["ttlMs"], int)
        self.assertIn(r["cacheScope"], ("public", "private"))

    def test_tools_list(self):
        status, body, _ = self.call("tools/list")
        self.assertEqual(status, 200)
        (tool,) = body["result"]["tools"]
        self.assertEqual(tool["name"], "sonos-announce")
        props = tool["inputSchema"]["properties"]
        self.assertEqual(props["rooms"]["items"]["enum"], ["alle", "Kind1", "Kind2", "Schlafzimmer", "Küche"])
        self.assertEqual(sorted(tool["inputSchema"]["required"]), ["rooms", "text"])
        self.assertEqual(body["result"]["resultType"], "complete")
        self.assertIsInstance(body["result"]["ttlMs"], int)
        self.assertIn(body["result"]["cacheScope"], ("public", "private"))

    def test_tool_call_ok(self):
        status, body, _ = self.tool({"text": "Essen ist fertig", "rooms": ["Kind2", "Küche"]})
        self.assertEqual(status, 200)
        r = body["result"]
        self.assertFalse(r["isError"])
        self.assertIn("Kind2: ok", r["content"][0]["text"])
        self.assertEqual({p[0] for p in self.played}, {"Kind2", "Küche"})
        self.assertEqual(self.synth_texts, ["Essen ist fertig"])

    def test_tool_call_partial_failure_is_tool_error(self):
        self.behaviour["Kind1"] = "nicht erreichbar"
        status, body, _ = self.tool({"text": "Hallo", "rooms": ["Kind1", "Kind2"]})
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertIn("Kind1: nicht erreichbar", body["result"]["content"][0]["text"])

    def test_tool_call_invalid_input_is_tool_error(self):
        for args in ({"text": "", "rooms": ["Kind2"]}, {"text": "Hallo", "rooms": ["Wohnzimmer"]}, {"text": "Hallo"}, {}):
            with self.subTest(args):
                status, body, _ = self.tool(args)
                self.assertEqual(status, 200)
                self.assertTrue(body["result"]["isError"])
        self.assertEqual(self.played, [])

    def test_tool_call_busy_is_tool_error(self):
        self.srv.synth_lock.acquire()
        try:
            status, body, _ = self.tool({"text": "Hallo", "rooms": ["Kind2"]})
        finally:
            self.srv.synth_lock.release()
        self.assertTrue(body["result"]["isError"])

    def test_unknown_tool_is_protocol_error(self):
        status, body, _ = self.call("tools/call", {"name": "gibtsnicht", "arguments": {}})
        self.assertEqual(body["error"]["code"], -32602)

    def test_unknown_method_404(self):
        status, body, _ = self.call("resources/list")
        self.assertEqual((status, body["error"]["code"]), (404, -32601))

    def test_unsupported_version(self):
        meta = {"io.modelcontextprotocol/protocolVersion": "1900-01-01", "io.modelcontextprotocol/clientCapabilities": {}}
        status, body, _ = self.call("tools/list", {"_meta": meta}, headers={"MCP-Protocol-Version": "1900-01-01"})
        self.assertEqual((status, body["error"]["code"]), (400, -32022))
        self.assertEqual(body["error"]["data"]["requested"], "1900-01-01")
        self.assertIn(MODERN, body["error"]["data"]["supported"])

    def test_header_mismatch(self):
        cases = {
            "Version fehlt": ("tools/list", {"MCP-Protocol-Version": None}),
            "Version anders": ("tools/list", {"MCP-Protocol-Version": "2025-11-25"}),
            "Methode fehlt": ("tools/list", {"Mcp-Method": None}),
            "Methode anders": ("tools/list", {"Mcp-Method": "tools/call"}),
            "Name fehlt": ("tools/call", {"Mcp-Name": None}),
            "Name anders": ("tools/call", {"Mcp-Name": "anderes"}),
        }
        for name, (method, headers) in cases.items():
            with self.subTest(name):
                params = {"name": "sonos-announce", "arguments": {"text": "x", "rooms": ["Kind2"]}} if method == "tools/call" else None
                status, body, _ = self.call(method, params, headers=headers)
                self.assertEqual((status, body["error"]["code"]), (400, -32020))
        self.assertEqual(self.played, [])

    def test_missing_client_capabilities(self):
        meta = {"io.modelcontextprotocol/protocolVersion": MODERN}
        status, body, _ = self.call("tools/list", {"_meta": meta})
        self.assertEqual((status, body["error"]["code"]), (400, -32602))

    def test_modern_header_without_meta(self):
        status, body, _ = self.call("tools/list", {"_meta": {}}, headers={"MCP-Protocol-Version": MODERN})
        self.assertEqual((status, body["error"]["code"]), (400, -32602))

    def test_unsupported_version_lists_all(self):
        meta = {"io.modelcontextprotocol/protocolVersion": "2099-01-01", "io.modelcontextprotocol/clientCapabilities": {}}
        _, body, _ = self.call("tools/list", {"_meta": meta}, headers={"MCP-Protocol-Version": "2099-01-01"})
        self.assertEqual(body["error"]["data"]["supported"], [MODERN, "2025-11-25", "2025-06-18", "2025-03-26"])

    def test_notification_202(self):
        status, body, _ = self.call("notifications/cancelled", {"requestId": 1}, id=None)
        self.assertEqual((status, body), (202, None))


class LegacyTest(McpBase):
    def test_initialize_negotiates_version(self):
        for requested, expected in (("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"), ("1999-01-01", "2025-11-25")):
            with self.subTest(requested):
                status, body, _ = self.call("initialize", {"protocolVersion": requested, "capabilities": {},
                                                           "clientInfo": {"name": "t", "version": "1"}}, modern=False)
                self.assertEqual(status, 200)
                r = body["result"]
                self.assertEqual(r["protocolVersion"], expected)
                self.assertIn("tools", r["capabilities"])
                self.assertEqual(r["serverInfo"]["name"], "sonos-announcer")

    def test_initialized_notification_202(self):
        status, body, _ = self.call("notifications/initialized", id=None, modern=False)
        self.assertEqual((status, body), (202, None))

    def test_ping_list_call(self):
        self.assertEqual(self.call("ping", modern=False)[1]["result"], {})
        tools = self.call("tools/list", modern=False)[1]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["sonos-announce"])
        status, body, _ = self.tool({"text": "Hallo", "rooms": ["Kind2"]}, modern=False)
        self.assertFalse(body["result"]["isError"])
        self.assertNotIn("resultType", body["result"])

    def test_all_errors_http_200(self):  # 1.30.0 hängt bei 4xx bzw. meldet bei 404 „Session terminated“
        status, body, _ = self.call("tools/call", {"name": "gibtsnicht", "arguments": {}}, modern=False)
        self.assertEqual((status, body["error"]["code"]), (200, -32602))
        status, body, _ = self.call("tools/list", "kein Objekt", modern=False)
        self.assertEqual((status, body["error"]["code"]), (200, -32602))

    def test_unknown_method_200_with_error(self):  # 404 hieße für Legacy-Clients „Sitzung abgelaufen“
        status, body, _ = self.call("resources/list", modern=False)
        self.assertEqual((status, body["error"]["code"]), (200, -32601))


class TransportTest(McpBase):
    def test_get_and_delete_405(self):
        for m, path in (("GET", "/mcp"), ("DELETE", "/mcp"), ("GET", "/mcp?x=1")):
            with self.subTest(m + " " + path):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                c.request(m, path)
                r = c.getresponse()
                self.assertEqual((r.status, r.getheader("Allow")), (405, "POST"))

    def test_origin_rejected(self):  # DNS-Rebinding-Schutz
        status, _, _ = self.call("tools/list", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_content_type_required(self):
        status, _, _ = self.call("tools/list", headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_bad_json_and_batch(self):
        status, body, _ = self.call("x", raw="{kein json")
        self.assertEqual((status, body["error"]["code"]), (400, -32700))
        status, body, _ = self.call("x", raw="[]")
        self.assertEqual((status, body["error"]["code"]), (400, -32600))
        status, body, _ = self.call("x", raw='{"jsonrpc": "2.0", "id": 1}')  # method fehlt
        self.assertEqual((status, body["error"]["code"]), (400, -32600))

    def test_body_limit_64k(self):
        big_meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {},
                    "io.modelcontextprotocol/clientInfo": {"name": "x" * 8000, "version": "1"}}
        status, _, _ = self.call("tools/list", {"_meta": big_meta})
        self.assertEqual(status, 200)
        status, body, _ = self.call("x", raw="{" + " " * 70000 + "}")
        self.assertEqual((status, body["error"]["code"]), (400, -32600))

    def test_malformed_never_drops_connection(self):  # jede Anfrage bekommt eine JSON-RPC-Antwort
        cases = {
            "_meta String": ('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":"x"}}', 400, -32602),
            "_meta Liste": ('{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":[1]}}', 400, -32602),
            "tief verschachtelt": ("[" * 30000 + "]" * 30000, 400, (-32700, -32600)),  # 3.13: Recursion, 3.15: Liste
            "id null": ('{"jsonrpc":"2.0","id":null,"method":"tools/list"}', 400, -32600),
            "id Objekt": ('{"jsonrpc":"2.0","id":{"a":1},"method":"tools/list"}', 400, -32600),
            "id bool": ('{"jsonrpc":"2.0","id":true,"method":"tools/list"}', 400, -32600),
            "id NaN": ('{"jsonrpc":"2.0","id":NaN,"method":"tools/list"}', 400, -32600),
        }
        for name, (raw, status, code) in cases.items():
            with self.subTest(name):
                st, body, _ = self.call("tools/list", raw=raw)
                self.assertEqual(st, status)
                self.assertIn(body["error"]["code"], code if isinstance(code, tuple) else (code,))
        self.assertEqual(self.played, [])

    def test_origin_rejection_is_logged(self):  # Diagnose, falls ein echter Client doch Origin sendet
        with self.assertLogs("sonos-announcer", "WARNING") as logs:
            self.call("tools/list", headers={"Origin": "https://claude.ai"})
        self.assertIn("https://claude.ai", "\n".join(logs.output))

    def test_session_id_ignored(self):
        status, _, _ = self.call("tools/list", headers={"Mcp-Session-Id": "abc"})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
