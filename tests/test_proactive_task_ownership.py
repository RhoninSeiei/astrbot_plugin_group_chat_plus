"""Exercise real asyncio tasks from distinct imports without a running bot."""
import ast
import asyncio
import logging
from pathlib import Path
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "utils" / "proactive_chat_manager.py"
MODULE = "plugins.chat.utils.proactive_chat_manager"


def load_manager(module=MODULE, path=SOURCE):
    # Compile the production class methods, preserving their module, code
    # location and classmethod binding across independent hot reloads.
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    manager = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name == "ProactiveChatManager")
    manager.body = [n for n in manager.body
                    if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))
                    and n.name in {"_background_check_loop", "_cancel_orphan_background_tasks",
                                   "_owns_background_task", "stop_background_task"}]
    namespace = dict(__name__=module, Context=object, asyncio=asyncio, time=time,
                     logger=logging.getLogger(__name__))
    exec(compile(ast.Module(body=[manager], type_ignores=[]), str(path), "exec"), namespace)
    cls = namespace["ProactiveChatManager"]
    cls._debug_mode = False
    cls._background_task = None
    cls._is_running = True
    cls._proactive_check_interval = 600
    cls._save_states_to_disk = staticmethod(lambda: None)
    return cls


class ProactiveOwnershipTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def launch(self, manager, *, registered=True):
        task = asyncio.create_task(manager._background_check_loop(None, {}, None))
        self.tasks.append(task)
        if registered:
            manager._background_task = task
        return task

    async def test_only_previous_registered_task_is_cancelled(self):
        old = self.launch(load_manager())
        peer = self.launch(load_manager("plugins.peer.utils.proactive_chat_manager",
                                        Path("/other/utils/proactive_chat_manager.py")))
        unrelated = asyncio.create_task(asyncio.sleep(600), name=old.get_name())
        self.tasks.append(unrelated)
        await asyncio.sleep(0)
        load_manager()._cancel_orphan_background_tasks()
        await asyncio.sleep(0)
        self.assertTrue(old.done())
        self.assertFalse(peer.done())
        self.assertFalse(unrelated.done())

    async def test_incomplete_or_conflicting_owner_is_left_alone(self):
        same_file = self.launch(load_manager("plugins.other.utils.proactive_chat_manager"))
        same_module = self.launch(load_manager(path=Path("/copy/utils/proactive_chat_manager.py")))
        # Two calls to the exact same method, only one recorded by its owner.
        owner = load_manager()
        loose = self.launch(owner, registered=False)
        recorded = self.launch(owner)
        await asyncio.sleep(0)
        load_manager()._cancel_orphan_background_tasks()
        await asyncio.sleep(0)
        self.assertTrue(recorded.done())
        self.assertFalse(same_file.done())
        self.assertFalse(same_module.done())
        self.assertFalse(loose.done())

    async def test_repeated_reload_keeps_one_owner_while_peer_survives(self):
        peer = self.launch(load_manager("plugins.peer.utils.proactive_chat_manager"))
        for _ in range(4):
            owner = load_manager()
            owner._cancel_orphan_background_tasks()
            current = self.launch(owner)
            await asyncio.sleep(0)
            self.assertEqual([task for task in self.tasks if not task.done()], [peer, current])
        await owner.stop_background_task()
        await owner.stop_background_task()
        self.assertTrue(current.done())
        self.assertIsNone(owner._background_task)
        self.assertFalse(peer.done())


if __name__ == "__main__":
    unittest.main()
