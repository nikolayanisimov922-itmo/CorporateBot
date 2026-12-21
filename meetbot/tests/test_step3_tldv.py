"""Шаг 3 (часть 1): повторы, клиент tl;dv, образцы без личных данных."""
from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from aiogram.methods import SendDocument, SendMessage
from aiohttp import web

from meetbot import retry
from meetbot.handlers import tldv_sample
from meetbot.__main__ import build_dispatcher
from meetbot.retry import ApiError, with_retries
from meetbot.sample import sanitize
from meetbot.tests.helpers import make_svc
from meetbot.tests.test_step1_skeleton import IVAN, NIKOLAY, FakeBot, make_config, msg_update
from meetbot.tldv import TldvClient


class Retries(unittest.TestCase):
    def run_calls(self, outcomes):
        """outcomes: список ApiError или значений; возвращает (результат|ошибка, паузы)."""
        sleeps, it = [], iter(outcomes)

        async def call():
            x = next(it)
            if isinstance(x, Exception):
                raise x
            return x

        async def fake_sleep(sec):
            sleeps.append(sec)

        with mock.patch.object(retry.asyncio, "sleep", fake_sleep):
            try:
                return asyncio.run(with_retries(call, "test")), sleeps
            except ApiError as err:
                return err, sleeps

    def test_5_15_then_ok(self):
        res, sleeps = self.run_calls([ApiError("x", 503, ""), ApiError("x", 500, ""), "ok"])
        self.assertEqual((res, sleeps), ("ok", [5, 15]))

    def test_gives_up_after_three_retries(self):
        res, sleeps = self.run_calls([ApiError("x", 502, "")] * 4)
        self.assertIsInstance(res, ApiError)
        self.assertEqual(sleeps, [5, 15, 30])

    def test_retry_after_if_longer(self):
        res, sleeps = self.run_calls([ApiError("x", 429, "", retry_after=40), ApiError("x", 429, "", 2), "ok"])
        self.assertEqual(sleeps, [40, 15])

    def test_no_retry_on_404_and_401(self):
        for code in (401, 404):
            res, sleeps = self.run_calls([ApiError("x", code, "")])
            self.assertEqual((res.status, sleeps), (code, []))

    def test_network_error_is_retried(self):
        res, sleeps = self.run_calls([ApiError("x", 0, "сеть"), "ok"])
        self.assertEqual((res, sleeps), ("ok", [5]))


class Sanitize(unittest.TestCase):
    def test_keeps_structure_hides_people(self):
        raw = {
            "id": "65f1c2d3e4a5b6c7d8e9f0a1", "name": "Планёрка продаж с Полиной",
            "happenedAt": "2026-12-20T09:00:00.000Z", "duration": 3540.5, "status": "completed",
            "url": "https://tldv.io/app/meetings/65f1c2", "isPrivate": False,
            "invitees": [{"name": "Polina Zhikhareva", "email": "Zhikhareva.P@ivanogienko.work"},
                         {"name": "Ivan", "email": "io@ivanogienko.work"}],
            "organizer": {"email": "zhikhareva.p@ivanogienko.work"},
            "data": [{"speaker": "Polina", "text": "Сделаю до пятницы", "startTime": 12.3}] * 5,
        }
        out = sanitize(raw)
        text = json.dumps(out, ensure_ascii=False)
        for secret in ("Полин", "Polina", "Zhikhareva", "io@", "Сделаю", "Ivan"):
            self.assertNotIn(secret, text)
        self.assertEqual(out["id"], raw["id"])
        self.assertEqual(out["happenedAt"], raw["happenedAt"])
        self.assertEqual(out["duration"], 3540.5)
        self.assertEqual(out["status"], "completed")
        self.assertIs(out["isPrivate"], False)
        self.assertEqual(out["url"], "https://tldv.io/<ссылка>")
        # одна и та же почта → один и тот же псевдоним, домен сохраняется
        self.assertEqual(out["invitees"][0]["email"], "user1@ivanogienko.work")
        self.assertEqual(out["organizer"]["email"], "user1@ivanogienko.work")
        self.assertEqual(len(out["data"]), 4)
        self.assertEqual(out["data"][-1], "<… всего элементов: 5>")
        self.assertEqual(out["data"][0]["startTime"], 12.3)


