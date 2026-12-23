import asyncio
import tempfile
import unittest
from pathlib import Path
from core import Entry, Rules, Store
from commands import CommandManager, owner_message, command_loop

def update(user, chat_type="private", chat_id=None, text="/add ns ATT", update_id=1):
    return {"update_id":update_id,"message":{"chat":{"id":user if chat_id is None else chat_id,"type":chat_type},
            "from":{"id":user,"is_bot":False},"text":text}}

class CommandsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"test.sqlite"
        self.store=Store(self.path,Rules({"NS":{"keywords":[]},"L":{}}))
        self.manager=CommandManager(self.store)
    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()
    def test_owner_only(self):
        self.assertEqual(owner_message(update(42),42),"/add ns ATT")
        self.assertIsNone(owner_message(update(43),42))
        self.assertIsNone(owner_message(update(42,"group"),42))
        self.assertIsNone(owner_message(update(43,chat_id=42),42))
    def test_live_filter_and_persistence(self):
        self.manager.handle("/add ns AT&T")
        self.store.ingest(Entry("https://nodeseek.com/post-100-1","AT&T VPS",source="tg"))
        self.assertIsNotNone(self.store.pending())
        self.store.db.close()
        self.store=Store(self.path,Rules({"NS":{"keywords":[]},"L":{}}))
        self.manager=CommandManager(self.store)
        self.assertIn("AT&T",self.manager.handle("/list ns"))
        self.manager.handle("/remove ns at&t")
        self.store.ingest(Entry("https://nodeseek.com/post-101-1","AT&T VPS",source="tg"))
        self.assertEqual(self.store.stats()[0]["decision"],"no_match/category_unknown")
    def test_category_and_giveaway(self):
        self.manager.handle("/category ns 交易")
        self.store.ingest(Entry("https://nodeseek.com/post-100-1","便宜小鸡",category="交易"))
        self.assertIn("分区",self.store.stats()[0]["reason"])
        self.manager.handle("/giveaway l on")
        self.store.ingest(Entry("https://linux.do/t/topic/200","圣诞抽奖"))
        self.assertIn("抽奖",self.store.stats()[0]["reason"])
        self.manager.handle("/giveaway l off")
        self.store.ingest(Entry("https://linux.do/t/topic/201","圣诞抽奖"))
        self.assertEqual(self.store.stats()[0]["delivery"],"-")
    def test_regex_validation_and_idempotence(self):
        self.assertIn("无效",self.manager.handle("/addregex ns ["))
        self.manager.handle("/addregex ns AT&T|Verizon")
        self.manager.handle("/addregex ns AT&T|Verizon")
        self.assertEqual(len(self.manager.rules["NS"]["regex"]),1)
        self.store.ingest(Entry("https://nodeseek.com/post-102-1","verizon IP"))
        self.assertIsNotNone(self.store.pending())
    def test_pause_resume(self):
        self.manager.handle("/add ns ISP")
        self.manager.handle("/pause ns")
        self.store.ingest(Entry("https://nodeseek.com/post-103-1","ISP"))
        self.assertEqual(self.store.stats()[0]["decision"],"paused")
        self.manager.handle("/resume ns")
        self.store.ingest(Entry("https://nodeseek.com/post-104-1","ISP"))
        self.assertIsNotNone(self.store.pending())
    def test_poll_commands(self):
        import httpx
        responses=[]
        polls=0
        async def handler(request):
            nonlocal polls
            path=request.url.path
            if path.endswith("/getUpdates"):
                polls+=1
                if polls==1: return httpx.Response(200,json={"ok":True,"result":[update(43,update_id=10,text="/add ns unwanted"),update(42,update_id=11)]})
                await asyncio.sleep(60)
            if path.endswith("/sendMessage"):
                responses.append(request.content)
            return httpx.Response(200,json={"ok":True,"result":True})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
                task=asyncio.create_task(command_loop(self.manager,c,"123:fake",42))
                for _ in range(40):
                    await asyncio.sleep(.05)
                    if self.store.get("bot:offset:123")=="12": break
                task.cancel()
                try: await task
                except asyncio.CancelledError: pass
        asyncio.run(run())
        self.assertEqual(self.manager.rules["NS"]["keywords"],["ATT"])
        self.assertEqual(self.store.get("bot:offset:123"),"12")
        self.assertEqual(len(responses),1)
