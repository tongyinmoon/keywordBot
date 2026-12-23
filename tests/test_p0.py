import pathlib
import tempfile
import unittest
from core import Entry, Rules, Store
from commands import CommandManager

class P0Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=pathlib.Path(self.tmp.name)/"db.sqlite"
        self.defaults={"NS":{},"L":{}}
        self.store=Store(self.path,Rules(self.defaults))
        self.manager=CommandManager(self.store)
    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()
    def ingest(self,i,title,category=""):
        self.store.ingest(Entry(f"https://nodeseek.com/post-{i}-1",title,category=category))
        return self.store.db.execute("SELECT decision FROM posts WHERE id=?",(str(i),)).fetchone()[0]
    def restart(self):
        self.store.db.close()
        self.store=Store(self.path,Rules(self.defaults))
        self.manager=CommandManager(self.store)
    def test_combo_literal_ampersand_and_category(self):
        self.manager.handle("/and ns category:交易 & kw:AT&T")
        self.assertEqual(self.ingest(1,"AT&T","交易"),"matched")
        self.assertEqual(self.ingest(2,"AT&T","日常"),"no_match")
        self.assertEqual(self.ingest(3,"AT and test","交易"),"no_match")
        self.assertNotEqual(self.ingest(4,"AT&T"),"matched")
        self.assertIn("至少",self.manager.handle("/and ns kw:AT&T"))
    def test_toggle_persist_delete_readd(self):
        self.manager.handle("/add ns 家宽")
        self.manager.handle("/off ns kw:家宽")
        self.assertEqual(self.ingest(1,"家宽","交易"),"no_match")
        self.assertIn("⏸ 家宽",self.manager.handle("/list ns"))
        self.restart()
        self.assertEqual(self.ingest(2,"家宽","交易"),"no_match")
        self.manager.handle("/on ns kw:家宽")
        self.assertEqual(self.ingest(3,"家宽","交易"),"matched")
        self.manager.handle("/off ns kw:家宽")
        self.manager.handle("/remove ns 家宽")
        self.manager.handle("/add ns 家宽")
        self.assertEqual(self.ingest(4,"家宽","交易"),"matched")
    def test_history_previous_match(self):
        self.manager.handle("/add ns 家宽")
        self.ingest(1,"家宽","交易")
        self.ingest(2,"other","交易")
        self.manager.handle("/off ns kw:家宽")
        self.ingest(1,"家宽","交易")
        result=self.manager.handle("/history ns matched")
        self.assertIn("命中：家宽",result)
        self.assertIn("post-1-1",result)
        self.assertNotIn("post-2-1",result)
        self.assertIn("post-2-1",self.manager.handle("/history ns"))
    def test_alert_once_persistent_and_recovery(self):
        for _ in range(2): self.store.health("RSS NS",False,"HTTP 503")
        self.assertIsNone(self.store.pending())
        self.restart()
        self.store.health("RSS NS",False,"HTTP 503")
        row=self.store.pending()
        self.assertIn("连续 3 次",row["message"])
        self.store.delivered(row)
        self.store.health("RSS NS",False,"HTTP 503")
        self.assertIsNone(self.store.pending())
        self.store.health("RSS NS",True,"HTTP 200")
        row=self.store.pending()
        self.assertIn("已恢复",row["message"])
        self.store.delivered(row)
        self.store.health("RSS NS",True,"HTTP 304")
        self.assertIsNone(self.store.pending())
        self.assertIn("连续失败 0",self.manager.handle("/status"))
