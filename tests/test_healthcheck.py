import json
import unittest

import httpx

from flexgate.config import ApiKey, ProviderConfig
from flexgate.healthcheck import check_client_styles_async


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class ClientStylesTests(unittest.IsolatedAsyncioTestCase):
    async def test_responses_wire_rejects_cc_style_but_serves_codex(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen.append((request.url.path, body))
            if "input" not in body:
                return httpx.Response(400, json={
                    "error": {"code": "MissingParameter", "message": "missing `input` parameter"},
                })
            return httpx.Response(200, json={"id": "r1", "output": []})

        provider = ProviderConfig(
            name="p", base_url="https://ark.example/api/v3",
            api_keys=[ApiKey("k")], wire="responses",
        )
        async with _client(handler) as client:
            styles = await check_client_styles_async(client, provider, "doubao-lite")
        self.assertFalse(styles["messages"].ok)
        self.assertEqual(styles["messages"].status, 400)
        self.assertTrue(styles["responses"].ok)
        self.assertEqual({p for p, _ in seen}, {"/api/v3/responses"})
        # CC style body (messages) is forwarded untranslated to a responses-wire upstream.
        cc_bodies = [b for _, b in seen if "messages" in b]
        codex_bodies = [b for _, b in seen if "input" in b]
        self.assertEqual(len(cc_bodies), 1)
        self.assertNotIn("input", cc_bodies[0])
        self.assertEqual(len(codex_bodies), 1)
        self.assertEqual(codex_bodies[0]["input"], "ping")

    async def test_anthropic_wire_passes_both_client_styles_through_messages(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen.append((request.url.path, body))
            return httpx.Response(200, json={"id": "m1", "content": []})

        provider = ProviderConfig(
            name="p", base_url="https://anth.example",
            api_keys=[ApiKey("k")], wire="anthropic",
        )
        async with _client(handler) as client:
            styles = await check_client_styles_async(client, provider, "agnes-flash")
        self.assertTrue(styles["messages"].ok)
        self.assertTrue(styles["responses"].ok)
        self.assertEqual([p for p, _ in seen], ["/v1/messages", "/v1/messages"])
        # Codex style was translated: messages-shaped body, no raw "input" field.
        self.assertIn("messages", seen[1][1])
        self.assertNotIn("input", seen[1][1])
        self.assertNotIn("max_output_tokens", seen[1][1])


if __name__ == "__main__":
    unittest.main()
