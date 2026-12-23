import asyncio
import logging
import os
import sqlite3
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from core import Entry, Rules, Store, utf16_len, MAX_SEND_ATTEMPTS
from commands import CommandManager
from monitor import parse_rss, tg_entry, send_loop, supervise, tg_loop

class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"watch.sqlite"
        self.store=Store(self.path,Rules({"NS":{"keywords":["ISP"]},"L":{}}))
    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()
    def test_default_false_positives(self):
        with open("config.toml","rb") as f:
            rules=Rules(tomllib.load(f)["rules"])
        p=dict(site="NS",title="",body="attack matter pattern attention display dispatch whisper 赠送流量",category="",author="")
        self.assertEqual(rules.match(p)[0],"")
        p["body"]="ISP节点 ATT VPS"
        self.assertTrue(rules.match(p)[0])
        p["body"]="抽奖"
        self.assertIn("抽奖",rules.match(p)[0])
    def test_rss_bozo_tolerance(self):
        with patch("feedparser.parse",return_value=SimpleNamespace(version="rss20",bozo=True,entries=[{"title":"valid"}])):
            self.assertEqual(len(parse_rss(b"fake").entries),1)
        for invalid in (SimpleNamespace(version="",bozo=False,entries=[]),SimpleNamespace(version="rss20",bozo=True,entries=[])):
            with patch("feedparser.parse",return_value=invalid):
                with self.assertRaises(ValueError): parse_rss(b"fake")
    def test_author_header_not_body(self):
        class Msg:
            def __init__(self,text):self.raw_text=text
            def get_entities_text(self):return [(SimpleNamespace(url="https://linux.do/t/topic/345"),"话题")]
        self.assertEqual(tg_entry(Msg("Alice 在 话题 中发帖\n正文")).author,"Alice")
        self.assertEqual(tg_entry(Msg("话题\nAlice 在 话题 中发帖")).author,"")
    def test_utf16_and_link(self):
        url="https://www.nodeseek.com/post-123-1"
        self.store.ingest(Entry(url,"ISP"+"😀"*5000,"😀"*5000))
        row=self.store.pending()
        self.assertLessEqual(utf16_len(row["message"]),3800)
        self.assertTrue(row["message"].endswith(url))
    def test_retry_limit_dead_and_requeue(self):
        self.store.ingest(Entry("https://nodeseek.com/post-123-1","ISP"))
        for _ in range(MAX_SEND_ATTEMPTS):
            self.store.retry(self.store.pending(now=10**12),"network")
        self.assertIsNone(self.store.pending(now=10**12))
        self.assertEqual(self.store.stats()[0]["delivery"],"dead")
        self.assertEqual(self.store.requeue_dead("NS"),1)
        self.assertEqual(self.store.pending()["attempts"],0)
    def test_permanent_http_failure(self):
        import httpx
        self.store.ingest(Entry("https://nodeseek.com/post-123-1","ISP"))
        calls=[]
        def handler(request):
            calls.append(1)
            return httpx.Response(400,json={"ok":False})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
                with patch.dict(os.environ,{"BOT_TOKEN":"fake","CHAT_ID":"42"}):
                    task=asyncio.create_task(send_loop(self.store,c,False))
                    for _ in range(40):
                        if self.store.stats()[0]["delivery"]=="dead": break
                        await asyncio.sleep(.025)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError): await task
        asyncio.run(run())
        self.assertEqual(self.store.stats()[0]["delivery"],"dead")
        self.assertEqual(len(calls),1)
    def test_pause_does_not_drop_pending_and_history_stays(self):
        manager=CommandManager(self.store)
        url="https://nodeseek.com/post-123-1"
        self.store.ingest(Entry(url,"ISP",source="tg"))
        manager.handle("/pause ns")
        self.store.ingest(Entry(url,"ISP",source="rss"))
        self.assertIsNotNone(self.store.pending())
        self.assertEqual(self.store.stats()[0]["ever_matched"],1)
        self.assertIn("历史命中过 1",manager.status())
    def test_reset_persistent(self):
        manager=CommandManager(self.store)
        manager.handle("/add ns new")
        self.assertIn("确认",manager.handle("/reset ns"))
        self.assertIn("new",manager.show("NS"))
        manager.handle("/reset ns confirm")
        self.assertNotIn("new",manager.show("NS"))
        self.assertIsNone(self.store.get("rules:NS"))
        self.store.db.close()
        self.store=Store(self.path,Rules({"NS":{"keywords":["other"]},"L":{}}))
        self.assertIn("other",CommandManager(self.store).show("NS"))
    def test_supervisor_keeps_sibling_alive(self):
        calls=[]
        async def crash():
            calls.append("try")
            if len(calls)==1: raise RuntimeError("transient")
            await asyncio.sleep(10)
        async def run():
            task=asyncio.create_task(supervise("tg",crash,minimum=.01,maximum=.02))
            await asyncio.sleep(.05)
            self.assertGreaterEqual(len(calls),2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        asyncio.run(run())
    def test_full_history_batch_reconciles_promptly(self):
        store=self.store
        for site in ("NS","L"):store.set("tg:cursor:"+site,0)
        class FakeTG:
            async def connect(self):pass
            async def disconnect(self):pass
            async def is_user_authorized(self):return True
            async def get_entity(self,name):return SimpleNamespace(id=1 if name=="nodeseekc" else 2)
            def on(self,event):return lambda fn:fn
            async def get_messages(self,ch,limit,min_id,reverse):
                if ch.id!=1:return []
                return [SimpleNamespace(id=i,raw_text="",get_entities_text=lambda:[]) for i in range(1,limit+1)]
        sleep=AsyncMock(side_effect=asyncio.CancelledError)
        async def run():
            with patch("telethon.TelegramClient",return_value=FakeTG()),patch("telethon.events.NewMessage"),patch("monitor.asyncio.sleep",sleep),patch.dict(os.environ,{"API_ID":"1","API_HASH":"fake"}):
                with self.assertRaises(asyncio.CancelledError):await tg_loop(store,120,2)
        asyncio.run(run())
        sleep.assert_awaited_once_with(2)
        self.assertEqual(self.store.get("tg:cursor:NS"),"2")
    def test_migration(self):
        self.store.ingest(Entry("https://nodeseek.com/post-123-1","ISP"))
        self.store.delivered(self.store.pending())
        self.store.db.execute("ALTER TABLE posts DROP COLUMN ever_matched")
        self.store.db.commit()
        self.store.db.close()
        self.store=Store(self.path,Rules({"NS":{"keywords":[]},"L":{}}))
        self.assertEqual(self.store.stats()[0]["ever_matched"],1)

if __name__=="__main__":
    unittest.main()
