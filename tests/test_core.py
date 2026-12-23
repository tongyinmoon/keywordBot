import tempfile
import unittest
from pathlib import Path
from core import Entry, Rules, Store, topic

class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/"test.sqlite"
        self.rules = Rules({"NS":{"keywords":["ISP","AT&T"],"categories":["情报"],"exclude":["求购"],"giveaways":True},"L":{"keywords":["VPS"]}})
        self.store = Store(self.path,self.rules)
        self.url = "https://www.nodeseek.com/post-123-1"
    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()
    def test_canonical(self):
        self.assertEqual(topic("https://nodeseek.com/post-123-3?x=1"),("NS","123",self.url))
        self.assertEqual(topic("https://linux.do/t/some-topic/345/1")[:2],("L","345"))
        self.assertEqual(topic("https://linux.do/t/topic/345/1")[:2],("L","345"))
        self.assertIsNone(topic("https://nodeseek.com.evil.test/post-123-1"))
    def test_later_richer_feed_and_dedupe(self):
        self.store.ingest(Entry(self.url,"新商家",source="tg"))
        self.assertIsNone(self.store.pending())
        self.store.ingest(Entry(self.url,"新商家","提供 AT&T IP",source="rss"))
        row = self.store.pending()
        self.assertIsNotNone(row)
        self.store.delivered(row)
        self.store.ingest(Entry(self.url,"AT&T 补货",source="tg"))
        self.assertIsNone(self.store.pending())
        s = self.store.stats()[0]
        self.assertEqual((s["tg"],s["rss"],s["delivery"]),(1,1,"sent"))
    def test_baseline(self):
        self.store.ingest(Entry(self.url,"ISP",source="rss"),baseline=True)
        self.store.ingest(Entry(self.url,"ISP",source="tg"))
        self.assertIsNone(self.store.pending())
    def test_category_unknown_then_match(self):
        self.store.ingest(Entry(self.url,"消息",source="tg"))
        self.assertIn("unknown",self.store.stats()[0]["decision"])
        self.store.ingest(Entry(self.url,"消息",category="情报",source="rss"))
        self.assertIsNotNone(self.store.pending())
    def test_exclude(self):
        self.store.ingest(Entry(self.url,"ISP 求购",source="rss"))
        self.assertIsNone(self.store.pending())
    def test_retry_restart(self):
        self.store.ingest(Entry(self.url,"ISP",source="tg"))
        row = self.store.pending()
        self.store.retry(row,"HTTP 429",10)
        self.store.db.close()
        self.store = Store(self.path,self.rules)
        self.assertIsNone(self.store.pending())
        retry = self.store.pending(now=10**12)
        self.assertEqual(retry["attempts"],1)
        self.store.delivered(retry)
        self.assertIsNone(self.store.pending(now=10**12))
    def test_cursor(self):
        self.store.set("tg:cursor:NS",40)
        self.store.set("tg:cursor:NS",41)
        self.assertEqual(self.store.get("tg:cursor:NS"),"41")
    def test_giveaway(self):
        self.store.ingest(Entry(self.url,"圣诞抽奖",source="tg"))
        self.assertIsNotNone(self.store.pending())
    def test_richer_exclusion_cancels_unsent(self):
        self.store.ingest(Entry(self.url,"ISP",source="tg"))
        self.store.ingest(Entry(self.url,"ISP 求购",source="rss"))
        self.assertIsNone(self.store.pending())
