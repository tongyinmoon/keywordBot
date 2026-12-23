import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from monitor import rss_entry, tg_entry, send_loop
from core import Store, Rules, Entry

class FakeMessage:
    raw_text = "便宜 ISP VPS"
    def get_entities_text(self):
        return [(SimpleNamespace(url="https://www.nodeseek.com/post-123-1"),self.raw_text)]

class SourcesTests(unittest.TestCase):
    def test_tg_hidden_link(self):
        entry = tg_entry(FakeMessage())
        self.assertEqual(entry.url,"https://www.nodeseek.com/post-123-1")
        self.assertEqual(entry.title,"便宜 ISP VPS")
    def test_rss_html(self):
        item = dict(link="https://linux.do/t/topic/111", title="VPS", summary="<p>AT&amp;T</p>", tags=[{"term":"情报"}])
        entry = rss_entry(item)
        self.assertEqual(entry.body,"AT&T")
        self.assertEqual(entry.category,"情报")
    def test_send_retry(self):
        import httpx
        import os
        from unittest.mock import patch
        async def check(db):
            requests = []
            def handler(request):
                requests.append(request)
                return httpx.Response(429,json={"ok":False,"parameters":{"retry_after":1}}) if len(requests)==1 else httpx.Response(200,json={"ok":True})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with patch.dict(os.environ,{"BOT_TOKEN":"fake-token","CHAT_ID":"123"}):
                    task = asyncio.create_task(send_loop(db,client,False))
                    for _ in range(40):
                        await asyncio.sleep(.1)
                        if db.stats()[0]["delivery"]=="sent":
                            break
                    task.cancel()
                    try: await task
                    except asyncio.CancelledError: pass
            self.assertEqual(db.stats()[0]["delivery"],"sent")
            self.assertEqual(len(requests),2)
        with tempfile.TemporaryDirectory() as tmp:
            db = Store(Path(tmp)/"test.sqlite",Rules({"NS":{"keywords":["ISP"]}}))
            db.ingest(Entry("https://nodeseek.com/post-123-1","ISP",source="tg"))
            asyncio.run(check(db))
            db.db.close()
