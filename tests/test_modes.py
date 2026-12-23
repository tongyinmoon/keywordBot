import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import Store, Rules
from commands import CommandManager, ModeController, MODE_KEY, MODE_KEYBOARD, reply
from monitor import tg_mode_loop

class ModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"watch.sqlite"
        self.store=Store(self.path,Rules({"NS":{},"L":{}}))
    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()
    def test_mode_persists_and_buttons(self):
        c=ModeController(self.store,"dual",lambda:None)
        manager=CommandManager(self.store,c)
        self.assertIn("已保存",manager.handle("🌐 RSS 模式"))
        self.assertEqual(self.store.get(MODE_KEY),"rss")
        self.store.db.close()
        self.store=Store(self.path,Rules({"NS":{},"L":{}}))
        c=ModeController(self.store,"dual",lambda:None)
        self.assertEqual(c.mode,"rss")
        self.assertIn("RSS-only",CommandManager(self.store,c).status())
    def test_no_session_does_not_change_setting(self):
        c=ModeController(self.store,"rss",lambda:"还没有登录")
        self.assertIn("未切换",c.request("dual"))
        self.assertEqual(c.mode,"rss")
        self.assertIsNone(self.store.get(MODE_KEY))
    def test_explicit_rss_only_lock(self):
        self.store.set(MODE_KEY,"dual")
        c=ModeController(self.store,"rss",lambda:None,locked="--rss-only")
        self.assertEqual(c.mode,"rss")
        self.assertIn("锁定",c.request("dual"))
        self.assertEqual(self.store.get(MODE_KEY),"dual")
    def test_actual_worker_stop_and_restart(self):
        events=[]
        async def run():
            c=ModeController(self.store,"rss",lambda:None)
            async def worker(on_ready):
                events.append("connect")
                on_ready()
                try:await asyncio.Event().wait()
                finally:events.append("disconnect")
            task=asyncio.create_task(tg_mode_loop(c,worker))
            try:
                await asyncio.sleep(.01)
                self.assertEqual(events,[])
                c.request("dual")
                await asyncio.sleep(.03)
                self.assertEqual(events,["connect"])
                self.assertEqual(c.tg_state,"已连接")
                c.request("rss")
                await asyncio.sleep(.03)
                self.assertEqual(events,["connect","disconnect"])
                self.assertIn("已关闭",c.tg_state)
                c.request("dual")
                await asyncio.sleep(.03)
                self.assertEqual(events,["connect","disconnect","connect"])
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):await task
            self.assertEqual(events,["connect","disconnect","connect","disconnect"])
        asyncio.run(run())
    def test_keyboard_payload(self):
        import httpx,json
        r=[]
        def handler(req):
            r.append(json.loads(req.content))
            return httpx.Response(200,json={"ok":True})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
                await reply(c,"fake",42,"switch modes",keyboard=True)
        asyncio.run(run())
        self.assertEqual(r[0]["reply_markup"],MODE_KEYBOARD)
        self.assertIn("🌐 RSS 模式",MODE_KEYBOARD["keyboard"][0])

if __name__=="__main__":
    unittest.main()
