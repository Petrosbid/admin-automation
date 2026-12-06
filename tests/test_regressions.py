"""Offline regression checks for the Windows bot. Run with unittest discover -s tests."""
import asyncio
from contextlib import chdir
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import yaml
from aiogram import Bot, Dispatcher
from aiogram.types import Update


def setUpModule():
    # The application reads config.yaml at import. Keep every generated file in the fixture.
    global app
    temp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(temp.cleanup)
    root = Path(temp.name)
    config = {
        "telegram": {"admin_ids": [123]},
        "paths": {"workspace_dir": str(root / "media"), "presets_dir": str(root / "presets")},
        "branding": {"global_title_and_track_name": "A&B"},
        "monitor": {"enabled": False},
        "qbittorrent": {"username": "sample-user", "password": "sample-password", "webui_url": "localhost"},
    }
    (root / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with patch.dict(os.environ, {"TELEGRAM_ADMIN_IDS": "123"}), chdir(root):
        import main
        app = main


class FileOperations(unittest.TestCase):
    def test_subtitle_encodings(self):
        subtitle = "1\n00:00:00,000 --> 00:00:01,000\nسلام\n"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "subtitle.srt"
            for encoding in ("utf-16", "utf-8-sig", "cp1256"):
                with self.subTest(encoding=encoding):
                    path.write_bytes(subtitle.encode(encoding))
                    self.assertEqual(app.main_handlers_mod.SubtitleService.read_subtitle_safe(path), subtitle)

    def test_batch_rename_rolls_back_after_second_phase_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            files = [Path(temp) / name for name in ("a.mkv", "b.mkv")]
            for index, file in enumerate(files):
                file.write_bytes(bytes([index]))
            rename = Path.rename

            def fail_second(path, dest):
                if dest.name == "new02.mkv":
                    raise PermissionError("test lock")
                return rename(path, dest)

            with patch.object(Path, "rename", fail_second), self.assertRaises(PermissionError):
                app.main_handlers_mod._rename_files(files, "new*")
            self.assertEqual(set(Path(temp).iterdir()), set(files))
            self.assertEqual([p.read_bytes() for p in files], [bytes([0]), bytes([1])])

    def test_attachment_basename(self):
        from core.file_names import safe_basename as clean
        self.assertEqual(clean(r"nested\subtitle.srt"), "subtitle.srt")
        self.assertEqual(clean("..", "fallback.srt"), "fallback.srt")


class BotRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot(token="123456:offline-test")
        self.addAsyncCleanup(self.bot.session.close)
        self.dp = Dispatcher()
        self.dp.update.outer_middleware(app.AdminAccessMiddleware())
        app._attach_all_routers(self.dp)
        self.request = AsyncMock(return_value=True)
        self.enterContext(patch.object(self.bot.session, "make_request", self.request))

    async def feed(self, *, command=None, callback=None, user=123):
        sender = {"id": user, "is_bot": False, "first_name": "Test"}
        message = {"message_id": 1, "date": 1700000000, "chat": {"id": user, "type": "private"},
                   "from": sender, "text": command or "menu"}
        payload = {"message": message} if command else {"callback_query": {
            "id": "test", "from": sender, "chat_instance": "test", "message": message, "data": callback,
        }}
        self.request.reset_mock()
        update = Update.model_validate({"update_id": 1, **payload}, context={"bot": self.bot})
        await self.dp.feed_update(self.bot, update)
        return [call.args[1] for call in self.request.await_args_list]

    async def test_admin_home_and_menu(self):
        reply, = await self.feed(command="/start")
        self.assertIn("A&amp;B", reply.text)
        self.assertIn("menu:queues", str(reply.reply_markup))
        self.assertIn("eztv:page:0", str(reply.reply_markup))

    async def test_nonadmin_callback_is_blocked(self):
        reply, = await self.feed(callback="menu:settings", user=456)
        self.assertEqual(type(reply).__name__, "AnswerCallbackQuery")
        self.assertTrue(reply.show_alert)

    async def test_settings_hide_secrets_and_reject_private_edit(self):
        _, section = await self.feed(callback="cfgsec:qbittorrent")
        self.assertNotIn("password", str(section))
        self.assertNotIn("username", str(section))
        reply, = await self.feed(callback="cfgkey:qbittorrent:password")
        self.assertTrue(reply.show_alert)

    async def test_cancel_settings_input(self):
        await self.feed(callback="cfgkey:branding:global_title_and_track_name")
        await self.feed(callback="cfgsec:branding")
        self.assertEqual(await self.feed(command="ordinary text"), [])
        self.assertEqual(app.cfg.get("branding", "global_title_and_track_name"), "A&B")

    async def test_toggle_refreshes_correct_section(self):
        old = app.cfg.get("monitor", "enabled")
        _, section = await self.feed(callback="cfgkey:monitor:enabled")
        self.assertIn("monsite:url:", str(section.reply_markup))
        self.assertEqual(app.cfg.get("monitor", "enabled"), not old)

    async def test_expired_delete_confirmation(self):
        with patch.object(app.main_handlers_mod.shutil, "rmtree") as remove:
            reply, = await self.feed(callback="fact:confirm_del_dir")
            self.assertTrue(reply.show_alert)
            remove.assert_not_called()

    async def test_start_exits_a_download_prompt(self):
        await self.feed(callback="menu:direct_dl")
        reply, = await self.feed(command="/start")
        self.assertIn("A&amp;B", reply.text)

    async def test_site_toggle_and_cancel_url(self):
        _, section = await self.feed(callback="monsite:toggle:psa")
        self.assertIn("monsite:url:psa", str(section.reply_markup))
        old_url = app.monitor_mod.monitor_service.get_site_url("psa")
        await self.feed(callback="monsite:url:psa")
        await self.feed(callback="cfgsec:monitor")
        await self.feed(command="ordinary text")
        self.assertEqual(app.monitor_mod.monitor_service.get_site_url("psa"), old_url)

    async def test_empty_queue_refresh(self):
        _, screen = await self.feed(callback="menu:queues")
        self.assertIn("qpage:0", str(screen.reply_markup))
        self.assertIn("menu:home", str(screen.reply_markup))


class DownloadInputs(unittest.IsolatedAsyncioTestCase):
    async def test_drive_file_uses_installed_api(self):
        from services.downloader_service import DownloaderService
        with tempfile.TemporaryDirectory() as temp, patch("gdown.download", autospec=True) as download:
            url = "https://drive.google.com/file/d/example/view"
            await DownloaderService._download_gdrive(url, Path(temp))
            download.assert_called_once_with(url=url, output=temp + os.sep, quiet=False, proxy=None)

    async def test_torrent_inputs_have_independent_paths(self):
        from types import SimpleNamespace
        from bot.download_handlers import _save_torrent
        message = SimpleNamespace(document=SimpleNamespace(file_name="episode.torrent"),
                                  bot=SimpleNamespace(download=AsyncMock()))
        one, two = await asyncio.gather(_save_torrent(message), _save_torrent(message))
        self.assertNotEqual(one.parent, two.parent)
        self.assertEqual(one.name, two.name)


class QueueLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_reload_during_job_keeps_batch_and_worker(self):
        mod = app.queue_mod
        queue = mod.QueueManager()
        started, resume = asyncio.Event(), asyncio.Event()

        async def child():
            return 42

        async def parent():
            started.set()
            await resume.wait()
            return await queue.add_task("download", "child", child)

        try:
            job = await queue.add_task("download", "parent", parent, batch_id="batch", notify_completion=False)
            await asyncio.wait_for(started.wait(), 2)
            importlib.reload(mod)
            resume.set()
            async with asyncio.timeout(3):
                while not job.is_finished or not job.result.is_finished:
                    await asyncio.sleep(.01)
            self.assertEqual(job.result.batch_id, "batch")
            self.assertFalse(job.result.notify_completion)
            self.assertEqual(job.result.result, 42)
        finally:
            for worker in queue._workers:
                worker.cancel()
            await asyncio.gather(*queue._workers, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
