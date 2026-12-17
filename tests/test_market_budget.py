"""Provider-side limits apply to the marketplace, not ordinary chat."""
import json
import unittest
from unittest.mock import AsyncMock, Mock

from fat_fish.external_platform.dsh_model_broker import MarketLimit, MarketTurn, ModelBroker, market_turn


def request(i=1, text="hello"):
    body = {"stream": True, "model": "deepseek-flash", "messages": [{"role": "user", "content": text}],
            "max_tokens": 900000}
    return {"method": "ffa/model", "id": f"ffa-model:{i}", "params": {"body": json.dumps(body)}}


class MarketBudget(unittest.IsolatedAsyncioTestCase):
    async def test_one_model_call_per_stage(self):
        for stage, cap in [("review", 768), ("source-feedback", 4096), ("feedback", 768)]:
            send = Mock(return_value=(200, b"data: [DONE]"))
            token = market_turn.set(MarketTurn(stage))
            try:
                broker = ModelBroker("stub", AsyncMock(return_value=True), send=send)
            finally:
                market_turn.reset(token)
            await broker(request())
            self.assertEqual(json.loads(send.call_args.args[0])["max_tokens"], cap)
            with self.assertRaises(MarketLimit):
                await broker(request(2))
            send.assert_called_once()

    async def test_source_has_more_room_and_no_policy_override(self):
        body = b'{"max_tokens":999999,"text":"' + b"x"*32000 + b'"}'
        with self.assertRaises(MarketLimit):
            MarketTurn("review").prepare(body)
        self.assertEqual(json.loads(MarketTurn("source-feedback").prepare(body))["max_tokens"], 4096)
        with self.assertRaises(MarketLimit):
            MarketTurn("source-feedback").check(64000)

    async def test_chat_is_independent(self):
        send = Mock(return_value=(200, b""))
        broker = ModelBroker("stub", AsyncMock(return_value=True), send=send)
        await broker(request())
        await broker(request(2))
        self.assertEqual(send.call_count, 2)
        self.assertEqual(json.loads(send.call_args.args[0])["max_tokens"], 4096)