class ClientAgainstLocalServer(unittest.TestCase):
    """Настоящий aiohttp-клиент против подставного сервера на 127.0.0.1."""

    def test_headers_retry_and_errors(self):
        seen = []
        state = {"fail": 1}

        async def meetings(request):
            seen.append(dict(request.headers))
            if state["fail"]:
                state["fail"] -= 1
                return web.Response(status=503, text="busy")
            return web.json_response({"results": [{"id": "m1"}]})

        async def notes(request):
            return web.Response(status=404, text="no notes")

        async def scenario():
            app = web.Application()
            app.router.add_get("/v1alpha1/meetings", meetings)
            app.router.add_get("/v1alpha1/meetings/{id}/notes", notes)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            try:
                async with TldvClient("SECRET", f"http://127.0.0.1:{port}") as api:
                    got = await api.meetings()
                    with self.assertRaises(ApiError) as ctx:
                        await api.notes("m1")
                return got, ctx.exception
            finally:
                await runner.cleanup()

        async def no_sleep(sec):
            return None

        with mock.patch.object(retry.asyncio, "sleep", no_sleep):
            got, err = asyncio.run(scenario())
        self.assertEqual(got, {"results": [{"id": "m1"}]})
        self.assertEqual(len(seen), 2)  # 503 → повтор
        self.assertEqual(seen[0]["x-api-key"], "SECRET")
        self.assertEqual(seen[0]["User-Agent"], "IO-MeetBot/1.0")
        self.assertEqual(err.status, 404)
        self.assertNotIn("SECRET", str(err))


class FakeTldv:
    def __init__(self, key, base):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def meetings(self):
        return {"page": 1, "results": [{"id": "abc123def456ghi7", "name": "Планёрка с Аяной",
                                        "invitees": [{"email": "mukanova.a@ivanogienko.work"}]}]}

    async def transcript(self, mid):
        assert mid == "abc123def456ghi7"
        return {"data": [{"speaker": "Ayana Mukanova", "text": "Подготовлю смету"}]}

    async def notes(self, mid):
        raise ApiError("tl;dv", 404, "not ready")


class SampleCommand(unittest.TestCase):
    def feed(self, uid, text, **cfg):
        bot = FakeBot()
        dp = build_dispatcher(make_config(**cfg), make_svc())
        with mock.patch.object(tldv_sample, "TldvClient", FakeTldv):
            asyncio.run(dp.feed_update(bot, msg_update(uid, text)))
        return bot.sent

    def test_admin_gets_sanitized_files(self):
        sent = self.feed(NIKOLAY, "/tldv_sample", tldv_api_key="k")
        docs = [m for m in sent if isinstance(m, SendDocument)]
        self.assertEqual([d.document.filename for d in docs], ["tldv_meetings.json", "tldv_transcript.json"])
        body = "".join(d.document.data.decode() for d in docs)
        for secret in ("Аян", "Ayana", "mukanova", "смету"):
            self.assertNotIn(secret, body)
        self.assertIn("abc123def456ghi7", body)
        summary = [m.text for m in sent if isinstance(m, SendMessage)][-1]
        self.assertIn("/notes: ❌", summary)
        self.assertIn("встреч на странице: 1", summary)

    def test_no_key(self):
        sent = self.feed(NIKOLAY, "/tldv_sample")
        self.assertIn("TLDV_API_KEY", sent[0].text)

    def test_managers_cannot(self):
        sent = self.feed(IVAN, "/tldv_sample", tldv_api_key="k")
        self.assertFalse(any(isinstance(m, SendDocument) for m in sent))


if __name__ == "__main__":
    unittest.main()
