"""Offline regression checks for the Windows bot. Run with unittest discover -s tests."""
import asyncio
import errno
from contextlib import chdir
import importlib
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import yaml
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from playwright.async_api import TimeoutError as BrowserTimeout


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


class PaheMonitorChecks(unittest.IsolatedAsyncioTestCase):
    listing = ('<article class="item-list"><h2 class="post-box-title">'
               '<a href="/example/">Example</a></h2></article>')

    def setUp(self):
        self.monitor = app.monitor_mod.SiteMonitorService()
        self.enterContext(patch.object(self.monitor, "ensure_real_browser_open", return_value=True))
        self.enterContext(patch.object(app.monitor_mod.asyncio, "sleep", AsyncMock()))
        self.monitor._browser_context = MagicMock()
        self.proxy = self.enterContext(patch.object(
            app.monitor_mod.ProxyManager, "get_proxy_url", return_value="socks5://127.0.0.1:10808"
        ))
        self.page = MagicMock()
        self.monitor._pw = MagicMock()
        self.launch = self.monitor._pw.chromium.launch_persistent_context = AsyncMock()
        self.launch.return_value.pages = [self.page]
        self.page.is_closed.return_value = False
        self.page.url = "https://pahe.test/"
        self.page.goto = AsyncMock(return_value=MagicMock(status=200))
        self.page.content = AsyncMock(return_value=self.listing)
        self.wait = self.page.locator.return_value.first.wait_for = AsyncMock()

    async def test_proxy_is_required_and_isolated(self):
        self.proxy.return_value = None
        with self.assertRaisesRegex(RuntimeError, "پروکسی"):
            await self.monitor.fetch_site_posts("pahe")
        self.launch.assert_not_awaited()
        self.monitor._browser_context.new_page.assert_not_called()
        self.proxy.return_value = "socks5://127.0.0.1:10808"
        await self.monitor.fetch_site_posts("pahe")
        self.assertIs(await self.monitor._monitor_page("pahe"), self.page)
        self.launch.assert_awaited_once()
        options = self.launch.await_args.kwargs
        self.assertEqual(options["proxy"], {"server": self.proxy.return_value})
        self.assertNotIn("--no-proxy-server", options["args"])

    async def test_http_mode_proxies_dns_and_redirects(self):
        with patch.object(app.monitor_mod.cfg, "get", return_value=False), \
                patch.object(app.monitor_mod.cloudscraper, "create_scraper") as create:
            scraper = create.return_value
            scraper.get.return_value.text = self.listing
            await self.monitor._get_site_html("pahe")
            url = "socks5h://127.0.0.1:10808"
            scraper.proxies.update.assert_called_once_with({"http": url, "https": url})

    async def test_failed_navigation_never_parses_stale_html(self):
        self.page.goto.side_effect = RuntimeError("net::ERR_CONNECTION_FAILED")
        with self.assertRaisesRegex(RuntimeError, "Chromium.*ERR_CONNECTION_FAILED"):
            await self.monitor.fetch_site_posts("pahe")
        self.assertEqual(self.page.goto.await_count, 2)
        self.assertEqual(*self.page.goto.await_args_list)
        self.page.content.assert_not_awaited()

    async def test_chromium_error_document_is_not_a_listing(self):
        self.page.url = "chrome-error://chromewebdata/"
        with self.assertRaisesRegex(RuntimeError, "Chromium.*شبکه"):
            await self.monitor.fetch_site_posts("pahe")
        self.page.content.assert_not_awaited()

    async def test_delayed_listing(self):
        self.page.content.side_effect = ["<title>Loading</title>", self.listing]
        post, = await self.monitor.fetch_site_posts("pahe")
        self.assertEqual(post["title"], "Example")
        self.wait.assert_awaited_once()

    async def test_empty_listing_reports_document_without_query(self):
        self.page.url = "https://other.test/?token=private"
        self.page.content.return_value = "<title>Access denied</title>"
        self.wait.side_effect = BrowserTimeout("timeout")
        with self.assertRaisesRegex(RuntimeError, "Chromium.*HTTP 200.*other.test.*Access denied") as error:
            await self.monitor.fetch_site_posts("pahe")
        self.assertNotIn("private", str(error.exception))

    async def test_late_challenge_keeps_manual_flow(self):
        self.page.content.side_effect = ["<title>Loading</title>", "<title>Just a moment...</title>"]
        self.wait.side_effect = BrowserTimeout("timeout")
        with patch.object(self.monitor, "_wait_for_manual_captcha", return_value=self.listing) as manual:
            post, = await self.monitor.fetch_site_posts("pahe")
        manual.assert_awaited_once()
        self.assertEqual(post["title"], "Example")


class UIndexChecks(unittest.IsolatedAsyncioTestCase):
    listing = ('<table class="sr-table"><tr><td><a href="/details.php?id=1">Example</a>'
               '<a href="magnet:?xt=test">Link</a></td></tr></table>')

    def setUp(self):
        from services import uindex_service as uindex

        self.monitor = uindex.UIndexMonitor()
        self.session = self.enterContext(patch.object(uindex.aiohttp, "ClientSession"))
        self.client = self.session.return_value.__aenter__.return_value = MagicMock()
        self.client.get.return_value.__aenter__.return_value = MagicMock(
            json=AsyncMock(return_value={"msg": "FlareSolverr is ready!"})
        )
        self.reply = AsyncMock(return_value={"status": "error"})
        self.client.post.return_value.__aenter__.return_value = MagicMock(json=self.reply)
        self.launch = self.enterContext(patch.object(uindex, "managed_process"))
        self.track_children = self.enterContext(patch.object(uindex, "_track_solver_children"))
        self.monitor.proxy = "http://localhost:8080"
        self.enterContext(patch.object(uindex.ProxyManager, "get_proxy_url", return_value=self.monitor.proxy))
        page = self.monitor.page = AsyncMock()
        page.is_closed = lambda: False
        self.read = AsyncMock()
        page.locator = lambda selector: self.read
        self.notify = AsyncMock()
        self.now = 0

        async def advance(seconds):
            self.now += seconds

        self.enterContext(patch.object(uindex, "time")).monotonic.side_effect = lambda: self.now
        self.enterContext(patch.object(uindex, "asyncio", wraps=asyncio)).sleep = advance

    async def test_redesigned_listing(self):
        self.read.evaluate.return_value = ("""
            <table class="uk-table has-cat no-rank"><tbody><tr>
            <td class="c-name"><a class="uk-mag" href="magnet:?xt=example"></a>
            <a class="uk-link" href="/details.php?id=42">Example</a><span>New</span></td>
            <td class="c-seed"><span class="uk-s">1,234</span></td>
            <td class="c-leech">7</td></tr></tbody></table>
        """, False, "TV torrents", "https://uindex.org/search.php")
        release, = await self.monitor.fetch(self.notify)
        self.assertEqual(release["title"], "Example")
        self.assertEqual(release["link"], "magnet:?xt=example")
        self.assertEqual(release["seeders"], 1234)
        self.session.assert_not_called()

    async def test_auto_approval_during_redirect(self):
        from patchright.async_api import Error

        self.read.evaluate.side_effect = (
            [(None, True, "", "")] * 40 + [Error("Execution context was destroyed"), (self.listing, False, "", "")]
        )
        releases = await self.monitor.fetch(self.notify)
        self.assertEqual(releases[0]["title"], "Example")
        self.notify.assert_not_awaited()
        self.assertFalse(self.monitor.pending)
        self.session.assert_not_called()

    async def test_persistent_challenge_uses_existing_solver_and_caches_listing(self):
        from services import uindex_service as uindex

        self.read.evaluate.return_value = (None, True, "", "")
        self.reply.return_value = {"status": "ok", "solution": {
            "status": 200, "url": uindex.URL, "response": self.listing.replace(' class="sr-table"', ''),
        }}
        releases = await self.monitor.fetch(self.notify)
        self.assertEqual(releases[0]["link"], "magnet:?xt=test")
        self.assertEqual(await self.monitor.fetch(self.notify), releases)
        self.client.post.assert_called_once_with("/v1", json={
            "cmd": "request.get", "url": uindex.URL, "maxTimeout": 60000,
            "proxy": {"url": self.monitor.proxy},
        }, allow_redirects=False)
        self.launch.assert_not_called()
        self.track_children.assert_not_called()
        self.notify.assert_not_awaited()
        self.assertFalse(self.monitor.pending)

    async def test_local_solver_is_cleaned_up_even_on_timeout(self):
        from services import uindex_service as uindex

        self.read.evaluate.return_value = (None, True, "", "")
        self.reply.side_effect = TimeoutError()
        self.enterContext(patch.object(uindex, "_solver_ready", side_effect=[False, True]))
        self.enterContext(patch.object(Path, "is_file", return_value=True))
        await self.monitor.fetch(self.notify)
        self.launch.assert_called_once()
        self.track_children.assert_called_once()
        self.launch.return_value.__aexit__.assert_awaited_once()
        self.notify.assert_awaited_once()
        self.assertTrue(self.monitor.pending)

    async def test_invalid_solver_page_rechecks_original_browser(self):
        self.read.evaluate.side_effect = [(None, True, "", "")] * 61 + [(self.listing, False, "", "")]
        self.reply.return_value = {"status": "ok", "solution": {
            "status": 200, "response": "<title>Just a moment...</title>",
        }}
        releases = await self.monitor.fetch(self.notify)
        self.assertEqual(releases[0]["title"], "Example")
        self.reply.assert_awaited_once()
        self.notify.assert_not_awaited()
        self.assertFalse(self.monitor.pending)

    async def test_notify_once_after_full_challenge_wait_then_resume(self):
        self.read.evaluate.side_effect = lambda *a, **kw: (None, self.now >= 3, "", "")
        self.assertEqual(await self.monitor.fetch(self.notify), [])
        self.assertEqual(self.now, 33)
        self.assertTrue(self.monitor.pending)
        await self.monitor.fetch(self.notify, force=True)
        self.notify.assert_awaited_once()
        self.client.post.assert_called_once()
        self.read.evaluate.side_effect = None
        self.read.evaluate.return_value = (self.listing, False, "", "")
        self.assertEqual(len(await self.monitor.fetch(self.notify)), 1)
        self.monitor.page.goto.assert_awaited_once()
        self.assertFalse(self.monitor.pending)

    async def test_missing_table_is_not_a_challenge(self):
        self.monitor.page.goto.return_value.status = 502
        self.read.evaluate.return_value = (None, False, "Bad Gateway", "https://uindex.org/search.php")
        with self.assertRaisesRegex(RuntimeError, "Bad Gateway.*HTTP 502"):
            await self.monitor.fetch(self.notify)
        self.assertEqual(self.now, 10)
        self.notify.assert_not_awaited()
        self.session.assert_not_called()


class DailyReport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from services.eztv_tracker_service import AutomationService, EZTVTrackerService

        self.tracker = EZTVTrackerService()
        self.show = {"title": "Example", "season": 1, "category": "Series", "qualities": ["fullhd_h264"]}
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.remote = {"checked": True, "dirs": []}
        self.outputs = ["softsub", "hardsub"]
        self.enterContext(patch.object(AutomationService, "compute_server_remote_dir_for_local_path", return_value="/season"))
        self.enterContext(patch.object(self.tracker, "_inspect_remote_directory", side_effect=self.list_dir))
        self.enterContext(patch.object(self.tracker, "get_config", return_value={"required_outputs": self.outputs}))
        self.enterContext(patch.object(self.tracker, "get_shows", return_value=[self.show]))
        self.enterContext(patch.object(self.tracker, "_load_state", return_value={}))
        self.enterContext(patch.object(self.tracker, "_today_episodes_for_show", return_value=[2]))
        self.enterContext(patch.object(self.tracker, "_show_folder", return_value=self.folder))
        self.enterContext(patch.object(self.tracker, "_series_index_report_lines", return_value=[]))
        (self.folder / "FullHD").mkdir()
        (self.folder / "FullHD" / "Example.S01E02.mkv").touch()

    def list_dir(self, path):
        if path == "/season":
            return self.remote
        return {"checked": True, "files": ["Example.S01E01.mkv"]}

    async def activity_report(self, filename="Example.S01E02.mkv", **details):
        from services.daily_activity_service import DailyActivityService

        event = dict(event="quality_added", category="Series", media_title="Example",
                     file_name=filename, path=str(self.folder / "FullHD" / filename))
        event.update(details)
        with (patch.object(DailyActivityService, "_read_day", return_value=[event]),
              patch("services.daily_activity_service.series_index_lines", return_value=[]),
              patch("services.eztv_tracker_service.eztv_tracker_service", self.tracker)):
            return await DailyActivityService.build_report()

    async def test_reports_check_each_existing_raw_folder_for_this_episode(self):
        self.show["qualities"].extend(["480p", "2160p"])
        self.remote["dirs"] = ["480p-EBTV", "fullhd", "720p-HardSub"]
        (self.folder / "480p-RMTeam").mkdir()
        (self.folder / "480p-RMTeam" / "Example.S01E02.mkv").touch()
        (self.folder / "720p-A&B").mkdir()
        (self.folder / "720p-A&B" / "Example.S02E02.mkv").touch()
        (self.folder / "720p-A&B" / "Example.S01E02.srt").touch()
        (self.folder / "720p-SoftSub").mkdir()
        (self.folder / "SRT").mkdir()
        for report in (await self.tracker.build_daily_report(), await self.activity_report()):
            self.assertIn("پوشه‌های خام بدون فایل این قسمت: 480p-EBTV، 720p-A&amp;B", report)
            for name in ("FullHD", "fullhd", "480p-RMTeam", "2160p", "SRT", "تمام فایل‌های خام"):
                self.assertNotIn(name, report)
            self.assertIn("⏳ سافت‌ساب", report)
            self.assertIn("⏳ هاردساب", report)

    async def test_raw_complete_before_subtitles_and_independent_of_download_rules(self):
        self.show["qualities"].append("2160p")
        self.remote["dirs"] = ["720p-x265", "HardSub"]
        self.enterContext(patch.object(self.tracker, "_inspect_remote_directory",
            side_effect=lambda path: self.remote if path == "/season" else
            {"checked": True, "files": ["Example.S01E02.mkv"]}))
        for report in (await self.tracker.build_daily_report(), await self.activity_report()):
            self.assertIn("✅ تمام فایل‌های خام اضافه شده‌اند", report)
            self.assertIn("⏳ سافت‌ساب", report)
            self.assertIn("✅ هاردساب", report)
            self.assertNotIn("2160p", report)
        self.assertFalse((await self.tracker._episode_status(self.show, 2))["complete"])

    async def test_untracked_episode_uses_season_and_episode_number(self):
        (self.folder / "720p").mkdir()
        (self.folder / "720p" / "Example.E01.mkv").touch()
        report = await self.activity_report("Example.E02.mkv", media_title="Another", season="S01")
        self.assertIn("S01E02", report)
        self.assertIn("پوشه‌های خام بدون فایل این قسمت: 720p", report)
        self.assertNotIn("FullHD", report)

    async def test_no_raw_folders_is_not_complete(self):
        (self.folder / "FullHD").rename(self.folder / "FullHD-SoftSub")
        for report in (await self.tracker.build_daily_report(), await self.activity_report()):
            self.assertIn("پوشهٔ خامی پیدا نشد", report)
            self.assertNotIn("تمام فایل‌های خام", report)
            self.assertIn("✅ سافت‌ساب", report)

    async def test_unreadable_remote_folder_is_not_missing_or_complete(self):
        self.remote["dirs"] = ["720p"]
        self.enterContext(patch.object(self.tracker, "_inspect_remote_directory",
            side_effect=lambda path: self.remote if path == "/season" else {"checked": False}))
        for report in (await self.tracker.build_daily_report(), await self.activity_report()):
            self.assertIn("وضعیت نامشخص پوشه‌های خام: 720p", report)
            self.assertNotIn("بدون فایل", report)
            self.assertNotIn("تمام فایل‌های خام", report)

    async def test_multiple_outputs_do_not_mask_missing_subtitles(self):
        for folder in ("720p-SoftSub", "480p-SoftSub", "720p-HardSub"):
            (self.folder / folder).mkdir()
        (self.folder / "720p-SoftSub" / "Example.S01E02.mkv").touch()
        (self.folder / "720p-HardSub" / "Example.S01E02.mkv").touch()
        for report in (await self.tracker.build_daily_report(), await self.activity_report()):
            self.assertIn("✅ تمام فایل‌های خام اضافه شده‌اند", report)
            self.assertIn("⏳ سافت‌ساب (480p-SoftSub)", report)
            self.assertIn("✅ هاردساب", report)
            self.assertNotIn("بدون فایل", report)

    async def test_movie_report_still_checks_movie_folders(self):
        (self.folder / "720p").mkdir()
        report = await self.activity_report("Example.mkv", category="Movies")
        self.assertIn("کیفیت‌های باقی‌مانده: 720p", report)
        self.assertNotIn("FullHD", report)

    async def test_soft_only_report(self):
        report = await self.tracker.build_daily_report()
        self.assertIn("⏳ سافت‌ساب", report)
        self.assertNotIn("هاردساب", report)
        self.assertIn("✅ تمام فایل‌های خام اضافه شده‌اند", report)
        (self.folder / "720p-SoftSub").mkdir()
        (self.folder / "720p-SoftSub" / "Example.S01E02.mkv").touch()
        report = await self.tracker.build_daily_report()
        self.assertIn("✅ تمام فایل‌های خام اضافه شده‌اند", report)
        self.assertIn("✅ سافت‌ساب", report)
        self.assertNotIn("هاردساب", report)
        self.assertEqual(self.outputs, ["softsub", "hardsub"])

    async def test_season_hardsub_requires_current_episode(self):
        (self.folder / "SoftSub").mkdir()
        (self.folder / "SoftSub" / "Example.S01E02.mkv").touch()
        self.remote["dirs"] = ["720p-HardSub"]
        report = await self.tracker.build_daily_report()
        self.assertIn("⏳ هاردساب", report)
        self.assertIn("✅ تمام فایل‌های خام اضافه شده‌اند", report)
        self.remote["dirs"] = []
        (self.folder / "HardSub").mkdir()
        self.assertIn("⏳ هاردساب", await self.tracker.build_daily_report())
        (self.folder / "HardSub" / "Example.S01E02.mkv").touch()
        report = await self.tracker.build_daily_report()
        self.assertIn("✅ هاردساب", report)
        self.assertIn("✅ تمام فایل‌های خام اضافه شده‌اند", report)

    async def test_incomplete_server_listing_keeps_requirements(self):
        for info in ({"checked": False}, {"checked": True, "unavailable_servers": [{"id": "backup"}]}):
            self.remote = info
            status = await self.tracker._episode_status(self.show, 2)
            self.assertIn("hardsub", status["required_outputs"])
            report = await self.tracker.build_daily_report()
            self.assertNotIn("تمام فایل‌های خام", report)
            self.assertIn("⚠️", report)


class AvaMovieCaptcha(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_loaded_image(self):
        from bot.site_login import captcha_png

        image = AsyncMock()
        image.evaluate.side_effect = [None, "cG5n"]
        self.assertEqual(await captcha_png(image), b"png")
        image.screenshot.assert_not_awaited()

    async def test_retries_narrow_cross_origin_screenshot(self):
        from bot.site_login import captcha_png

        image = AsyncMock()
        image.evaluate.return_value = "screenshot"
        narrow = bytes(16) + (3).to_bytes(4, "big") + (48).to_bytes(4, "big")
        full = bytes(16) + (120).to_bytes(4, "big") + (48).to_bytes(4, "big")
        image.screenshot.side_effect = [narrow, full]
        self.assertEqual(await captcha_png(image), full)


class BotRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot(token="123456:offline-test")
        self.addAsyncCleanup(self.bot.session.close)
        self.dp = Dispatcher()
        self.dp.update.outer_middleware(app.AdminAccessMiddleware())
        app._attach_all_routers(self.dp)
        self.request = AsyncMock(return_value=True)
        self.enterContext(patch.object(self.bot.session, "make_request", self.request))

    async def feed(self, *, command=None, callback=None, user=123, markup=None):
        sender = {"id": user, "is_bot": False, "first_name": "Test"}
        message = {"message_id": 1, "date": 1700000000, "chat": {"id": user, "type": "private"},
                   "from": sender, "text": command or "menu", "reply_markup": markup}
        payload = {"message": message} if command else {"callback_query": {
            "id": "test", "from": sender, "chat_instance": "test", "message": message, "data": callback,
        }}
        self.request.reset_mock()
        update = Update.model_validate({"update_id": 1, **payload}, context={"bot": self.bot})
        await self.dp.feed_update(self.bot, update)
        return [call.args[1] for call in self.request.await_args_list]

    async def test_series_review_uses_one_pattern_and_only_matching_subtitles(self):
        mod = app.download_handlers_mod
        token = "series-offline"
        with tempfile.TemporaryDirectory() as temp, patch.object(mod, "SERIES_REVIEWS", {}), \
                patch.object(mod, "_check_and_notify_missing_local_folders", new_callable=AsyncMock) as folders, \
                patch.object(mod.CuteFTPService, "inspect_remote_dir", AsyncMock(return_value={"exists": False})), \
                patch.object(mod.AutomationService, "detect_audio_channels_tag", AsyncMock(return_value="2CH")), \
                patch.object(mod.queue_engine, "add_task", new_callable=AsyncMock) as add:
            dest = Path(temp) / "Show" / "S02" / "720p-EBTV"
            dest.mkdir(parents=True)
            files = [dest / f"Old.S02E{number}.mkv" for number in ("03", "05")]
            for video in files:
                video.touch()
            soft = dict(output_file=str(dest.parent / "720p-EBTV-SoftSub" / "old.mkv"),
                        fa_sub=str(dest / "fa.srt"), quality_folder=dest.name)
            bot = AsyncMock()
            with patch.object(mod, "_softsub_info", AsyncMock(side_effect=[soft, None])):
                await mod._prepare_series_review(bot, 123, token, files)
            bot.send_message.assert_awaited_once()
            folders.assert_awaited_once()
            await self.feed(callback=f"series:{token}:custom")
            panel = (await self.feed(command="New.{tag}.720p"))[-1]
            self.assertIn("New.S02E05.720p.mkv", panel.text)
            await self.feed(callback=f"series:{token}:upload")
            await self.feed(callback=f"series:{token}:yes")
            await self.feed(callback=f"series:{token}:apply")
            await self.feed(callback=f"series:{token}:apply")
            self.assertEqual(add.await_count, 3)
            uploads = [c for c in add.await_args_list if c.args[0] == "upload"]
            self.assertEqual([c.args[3].name for c in uploads], ["New.S02E03.720p.mkv", "New.S02E05.720p.mkv"])
            self.assertTrue(all(c.args[3].exists() and c.kwargs["batch_id"] == token for c in add.await_args_list))
            mux = next(c for c in add.await_args_list if c.args[0] == "mkvtoolnix")
            self.assertEqual(mux.args[3], uploads[0].args[3])
            self.assertIn("New.S02E03", mux.args[4].name)
            self.assertTrue(mux.args[-1])

    async def test_series_queue_collapses_before_pagination(self):
        from bot import queue_handlers as queues
        tasks = [app.queue_mod.QueueTask(str(n), "download", "video", AsyncMock(),
                                        batch_id="series-test") for n in range(8)]
        tasks.append(app.queue_mod.QueueTask("other", "upload", "single", AsyncMock()))
        with patch.object(queues.queue_engine, "get_queue_summary", return_value=tasks), \
                patch.object(queues.queue_engine, "pending_lists", {}):
            panel = (await self.feed(callback="menu:queues"))[-1]
            self.assertIsNone(panel.text)
            self.assertTrue(panel.rich_message.is_rtl)
            self.assertIn("صفحه 1 از 1", panel.rich_message.html)
            self.assertEqual(panel.rich_message.html.count("<code>series-test</code>"), 1)
            self.assertIn('data="qgroup:series-test:0"', panel.rich_message.html)
            self.assertIn("single", panel.rich_message.html)
            details = (await self.feed(callback="qgroup:series-test:0"))[-1]
            self.assertIn("صفحه 1 از 2", details.rich_message.html)
            self.assertNotIn("single", details.rich_message.html)

    async def test_subtitle_count_menu_and_queue(self):
        service = app.monitor_mod.monitor_service
        queue = app.download_handlers_mod.queue_engine
        for site, path in (("digimovie", "serie"), ("avamovie", "series")):
            root = service.get_site_url(site).rstrip("/")
            post = {"site_key": site, "url": f"{root}/{path}/demo/", "details": "فصل دوم قسمت ۱۲"}
            kb = service._build_post_kb(post)
            single = kb.inline_keyboard[1][0].callback_data
            self.assertEqual(single, f"mon:sub:{site}:2:12")
            _, picker = await self.feed(callback=kb.inline_keyboard[2][0].callback_data, markup=kb)
            choices = picker.reply_markup.inline_keyboard
            self.assertEqual(choices[0][0].url, post["url"])
            _, page = await self.feed(callback=choices[-1][0].callback_data, markup=picker.reply_markup)
            self.assertEqual(len(page.reply_markup.inline_keyboard[1]), 2)
            with patch.object(queue, "add_task", new_callable=AsyncMock) as add:
                add.return_value.task_id = "abc"
                await self.feed(callback=choices[1][1].callback_data, markup=picker.reply_markup)
                self.assertEqual(add.await_args.args[-5:], (site, post["url"], 2, 12, 3))
                await self.feed(callback=single, markup=kb)
                self.assertEqual(add.await_args.args[-1], 1)
                reply, = await self.feed(callback=single + ":13", markup=kb)
                self.assertTrue(reply.show_alert)
                self.assertEqual(add.await_count, 2)
            movie = service._build_post_kb(dict(post, url=f"{root}/movie/demo/", details=""))
            self.assertEqual(len(movie.inline_keyboard), 2)

    async def test_admin_home_and_menu(self):
        reply, = await self.feed(command="/start")
        self.assertIn("A&amp;B", reply.text)
        self.assertIn("menu:queues", str(reply.reply_markup))
        self.assertIn("eztv:page:0", str(reply.reply_markup))

    async def test_private_feed_uses_title_and_requires_destination(self):
        mod = app.download_handlers_mod
        item = {"title": "Example Movie 2160p", "link": "https://iptorrents.com/download.php/1?secret"}
        with patch.object(mod.eztv_tracker_service, "fetch_iptorrents", return_value=[item]), \
                patch.object(mod, "_enqueue_batch_downloads", return_value=["test"]) as enqueue:
            _, menu = await self.feed(callback="menu:direct_dl")
            self.assertIn("<details>", menu.rich_message.html)
            self.assertIn("ipt:feed", str(menu.reply_markup))
            page = (await self.feed(callback="ipt:feed"))[-1]
            self.assertIn(item["title"], page.text)
            self.assertNotIn("secret", str(page))
            await self.feed(callback="ipt:pick:0")
            enqueue.assert_not_awaited()
            await self.feed(callback="dlnav:select_here")
            self.assertEqual(enqueue.await_args.args[2], [item["link"]])
            self.assertTrue(enqueue.await_args.kwargs["private_torrent"])
            self.assertEqual(enqueue.await_args.kwargs["release_title"], item["title"])

    async def test_private_watch_requires_quality_destination_and_can_be_cancelled(self):
        service = app.eztv_mod.eztv_tracker_service.ipt_watch
        self.enterContext(patch.dict(os.environ, IPTORRENTS_RSS_URL="https://iptorrents.com/test"))
        _, menu = await self.feed(callback="menu:direct_dl")
        self.assertIn("ipt:watch:0", str(menu.reply_markup))
        await self.feed(callback="ipt:watch:0")
        invalid, = await self.feed(command="Example")
        self.assertIn("کیفیت", invalid.text)
        browser, = await self.feed(command="Example S01E02 FullHD")
        self.assertEqual(type(browser).__name__, "SendRichMessage")
        self.assertIn("رصد خصوصی", browser.rich_message.html)
        self.assertIn("ثبت رصد", str(browser.reply_markup))
        self.assertFalse(service.pending(123, 123))
        await self.feed(callback="dlnav:select_here")
        key, = service.pending(123, 123)
        self.assertFalse(await service.cancel(123, 124, key))
        page = (await self.feed(callback="ipt:watch:0"))[-1]
        self.assertIn("1080p", page.text)
        cancel = page.reply_markup.inline_keyboard[0][0].callback_data
        await self.feed(callback=cancel)
        self.assertFalse(service.pending(123, 123))

    async def test_series_source_selection_and_quick_edit(self):
        tracker = app.eztv_mod.eztv_tracker_service
        entries = [dict(title="Example", category="Series", season=1, next_episode=1, qualities=["2160p"])]
        with patch.object(tracker, "get_show_entries", side_effect=lambda: [dict(e) for e in entries]), \
                patch.object(tracker, "save_show_entries") as save:
            await self.feed(callback="eztv:add")
            replies = await self.feed(callback="eztv:category:Series")
            self.assertIn("eztv:source:both", str(replies[0].reply_markup))
            replies = await self.feed(callback="eztv:source:private")
            self.assertIn("فقط خصوصی", replies[0].text)
            await self.feed(callback="eztv:open:0")
            await self.feed(callback="eztv:change_source:0")
            await self.feed(callback="eztv:set_source:0:both")
            save.assert_called_once_with([{**entries[0], "torrent_source": "both"}])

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

    def remote_servers(self):
        service = app.download_handlers_mod.CuteFTPService
        servers = [service._normalize_server({
            "id": host, "host": host, "username": "test", "password": "test",
            "public_base_url": f"https://{host}.test/files/",
            "remote_base_dir": "/public_html/English/Movies",
        }, i) for i, host in enumerate(("dl15", "dl16"))]
        self.enterContext(patch.object(service, "get_servers", return_value=servers))
        return service

    async def test_remote_rename_by_url(self):
        self.remote_servers()
        url = "https://dl16.test/files/English/Movies/A.2026/SoftSub/Old%20Name.mkv?key=abc"
        with patch("services.cuteftp_worker._create_ftp_connection") as connect:
            ftp = connect.return_value
            ftp.mlsd.return_value = [("Old Name.mkv", {"type": "file"}), ("Taken.mkv", {"type": "dir"})]
            prompt, = await self.feed(command=url)
            self.assertIn("Old Name.mkv", prompt.text)
            self.assertNotIn("key=", prompt.text)
            await self.feed(command="../escape.mkv")
            connect.assert_not_called()
            conflict, = await self.feed(command="Taken")
            self.assertIn("وجود دارد", conflict.text)
            ftp.rename.assert_not_called()
            done, = await self.feed(command="New & Better")
            self.assertEqual(connect.call_args.kwargs["host"], "dl16")
            ftp.cwd.assert_called_with("/public_html/English/Movies/A.2026/SoftSub")
            ftp.rename.assert_called_once_with("Old Name.mkv", "New & Better.mkv")
            self.assertIn(url.split("Old")[0] + "New%20%26%20Better.mkv", done.text)
            self.assertEqual(ftp.quit.call_count, 2)
            self.assertEqual(await self.feed(command="ordinary text"), [])

    async def test_remote_rename_menu_cancel_and_unrelated_links(self):
        service = self.remote_servers()
        url = "https://dl15.test/files/English/Series/Show/S01/E01.mkv"
        await self.feed(callback="menu:direct_dl")
        prompt, = await self.feed(command=url)
        self.assertIn("تغییر نام", prompt.text)
        await self.feed(callback="menu:home")
        self.assertEqual(await self.feed(command="other.mkv"), [])
        for text in (url.replace("dl15.test", "dl15.test.invalid"), url + "\nhttps://other.test/a.mkv"):
            reply, = await self.feed(command=text)
            self.assertIn("lnk:purpose:", str(reply.reply_markup))
        for part in ("%2e%2e", "a%2fb", "a%0d%0ab", "a%5cb"):
            self.assertIsNone(service.resolve_public_file(url.replace("Show", part)))
        self.assertIsNone(service.resolve_public_file(url + "/"))

    async def test_psa_chat_and_download_prompt(self):
        mod = app.download_handlers_mod
        url = "https://psarips.is/goto/ABC/a+b/c=:xyz:80/a=="
        target = "http://exeygo.com/link?a=b&c=d"
        self.request.return_value = AsyncMock()
        with patch.object(mod, "resolve_psa", return_value=target) as resolve:
            for from_menu in (False, True):
                if from_menu:
                    await self.feed(callback="menu:direct_dl")
                status, result = await self.feed(command=url)
                self.assertIn("psa:cancel:", str(status.reply_markup))
                self.assertEqual(result.text, target)
                self.assertEqual(resolve.await_args.args[0], url)
                self.assertNotIn(123, mod._PSA_JOBS)
            for other in ("https://psarips.is/movie/example/", url.replace(".is/", ".is.invalid/")):
                reply, = await self.feed(command=other)
                self.assertIn("lnk:purpose:", str(reply.reply_markup))
            mixed, = await self.feed(command=url + "\nhttps://other.test/movie.mkv")
            self.assertIn("جداگانه", mixed.text)
            self.assertEqual(resolve.await_count, 2)

    async def test_psa_cancel_only_current_job(self):
        mod = app.download_handlers_mod
        url = "https://psarips.is/goto/ABC/test=="
        status = AsyncMock()
        self.request.return_value = status
        started = asyncio.Event()

        async def resolve(url, notify):
            await notify("کپچا")
            started.set()
            await asyncio.Event().wait()

        with patch.object(mod, "resolve_psa", side_effect=resolve):
            job = asyncio.create_task(self.feed(command=url))
            await asyncio.wait_for(started.wait(), 2)
            first, notice = self.request.await_args_list
            self.assertEqual(notice.args[1].text, "کپچا")
            cancel = first.args[1].reply_markup.inline_keyboard[0][0].callback_data
            await self.feed(callback="psa:cancel:old")
            duplicate, = await self.feed(command=url)
            self.assertIn("قبلی", duplicate.text)
            await self.feed(callback=cancel)
            await asyncio.wait_for(job, 2)
        self.assertIn("لغو", status.edit_text.await_args.args[0])
        self.assertNotIn(123, mod._PSA_JOBS)

    async def test_hairmova_link_from_chat_and_download_prompt(self):
        mod = app.download_handlers_mod
        url = "https://hairmova.com/short-boho-knotless-braids/?sgt=sample"
        status = AsyncMock()
        self.request.return_value = status
        results = ["aBC34", "https://get-to.link/r?a=1&b=2"]
        with patch.object(mod, "resolve_hairmova", AsyncMock(side_effect=results)) as resolve:
            for from_menu in (False, True):
                if from_menu:
                    await self.feed(callback="menu:direct_dl")
                _, result = await self.feed(command=url if from_menu else url.replace("https:", r"https\:"))
                expected = "https://get-to.link/r?a=1&amp;b=2" if from_menu else "<code>aBC34</code>"
                self.assertIn(expected, result.text)
                self.assertEqual(resolve.await_args.args[0], url)
            reply, = await self.feed(command=url.replace(".com/", ".com.example/"))
            self.assertIn("lnk:purpose:", str(reply.reply_markup))
            self.assertEqual(resolve.await_count, 2)

    async def test_hairmova_requires_proxy_and_uses_it_for_navigation(self):
        from core.proxy_manager import ProxyManager
        from services import hairmova

        url = "https://premium.hairmova.com/test/?sgt=sample"
        with patch.object(ProxyManager, "get_proxy_url", return_value=None), patch.object(hairmova, "async_playwright") as driver:
            with self.assertRaises(hairmova.HairmovaError):
                await hairmova.resolve_hairmova(url, AsyncMock())
            driver.assert_not_called()

        requests = []

        async def reject_tunnel(reader, writer):
            requests.append(await reader.readline())
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(reject_tunnel, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with patch.object(ProxyManager, "get_proxy_url", return_value=f"http://127.0.0.1:{port}"):
                with self.assertRaisesRegex(hairmova.HairmovaError, "V2Ray"):
                    await hairmova.resolve_hairmova(url, AsyncMock())
        self.assertTrue(any(line.startswith(b"CONNECT premium.hairmova.com:443 ") for line in requests))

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

    async def test_rich_queue_actions_follow_actual_position(self):
        from bot import queue_handlers as queues
        jobs = {k: app.queue_mod.QueueTask(k, "upload", "A&B <file>", AsyncMock()) for k in "abc"}
        active = app.queue_mod.QueueTask("run", "upload", "running", AsyncMock(),
                                        status="در حال اجرا", progress="25% (5/20 MB) | 2 MB/s | ETA: 00:08")
        engine = queues.queue_engine
        with patch.object(engine, "tasks", jobs), patch.object(engine, "pending_lists", {"upload": list(jobs)}), \
                patch.object(engine, "get_queue_summary", return_value=[active, *jobs.values()]):
            screen = (await self.feed(callback="menu:queues"))[-1]
            body = screen.rich_message.html
            self.assertIn("A&amp;B &lt;file&gt;", body)
            self.assertIn("25.0%", body)
            self.assertIn("00:08", body)
            self.assertIn("qcancel:run:0", body)
            self.assertNotIn("qprio:up:a:0", body)
            self.assertIn("qprio:top:b:0", body)
            self.assertNotIn("qprio:down:c:0", body)
            self.assertNotIn("qprio", str(screen.reply_markup))
            moved = (await self.feed(callback="qprio:top:b:0"))[-1]
            self.assertNotIn("qprio:up:b:0", moved.rich_message.html)
            self.assertEqual(engine.pending_lists["upload"], list("bac"))

    async def test_rich_file_browser_selection_and_pagination(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(app.cfg._data["paths"], workspace_dir=temp), \
                patch.object(app.main_handlers_mod.AutomationService, "ensure_workspace_root_categories"):
            for idx in range(16):
                (Path(temp) / f"A&B {idx:02}.mkv").touch()
            screen = (await self.feed(callback="menu:file_mgr"))[-1]
            self.assertIn("A&amp;B 00.mkv", screen.rich_message.html)
            self.assertNotIn("fitem:", str(screen.reply_markup))
            self.assertIn("fpage:1", str(screen.reply_markup))
            page = (await self.feed(callback="fpage:1"))[-1]
            self.assertIn('data="fitem:15"', page.rich_message.html)
            self.assertNotIn("A&amp;B 00.mkv", page.rich_message.html)
            selected = (await self.feed(callback="fitem:15"))[-1]
            self.assertIn("✅ A&amp;B 15.mkv", selected.rich_message.html)
            self.assertIn("fact:batch_rename", str(selected.reply_markup))
            self.assertIn("vact:extract_sub", str(selected.reply_markup))
            cleared = (await self.feed(callback="fact:clear_selection"))[-1]
            self.assertNotIn("fact:batch_delete", str(cleared.reply_markup))
            home = (await self.feed(callback="menu:home"))[-1]
            self.assertIsNone(home.rich_message)
            self.assertIn("پنل مدیریت رسانه", home.text)

    async def test_rich_monitor_keeps_site_actions_after_check(self):
        service = app.monitor_mod.monitor_service
        sites = {"psa": dict(title="A&B", enabled=True, url="https://test/?x=1&y=2"),
                 "yts": dict(title="YTS", enabled=False, url="https://test/")}
        with patch.object(service, "get_all_sites_config", return_value=sites), \
                patch.object(service, "check_all_sites_once", return_value={"psa": 3, "yts": 0}):
            screen = (await self.feed(callback="mon:check_now"))[-1]
            body = screen.rich_message.html
            self.assertIn("<table", body)
            self.assertIn('data="mon:latest:psa"', body)
            self.assertIn("A&amp;B", body)
            self.assertIn("3 پست جدید", body)
            self.assertIn("<td>—</td>", body)
            self.assertIn("mon:toggle", str(screen.reply_markup))

    async def test_rejected_rich_panel_preserves_actions_and_unchanged_edit_is_silent(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import EditMessageText
        error = TelegramBadRequest(method=EditMessageText(), message="unsupported rich message")
        self.request.side_effect = [True, error, True]
        _, rich, fallback = await self.feed(callback="menu:monitor")
        self.assertTrue(rich.rich_message.is_rtl)
        self.assertIsNone(fallback.rich_message)
        self.assertNotIn("<tg-button", fallback.text)
        self.assertIn("mon:latest:psa", str(fallback.reply_markup))
        self.assertIn("menu:home", str(fallback.reply_markup))
        self.request.side_effect = [True, TelegramBadRequest(method=rich, message="message is not modified")]
        self.assertEqual(len(await self.feed(callback="menu:monitor")), 2)


class MonitorSubtitles(unittest.IsolatedAsyncioTestCase):
    def test_episode_range_and_smallest_softsub_per_episode(self):
        from services.monitor_subtitles import select_subtitle_video, select_subtitle_videos
        for site, path in (("digimovie", "serie"), ("avamovie", "series")):
            url = f"https://example.test/{path}/demo/"
            rows = []
            for season, quality, size, episodes in (
                (2, "SoftSub", 500, [9, 6, 8, 5]), (2, "SoftSub", 300, [8]),
                (2, "HardSub", 100, [7, 8]), (1, "SoftSub", 200, [6, 7]),
            ):
                links = "".join(
                    f'<a class="partlink" href="/S{season:02}E{n:02}.{size}.mkv">دانلود</a>' for n in episodes
                )
                if site == "digimovie":
                    rows.append(f'<div class="dllinks"><div class="item_row_series">'
                                f'<div class="head_season">فصل {season}</div>'
                                f'<div class="head_left_side"><h3>{quality}</h3></div>'
                                f'<span class="size_dl">{size} MB</span><div class="parts">{links}</div></div></div>')
                else:
                    rows.append(f'<div class="dl-item"><div class="item-header"><span class="season">فصل {season}</span></div>'
                                f'<div class="dl-content"><div class="card"><div class="card-header">{quality}'
                                f'<span class="size">{size} MB</span></div>'
                                f'<div class="series-dl-links">{links}</div></div></div></div>')
            html = "".join(rows)
            videos, _ = select_subtitle_videos(site, html, url, 2, 8, 3)
            self.assertEqual(list(videos), [6, 7, 8])
            self.assertIsNone(videos[7])
            self.assertEqual(videos[6].size, 500 * 1024 ** 2)
            self.assertEqual(videos[8].size, 300 * 1024 ** 2)
            self.assertEqual(select_subtitle_video(site, html, url)[0].episode, 9)

    async def test_batch_continues_after_missing_and_failed_episodes(self):
        from services.monitor_subtitles import SubtitleVideo
        mod = app.download_handlers_mod
        videos = {n: SubtitleVideo(f"https://example.test/{n}.mkv", 100, 1, n) for n in (4, 5, 6)}
        videos[5] = None
        bot = AsyncMock()
        download = AsyncMock(side_effect=[RuntimeError("offline"), None])
        with patch.object(mod.monitor_service, "resolve_subtitle_downloads", return_value=(videos, download)), \
             patch.object(mod.DownloaderService, "find_video_files", return_value=[Path("6.mkv")]), \
             patch.object(mod.MKVService, "extract_all_subtitles", return_value=[Path("6.srt")]), \
             self.assertLogs(level="ERROR"):
            files = await mod._monitor_subtitle_job(bot, 123, "avamovie", "https://example.test/series/x", 1, 6, 3)
        self.assertEqual(files, ["6.srt"])
        self.assertEqual(download.await_count, 2)
        self.assertTrue(all(not call.args[1].exists() for call in download.await_args_list))
        self.assertIn("4، 5", bot.send_message.await_args.args[1])


class DownloadInputs(unittest.IsolatedAsyncioTestCase):
    async def test_raw_series_quality_only(self):
        from bot import download_handlers as mod

        async def download(link, folder, **kwargs):
            (folder / "Show.S01E01.mkv").write_bytes(b"video")

        with (tempfile.TemporaryDirectory() as temp,
              patch.object(mod.DownloaderService, "download", download),
              patch.object(mod.MKVService, "clean_raw_episode") as clean,
              patch.object(mod.eztv_tracker_service, "record_manual_video"),
              patch("services.daily_activity_service.DailyActivityService.record_media_file")):
            for name in ("720p-EBTV", "FullHD", "720p-EBTV-SoftSub", "720p-HardSub", "srt"):
                folder = Path(temp) / "Show" / "S01" / name
                clean.reset_mock()
                videos = await mod._smart_download_pipeline_job(
                    AsyncMock(), 123, "url", folder, defer_series_review=True,
                )
                self.assertEqual(clean.await_count, int(name in ("720p-EBTV", "FullHD")))
                self.assertEqual(videos, [folder / "Show.S01E01.mkv"])

    async def test_raw_episode_language_detection(self):
        from services.mkv_service import MKVService
        for props in ({"language": "per"}, {"language_ietf": "fa-IR"}, {"track_name": "زیرنویس فارسی"}):
            self.assertTrue(MKVService._is_persian_subtitle({"type": "subtitles", "properties": props}))
            self.assertFalse(MKVService._is_persian_subtitle({"type": "audio", "properties": props}))
        info = {"tracks": [{"type": "subtitles", "properties": {"language": "eng", "track_name": "Default"}}]}
        with patch.object(MKVService, "_inspect_tracks_with_mkvmerge", return_value=info):
            await MKVService.clean_raw_episode(Path("untouched.mkv"))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    async def test_clean_raw_episode_remux(self):
        from services.mkv_service import MKVService

        with tempfile.TemporaryDirectory() as temp:
            sub = Path(temp) / "sample.srt"
            sub.write_text("1\n00:00:00,000 --> 00:00:00,500\nTest\n")
            for ext in ("mp4", "mkv"):
                if ext == "mkv" and not shutil.which("mkvmerge"):
                    continue
                with self.subTest(ext=ext):
                    video = Path(temp) / f"episode.{ext}"
                    await asyncio.to_thread(subprocess.run, [
                        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=1",
                        "-f", "lavfi", "-i", "anullsrc=d=1", "-i", str(sub),
                        "-map", "0", "-map", "1", "-map", "2", "-map", "2",
                        "-c:s", "srt" if ext == "mkv" else "mov_text",
                        "-metadata", "title=Foo", "-metadata", "comment=Bar",
                        "-metadata:s:v", "title=Foo", "-metadata:s:a", "language=per",
                        "-metadata:s:s:0", "language=fas", "-metadata:s:s:1", "language=eng",
                        "-metadata:s:s:1", "handler_name=Other", str(video),
                    ], check=True)
                    await MKVService.clean_raw_episode(video)
                    info = await MKVService._inspect_tracks_with_ffprobe(video)
                    tags = info["container"]["properties"]["tags"]
                    self.assertFalse({"title", "comment"} & set(tags))
                    tracks = info["tracks"]
                    self.assertEqual([t["type"] for t in tracks], ["video", "audio", "subtitles"])
                    self.assertIn(tracks[1]["properties"]["language"], ("per", "fas"))
                    self.assertEqual(tracks[2]["properties"]["language"], "eng")
                    self.assertFalse(any(t["properties"]["track_name"] for t in tracks))

    async def test_movie_raw_upload_requires_no_valid_local_farsi_subtitle(self):
        mod = app.download_handlers_mod
        message = AsyncMock()
        message.chat.id = 1
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(mod.queue_engine, "add_task", new_callable=AsyncMock) as upload,
            patch.object(mod, "_send_missing_remote_folder_upload_prompt") as prompt,
            patch.object(mod, "_check_and_prompt_auto_softsub_for_new_quality") as soft,
            patch.object(mod, "_extract_and_queue_fullhd_english_subtitle"),
            patch.object(mod, "_schedule_fullhd_destination_automation") as encode,
        ):
            root = Path(temp) / "Movies" / "Film"
            subs = root / "srt" / "FA"
            subs.mkdir(parents=True)
            video = root / "Film.mkv"
            video.write_bytes(b"video")
            cue = "1\n00:00:01,000 --> 00:00:02,000\nسلام\n"
            (root / "srt" / "Film.en.srt").write_text(cue.replace("سلام", "Hello"))
            fa = subs / "Film.fa.srt"
            fa.touch()
            info = dict(vid_path=video, remote_dir="/Film", should_auto_upload=True)
            await mod._finalize_post_dl_rename_and_upload(message, info, video.name)
            upload.assert_awaited_once()
            upload.reset_mock()
            soft.reset_mock()

            fa.write_text(cue, encoding="utf-8")
            self.assertFalse(mod._skip_raw_movie_upload(video, True, root))
            self.assertFalse(mod._skip_raw_movie_upload(root / "SoftSub" / video.name, False, root))
            for missing in (False, True):
                info["ask_fullhd_e01"] = missing
                await mod._finalize_post_dl_rename_and_upload(message, info, video.name)
            await mod._process_selected_fullhd_source(message.bot, 1, video, root, False, "")
            encode.assert_awaited_once()
            upload.assert_not_awaited()
            prompt.assert_not_awaited()
            self.assertEqual(soft.await_count, 3)
            self.assertTrue(video.is_file())

    async def test_series_workers_collect_new_episodes_once_and_skip_duplicates(self):
        mod = app.download_handlers_mod
        queue = app.queue_mod.QueueManager()
        bot = AsyncMock()

        async def download(link, folder, **kwargs):
            (folder / link).write_bytes(b"episode")

        with tempfile.TemporaryDirectory() as temp, patch.object(mod, "queue_engine", queue), \
                patch.object(mod.DownloaderService, "download", download), \
                patch.object(mod.MKVService, "_inspect_tracks_with_mkvmerge", return_value={"tracks": []}), \
                patch.object(mod.eztv_tracker_service, "record_manual_video"), \
                patch.object(mod, "_prepare_series_review", new_callable=AsyncMock) as review, \
                patch.object(mod, "_send_standard_name_confirmation_prompt", new_callable=AsyncMock) as single:
            dest = Path(temp) / "Show" / "S01" / "720p-EBTV"
            dest.mkdir(parents=True)
            targets = ["A.S01E01.mkv", "A.S01E02.mkv", "A.S01E03.mkv"]
            (dest / targets[1]).write_bytes(b"episode")
            try:
                ids = await mod._enqueue_batch_downloads(bot, 123, targets, dest)
                async with asyncio.timeout(5):
                    while not review.await_count:
                        await asyncio.sleep(.02)
                token = queue.tasks[ids[0]].batch_id
                self.assertTrue(token.startswith("series-"))
                self.assertTrue(all(queue.tasks[tid].batch_id == token for tid in ids))
                review.assert_awaited_once()
                self.assertEqual(review.await_args.args[3], [dest / targets[0], dest / targets[2]])
                single.assert_not_awaited()
            finally:
                for worker in queue._workers:
                    worker.cancel()
                await asyncio.gather(*queue._workers, return_exceptions=True)

    async def test_single_torrent_with_multiple_episodes_gets_one_review(self):
        mod = app.download_handlers_mod

        async def download(link, folder, **kwargs):
            for n in (1, 2):
                (folder / f"Test.S01E0{n}.mkv").touch()

        with tempfile.TemporaryDirectory() as temp, patch.object(mod.DownloaderService, "download", download), \
                patch.object(mod.eztv_tracker_service, "record_manual_video"), \
                patch.object(mod, "_prepare_series_review", new_callable=AsyncMock) as review:
            videos = await mod._smart_download_pipeline_job(AsyncMock(), 123, "magnet:test", Path(temp) / "S01")
            self.assertEqual(len(videos), 2)
            review.assert_awaited_once()
            self.assertEqual(review.await_args.args[3], videos)

    async def test_new_quality_preserves_download_name_through_upload_confirmation(self):
        from bot import download_handlers as downloads

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(downloads, "AutomationService") as service, \
                patch.object(downloads, "PENDING_POST_DL_ITEMS", {}) as pending, \
                patch.object(downloads.queue_engine, "add_task", new_callable=AsyncMock) as enqueue:
            from services.automation_service import AutomationService
            service.build_softsub_filename = AutomationService.build_softsub_filename
            service.analyze_and_build_plan = AsyncMock()
            folder = Path(temp) / "Wildwood.2026"
            folder.mkdir()
            stem = "Wildwood.2026.2160p.HDR10Plus.DV.WEBRip.6CH.x265.4K.PSA"
            video = folder / f"{stem}.EBTV.mkv"
            video.touch()
            subtitle = folder / "fa.srt"
            subtitle.touch()
            service.match_subtitles_to_episodes.return_value = {"MOVIE": subtitle}
            service.find_existing_english_sidecar.return_value = None
            bot = AsyncMock()
            await downloads._check_and_prompt_auto_softsub_for_new_quality(bot, 123, video, False, folder, "")
            expected = folder / "SoftSub" / f"{stem}.SoftSub.EBTV.mkv"
            self.assertIn(f"SoftSub/{expected.name}", bot.send_message.await_args.kwargs["text"])
            token, = pending
            await downloads.cb_pdl_new_quality_softsub_accept(AsyncMock(data=f"pdl:softyes:{token}"))
            self.assertEqual(enqueue.await_args.args[4], expected.resolve())
            self.assertIs(enqueue.await_args.args[-1], True)

    def test_preserve_softsub_name_keeps_tag_order_and_avoids_duplicate_suffix(self):
        from services.automation_service import AutomationService

        stem = "Show.S01E02.WEBRip.720p.Custom-Group"
        for suffix in ("", ".ebtv", ".SoftSub.EBTV"):
            with self.subTest(suffix=suffix):
                video = Path(f"{stem}{suffix}.mp4")
                self.assertEqual(AutomationService.build_softsub_filename(video, preserve_name=True),
                                 f"{stem}.SoftSub.EBTV.mp4")

    async def test_suggested_download_source_tags(self):
        from services.automation_service import AutomationService

        with patch.object(AutomationService, "detect_audio_channels_tag", return_value="2CH"):
            for source, expected in (("WebRip", "WEB-DL"), ("BluRip", "BluRay"),
                                     ("WEB-RIP", "WEB-DL"), ("blu_rip", "BluRay"), ("HDTV", "HDTV")):
                with self.subTest(source=source):
                    movie = await AutomationService.build_standard_raw_filename_for_folder(
                        Path(f"Film.{source}.720p.mkv"), "720p", "Film", is_series=False, movie_quality="720p",
                    )
                    self.assertEqual(movie, f"Film.720p.{expected}.EBTV.mkv")
                    episode = await AutomationService.build_standard_raw_filename_for_folder(
                        Path(f"Show.S01E02.720p.{source}.mkv"), f"720p-{source}", "Show",
                    )
                    self.assertEqual(episode, f"Show.S01E02.720p.{expected}.EBTV.mkv")

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    async def test_transfer_waits_for_open_video_without_copying(self):
        from bot.download_handlers import _publish_staged_video
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "episode.mkv"
            target = Path(temp) / "final.mkv"
            source.write_bytes(b"complete")
            with source.open("rb") as lock:
                async def release(delay):
                    self.assertFalse(target.exists())
                    lock.close()

                with patch("asyncio.sleep", side_effect=release) as sleep:
                    await _publish_staged_video(source, target)
                sleep.assert_awaited_once()
            self.assertFalse(source.exists())
            self.assertEqual(target.read_bytes(), b"complete")

    async def test_locked_rss_video_is_preserved_after_retries(self):
        from bot import download_handlers as downloads
        staged = []

        async def download(link, folder, **kwargs):
            video = folder / "release" / "Strike.S07E01.1080p.mkv"
            video.parent.mkdir()
            video.write_bytes(b"complete")
            (video.parent / "screen0001.jpg").touch()
            staged.append(video)

        locked = PermissionError("locked")
        locked.winerror = 32
        with (tempfile.TemporaryDirectory() as temp,
              patch.object(downloads.DownloaderService, "download", download),
              patch.object(Path, "rename", side_effect=locked),
              patch("asyncio.sleep") as sleep,
              patch.object(downloads, "set_download_file_name") as set_name):
            with self.assertRaisesRegex(RuntimeError, "دانلود کامل شد") as error:
                await downloads._smart_download_pipeline_job(
                    AsyncMock(), 123, "magnet:test", Path(temp),
                    automated_background=True, expected_episode_tag="S07E01",
                )
            self.assertEqual(sleep.await_count, 6)
            self.assertIn(str(staged[0].parents[1]), str(error.exception))
            self.assertEqual(staged[0].read_bytes(), b"complete")
            set_name.assert_called_with(staged[0].name)
            self.assertFalse(list(Path(temp).iterdir()))

    async def test_cross_volume_transfer_publishes_only_complete_copy(self):
        from bot.download_handlers import _publish_staged_video
        rename = Path.rename
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "episode.mkv"
            target = Path(temp) / "final.mkv"
            source.write_bytes(b"complete")

            def cross_volume(path, dest):
                if path == source:
                    raise OSError(errno.EXDEV, "different volumes")
                self.assertEqual(path.suffix, ".part")
                self.assertEqual(path.read_bytes(), b"complete")
                return rename(path, dest)

            with patch.object(Path, "rename", cross_volume):
                await _publish_staged_video(source, target)
            self.assertEqual(target.read_bytes(), b"complete")
            self.assertFalse(list(Path(temp).glob("*.part")))

    def test_pasted_edge_markdown_keeps_one_signed_url(self):
        from bot.download_handlers import _extract_batch_links

        url = "https://edge01.fetchio.cc/f/opaque_token?sig=abc&v=2&sig2=xyz"
        label = url.replace("_", r"\_")
        target = url.replace("&", r"\&")
        self.assertEqual(_extract_batch_links(f"[{label}]({target})\n{url}"), [url])

    async def test_filekeeper_and_edge_stream_through_socks5(self):
        from core.proxy_manager import ProxyManager
        from services.downloader_service import DownloaderService

        requests = []

        async def serve_video(reader, writer):
            # Accept a SOCKS5 tunnel and serve the file without contacting the site.
            await reader.readexactly(3)
            writer.write(b"\x05\x00")
            header = await reader.readexactly(5)
            host = await reader.readexactly(header[4])
            port = int.from_bytes(await reader.readexactly(2), "big")
            writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50")
            requests.append((host, port, await reader.readuntil(b"\r\n\r\n")))
            writer.write(b"HTTP/1.1 200 OK\r\n")
            if host == b"edge01.fetchio.cc":
                writer.write(b'Content-Disposition: attachment; filename="../Show.S01E02.mp4"\r\n')
            writer.write(b"Content-Length: 5\r\nConnection: close\r\n\r\nvideo")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(serve_video, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with (tempfile.TemporaryDirectory() as temp,
                  patch.object(ProxyManager, "get_proxy_url", return_value=f"socks5://127.0.0.1:{port}"),
                  patch.object(DownloaderService, "_download_aria2") as aria):
                url = "http://FS2.filekeeper.net:8443/d/token/Show[Group].mkv?key=abc"
                await DownloaderService.download(url, Path(temp))
                self.assertEqual((Path(temp) / "Show[Group].mkv").read_bytes(), b"video")
                path = "/f/" + "a_b-" * 200 + "?sig=abc&v=2&sig2=xyz"
                await DownloaderService.download("http://EDGE01.fetchio.cc" + path, Path(temp))
                self.assertEqual((Path(temp) / "Show.S01E02.mp4").read_bytes(), b"video")
                await DownloaderService.download("http://edge02.fetchio.cc" + path, Path(temp))
                fallback, = Path(temp).glob("download_*.mkv")
                self.assertEqual(fallback.read_bytes(), b"video")
                aria.assert_not_awaited()
        self.assertEqual(requests[0][:2], (b"fs2.filekeeper.net", 8443))
        self.assertIn(b"?key=abc HTTP/", requests[0][2])
        self.assertEqual(requests[1][:2], (b"edge01.fetchio.cc", 80))
        self.assertIn(f"GET {path} HTTP/".encode(), requests[1][2])

    async def test_filekeeper_and_edge_proxy_failure_never_retries_directly(self):
        from aiohttp_socks import ProxyError
        from core.proxy_manager import ProxyManager
        from services.downloader_service import DownloaderService

        tunnels = []

        async def reject_tunnel(reader, writer):
            tunnels.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_server(reject_tunnel, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with (tempfile.TemporaryDirectory() as temp,
                  patch.object(ProxyManager, "get_proxy_url", return_value=f"http://127.0.0.1:{port}"),
                  patch.object(DownloaderService, "_download_aria2") as aria):
                for host in ("fs2.filekeeper.net:8443", "edge01.fetchio.cc"):
                    with self.assertRaises(ProxyError):
                        await DownloaderService.download(f"https://{host}/d/token/Show.mkv", Path(temp))
                aria.assert_not_awaited()
        self.assertTrue(tunnels[0].startswith(b"CONNECT fs2.filekeeper.net:8443 "))
        self.assertTrue(tunnels[1].startswith(b"CONNECT edge01.fetchio.cc:443 "))

    async def test_required_proxy_matches_only_filekeeper_and_edge_hosts(self):
        from core.proxy_manager import ProxyManager
        from services.downloader_service import DownloaderService

        with (tempfile.TemporaryDirectory() as temp,
              patch.object(ProxyManager, "get_proxy_url", return_value=None),
              patch("aiohttp.ClientSession") as session,
              patch.object(DownloaderService, "_download_aria2") as aria):
            for host in ("filekeeper.net", "fs2.filekeeper.net:8443", "edge01.fetchio.cc", "EDGE-cdn.example:8443"):
                with self.assertRaisesRegex(RuntimeError, "پروکسی"):
                    await DownloaderService.download(f"https://{host}/d/token/Show.mkv", Path(temp))
            session.assert_not_called()
            aria.assert_not_awaited()
            for host in ("notfilekeeper.net", "filekeeper.net.example", "cdn.edge01.fetchio.cc", "edge@cdn.example"):
                url = f"https://{host}/edge01/Show.mkv?site=filekeeper.net&cdn=edge01.fetchio.cc"
                await DownloaderService.download(url, Path(temp))
                aria.assert_awaited_with(url, Path(temp), None)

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


class PrivateTorrents(unittest.IsolatedAsyncioTestCase):
    link = "https://iptorrents.com/download.php/12?passkey=secret"
    title = "Example.S01E02.1080p.WEB.H264"

    def setUp(self):
        from services.eztv_tracker_service import EZTVTrackerService
        self.tracker = EZTVTrackerService()
        self.show = dict(title="Example", season=1, next_episode=2, category="Series", qualities=["fullhd_h264"])
        self.release = dict(id="ipt:test", source="IPTorrents", title=self.title, link=self.link)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, IPTORRENTS_RSS_URL="https://iptorrents.com/t.rss?token=secret"))

    def test_private_watch_title_year_episode_and_resolution(self):
        from services.ipt_watch import matches_watch, parse_watch_query

        for invalid in ("", "Movie", "FullHD", "S01E02 720p", "Movie 4K 1080p", "A 720p\nB 720p"):
            with self.assertRaises(ValueError):
                parse_watch_query(invalid)
        for query, release in (
            ("Example Movie 4K", "Example.Movie.2026.2160p.BluRay"),
            ("Example Movie (2026) 2160p", "Example Movie 2026 UHD WEB"),
            ("EXAMPLE full hd", "Example.S01E02.1080p.HEVC"),
            ("Example S1E2 fullhd", "Example.2024.1x02.The.Episode.FHD.WEB"),
            ("Example 720p", "Example_S01_COMPLETE_720p"),
        ):
            self.assertTrue(matches_watch(*parse_watch_query(query), release), release)
        for query, release in (
            ("Example Movie 2160p", "Example.Movie.2026.1080p.UHD.BluRay"),
            ("Example Movie 2025 2160p", "Example.Movie.2026.2160p"),
            ("Example 2160p", "Example.Movie.2026.2160p"),
            ("Example FullHD", "Another.Example.S01E02.1080p"),
            ("Example FullHD", "Example.UK.S01E02.1080p"),
            ("Example S01E02 1080p", "Example.S01E03.1080p"),
            ("Example S01E02 1080p", "Example.S01E02-E03.1080p"),
            ("Example S01E02 1080p", "Example.S01E02.2160p"),
        ):
            self.assertFalse(matches_watch(*parse_watch_query(query), release), release)

    async def test_private_watch_resumes_and_prioritizes_first_match_once(self):
        from services.ipt_watch import IPTWatchService, parse_watch_query
        from core.queue_manager import queue_engine

        self.enterContext(patch.dict(app.cfg.data["paths"], data_dir=str(self.root)))
        bot = AsyncMock()
        fetch = AsyncMock(return_value=[])
        service = self.tracker.ipt_watch
        await service.poll_once(bot, fetch)
        fetch.assert_not_awaited()
        dest = self.root / "Example"
        self.assertTrue(await service.add(123, 123, *parse_watch_query("Example FULLHD"), dest))
        self.assertFalse(await service.add(123, 123, *parse_watch_query("example 1080p"), dest))
        await service.poll_once(bot, fetch)
        self.assertEqual(len(service.pending(123, 123)), 1)
        service = IPTWatchService()
        fetch.return_value = [dict(self.release, link="https://example.test/a.torrent"),
                              dict(self.release, title="Example.2160p"), self.release, self.release]
        with patch.object(queue_engine, "start_workers"), patch.object(queue_engine, "tasks", {}), \
                patch.dict(queue_engine.pending_lists, download=["earlier"]):
            await asyncio.gather(service.poll_once(bot, fetch), service.poll_once(bot, fetch))
            await service.poll_once(bot, fetch)
            task, = queue_engine.tasks.values()
            self.assertEqual(task.args[-2:], (self.link, dest))
            self.assertEqual(queue_engine.pending_lists["download"], [task.task_id, "earlier"])
            self.assertTrue(task.kwargs["private_torrent"])
            self.assertEqual(task.download_name, self.title)
        self.assertFalse(service.pending(123, 123))
        bot.send_message.assert_awaited_once()
        self.assertNotIn("secret", str(bot.send_message.await_args) + service.path.read_text())

    async def test_private_watch_wakes_on_add_and_honors_cancel_during_fetch(self):
        self.enterContext(patch.dict(app.cfg.data["paths"], data_dir=str(self.root)))
        service = self.tracker.ipt_watch
        received, resume = asyncio.Event(), asyncio.Event()

        async def fetch():
            received.set()
            await resume.wait()
            return [self.release]

        with patch("bot.download_handlers._enqueue_batch_downloads") as enqueue:
            service.start(AsyncMock(), fetch)
            self.addAsyncCleanup(service.stop)
            await asyncio.sleep(0)
            self.assertFalse(received.is_set())
            await service.add(123, 123, "example", "1080p", self.root)
            await asyncio.wait_for(received.wait(), 2)
            key, = service.pending(123, 123)
            self.assertTrue(await service.cancel(123, 123, key))
            resume.set()
            await asyncio.sleep(0)
            await service.stop()
            enqueue.assert_not_awaited()

    async def test_nyaa_requires_proxy_for_both_feeds(self):
        config = {"nyaa_feed_url": "https://primary.test", "nyaa_fallback_feed_url": "https://backup.test"}
        with patch.object(self.tracker, "get_config", return_value=config), \
                patch("core.proxy_manager.ProxyManager.get_aiohttp_connector") as connector, \
                patch("aiohttp.ClientSession") as session:
            connector.return_value = None
            with self.assertRaisesRegex(RuntimeError, "Nyaa"):
                await self.tracker._fetch_feed("Anime")
            session.assert_not_called()
            proxies = [object(), object()]
            connector.side_effect = proxies
            session.side_effect = asyncio.TimeoutError
            with self.assertRaises(asyncio.TimeoutError):
                await self.tracker._fetch_feed("Anime")
            self.assertEqual([call.kwargs["connector"] for call in session.call_args_list], proxies)
            with self.assertRaises(asyncio.TimeoutError):
                await self.tracker._fetch_feed("Series")
            self.assertIsNone(session.call_args.kwargs["connector"])

    async def test_private_feed_rejects_detail_pages_and_hides_credentials(self):
        tracker = self.tracker
        items = tracker._parse_feed(f"""<rss><channel>
            <item><title>{self.title}</title><guid>{self.link}</guid><link>{self.link}</link></item>
            <item><title>Movie 2160p</title><enclosure url="https://iptorrents.com/download.php/34/movie.torrent?a"/></item>
            <item><title>Info</title><link>https://iptorrents.com/details.php?id=1</link></item>
            <item><title>Other</title><link>https://example.test/a.torrent</link></item>
        </channel></rss>""")
        with patch.object(tracker, "_fetch_feed_url", return_value=items):
            releases = await tracker.fetch_iptorrents()
        self.assertEqual(len(releases), 2)
        self.assertNotIn("secret", releases[0]["id"])
        self.assertEqual(releases[0]["source"], "IPTorrents")
        with patch.object(tracker, "_fetch_feed_url", side_effect=RuntimeError("secret")):
            with self.assertRaises(RuntimeError) as failure:
                await tracker.fetch_iptorrents()
            self.assertNotIn("secret", str(failure.exception))

    async def test_strict_source_title_episode_and_quality_matching(self):
        match = self.tracker._show_releases
        private = dict(self.show, torrent_source="private")
        public = dict(id="other", title=self.title, link="magnet:?xt=test")
        self.assertFalse(match(self.show, [self.release], 2))
        self.assertFalse(match(private, [public], 2))
        self.assertFalse(match(private, [dict(self.release, seeders=0)], 2))
        for title in ("Example.2026.1080p.H264", "Example.S01E02-E03.1080p.H264",
                      "Example.S02E02.1080p.H264", "Example.S01E01.1080p.H264",
                      "Example.S01E02.1080p.HEVC", "Example.UK.S01E02.1080p.H264"):
            self.assertFalse(match(private, [dict(self.release, title=title)], 2), title)
        self.assertEqual(match(private, [self.release], 2)[0][2:], (2, ["fullhd_h264"]))
        both = match(dict(self.show, torrent_source="both"), [self.release, public], 2)
        self.assertEqual(both[0][1], public)

    async def test_poll_only_requests_private_feed_on_opt_in_and_deduplicates(self):
        from services.eztv_tracker_service import queue_engine
        t = self.tracker
        state = {}
        self.enterContext(patch.object(t, "get_show_entries", return_value=[self.show]))
        for method, result in (
            ("_load_state", state), ("_save_state", None), ("_sync_server_progress", None),
            ("_episode_status", {"complete": False}), ("_prepare_season", self.root),
            ("_resolve_quality_folder", self.root), ("_episode_folder_presence", ([], [], True)),
        ):
            self.enterContext(patch.object(t, method, return_value=result))
        feed = self.enterContext(patch.object(t, "fetch_iptorrents", return_value=[self.release, self.release]))
        self.enterContext(patch.object(t.uindex, "fetch", return_value=[]))
        public = self.enterContext(patch.object(t, "_fetch_feed", return_value=[]))
        queue = self.enterContext(patch.object(queue_engine, "add_task", return_value=MagicMock(task_id="test")))
        await t.poll_once(None, False)
        feed.assert_not_awaited()
        queue.assert_not_awaited()
        self.show["torrent_source"] = "private"
        result = await t.poll_once(None, False)
        self.assertEqual(len(result["queued"]), 1)
        feed.assert_awaited_once()
        public.assert_awaited_once()
        queue.assert_awaited_once()
        self.assertIn(self.link, queue.await_args.args)
        self.assertTrue(queue.await_args.kwargs["private_torrent"])
        self.assertNotIn("secret", str(state))

    async def test_private_webui_keeps_seed_and_processing_changes_only_copy(self):
        from bot import download_handlers as mod
        session = AsyncMock()
        response = AsyncMock(status=200)
        response.text.return_value = "Ok."
        session.get.return_value = response
        seed = None

        async def post(url, data):
            nonlocal seed
            if url.endswith("/add"):
                fields = {field[0]["name"]: field[2] for field in data._fields}
                self.assertEqual(fields["ratioLimit"], "-1")
                seed = Path(fields["savepath"]) / "Example.S01E02.mkv"
                seed.write_bytes(b"original")
                response.json.return_value = [{"hash": "a" * 40, "progress": 1, "save_path": str(seed.parent)}]
            return response

        response.json.return_value = []
        session.post.side_effect = post

        async def clean(path, callback):
            path.write_bytes(b"processed")

        dest = self.root / "Example" / "S01" / "FullHD"
        with patch("aiohttp.ClientSession") as client, patch.object(mod.MKVService, "clean_raw_episode", clean), \
                patch.object(mod.eztv_tracker_service, "record_manual_video"):
            client.return_value.__aenter__.return_value = session
            videos = await mod._smart_download_pipeline_job(AsyncMock(), 123, self.link, dest, defer_series_review=True)
        self.assertEqual([x.args[0].rsplit("/", 1)[-1] for x in session.post.await_args_list], ["login", "add"])
        self.assertEqual(seed.read_bytes(), b"original")
        self.assertEqual(videos[0].read_bytes(), b"processed")
        self.assertEqual(videos[0].parent, dest)

    async def test_cancellation_during_copy_preserves_seed_and_cleans_staging(self):
        import threading
        from bot import download_handlers as mod
        copying, finish = threading.Event(), threading.Event()
        original = shutil.copytree
        paths = []

        async def submit(target, folder, progress, **kwargs):
            (folder / "test.mkv").write_bytes(b"seed")

        def copy(source, dest, **kwargs):
            paths.extend([source, dest])
            copying.set()
            finish.wait(5)
            return original(source, dest, **kwargs)

        with patch.object(mod.DownloaderService, "_download_qbt_webui_api", submit), \
                patch.object(shutil, "copytree", copy):
            task = asyncio.create_task(mod._smart_download_pipeline_job(AsyncMock(), 123, self.link, self.root))
            self.assertTrue(await asyncio.to_thread(copying.wait, 3))
            task.cancel()
            await asyncio.sleep(0)
            finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        seed, staging = paths
        self.assertEqual((seed / "test.mkv").read_bytes(), b"seed")
        self.assertFalse(staging.exists())

    async def test_private_webui_no_content(self):
        from services.downloader_service import DownloaderService
        session = AsyncMock()
        session.post.return_value.status = 204
        session.get.return_value.status = 200
        session.get.return_value.json.side_effect = [
            [], [{"hash": "a" * 40, "progress": 1, "save_path": str(self.root.resolve())}],
        ]
        with patch("aiohttp.ClientSession") as client:
            client.return_value.__aenter__.return_value = session
            result = await DownloaderService._download_qbt_webui_api(
                self.link, self.root, keep_seeding=True)
        self.assertEqual(result, self.root)
        self.assertEqual(session.post.await_count, 2)
        session.post.return_value.text.assert_not_awaited()

    async def test_private_webui_reports_safe_failure_stage(self):
        from services.downloader_service import DownloaderService
        session = AsyncMock()
        ok = AsyncMock(status=200)
        ok.text.return_value = "Ok."
        ok.json.return_value = []
        rejected = AsyncMock(status=200)
        rejected.text.return_value = "Fails."
        with patch("aiohttp.ClientSession") as client:
            client.return_value.__aenter__.return_value = session
            for posts, reads, expected in [
                ([rejected], [], "rejected login.*200"),
                ([ok, rejected], [ok], "rejected add.*200"),
                ([ok, ok], [ok, AsyncMock(status=403)], "info HTTP 403"),
            ]:
                session.post.side_effect = posts
                session.get.side_effect = reads
                with self.assertRaisesRegex(RuntimeError, expected) as failure:
                    await DownloaderService.download(self.link, self.root, private_torrent=True)
                self.assertNotIn(self.link, str(failure.exception))

    async def test_private_file_never_falls_back_to_nonseeding_client(self):
        from services.downloader_service import DownloaderService as service
        torrent = self.root / "file.torrent"
        torrent.write_bytes(b"d4:infod7:privatei1eee")
        with patch.object(service, "_download_qbt_webui_api", side_effect=RuntimeError("secret")), \
                patch.object(service, "_download_qbt_cli") as cli, patch.object(service, "_download_aria2") as aria:
            with self.assertRaises(RuntimeError) as failure:
                await service.download(str(torrent), self.root)
            self.assertNotIn("secret", str(failure.exception))
            cli.assert_not_awaited()
            aria.assert_not_awaited()


class TorrentCancellation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dest = Path(temp.name).resolve()
        self.old = {"hash": "a" * 40, "save_path": str(self.dest)}
        self.other = {"hash": "b" * 40, "save_path": str(self.dest / "other")}
        self.mine = {"hash": "c" * 40, "save_path": str(self.dest), "progress": .3}

    async def test_cancel_webui_during_add_only_removes_new_torrent(self):
        from services.downloader_service import DownloaderService

        adding = asyncio.Event()
        session = AsyncMock()
        response = AsyncMock(status=200)
        response.text.return_value = "Ok."
        response.json.side_effect = [[self.old], [self.old, self.other], [self.old, self.other, self.mine]]
        session.get.return_value = response
        deleted = []

        async def post(url, data):
            if url.endswith("/add"):
                fields = {field[0]["name"]: field[2] for field in data._fields}
                self.assertEqual(fields["sequentialDownload"], "true")
                self.assertEqual(fields["firstLastPiecePrio"], "true")
                adding.set()
                await asyncio.Event().wait()
            elif url.endswith("/delete"):
                deleted.append(data)
            return response

        session.post.side_effect = post
        with patch("aiohttp.ClientSession") as client:
            client.return_value.__aenter__.return_value = session
            task = asyncio.create_task(DownloaderService._download_qbt_webui_api("magnet:?xt=test", self.dest))
            await asyncio.wait_for(adding.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        self.assertEqual(deleted, [{"hashes": self.mine["hash"], "deleteFiles": "true"}])

    async def test_cli_cancel_and_success_use_different_delete_flags(self):
        import json
        from services.downloader_service import DownloaderService

        torrent = self.dest / "video.torrent"
        torrent.touch()
        for cancel in (True, False):
            self.mine["progress"] = .3 if cancel else 1
            proc = MagicMock(returncode=0)
            proc.communicate = AsyncMock(side_effect=[
                (b"[]", b""), (b"", b""), (json.dumps([self.mine]).encode(), b""), (b"", b""),
            ])
            ready = asyncio.Event()
            with patch("services.downloader_service.managed_process") as launch:
                launch.return_value.__aenter__.return_value = proc
                task = asyncio.create_task(DownloaderService._download_qbt_cli(
                    "qbt", str(torrent), self.dest, lambda _: ready.set()
                ))
                await asyncio.wait_for(ready.wait(), 2)
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 2)
                else:
                    self.assertEqual(await task, self.dest)
                add = launch.call_args_list[1].args
                self.assertIn("--sequential", add)
                self.assertIn("--first-last-prio", add)
                delete = launch.call_args.args
                self.assertEqual(delete[2:4], ("delete", self.mine["hash"]))
                self.assertEqual("--with-files" in delete, cancel)


class ProcessCancellation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.queue = app.queue_mod.QueueManager()
        self.spawn = asyncio.create_subprocess_exec
        self.proc = None

    async def asyncTearDown(self):
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        for worker in self.queue._workers:
            worker.cancel()
        await asyncio.gather(*self.queue._workers, return_exceptions=True)

    async def launch_writer(self, *cmd, **kwargs):
        # A real process holds the partial file open and then stops reporting progress.
        if "--output" in cmd:
            self.partial = Path(cmd[cmd.index("--output") + 1])
        else:
            self.partial = Path(cmd[1].removeprefix("--dir=")) / "video.mkv.aria2"
        script = (
            "import sys, time\n"
            "f = open(sys.argv[1], 'wb')\n"
            "print('Encoding: 17%', flush=True)\n"
            "time.sleep(60)"
        )
        self.proc = await self.spawn(sys.executable, "-c", script, str(self.partial), **kwargs)
        return self.proc

    async def cancel_writer(self, kind, func, *args, **kwargs):
        with patch("asyncio.create_subprocess_exec", self.launch_writer):
            job = await self.queue.add_task(kind, kind, func, *args, notify_completion=False, **kwargs)
            async with asyncio.timeout(5):
                while "17%" not in job.progress and not job.is_finished:
                    await asyncio.sleep(.01)
            self.assertFalse(job.is_finished, job.error)
            self.assertTrue(self.partial.exists())
            running = job.running_asyncio_task
            self.assertTrue(self.queue.cancel_task(job.task_id))
            self.queue.remove_task(job.task_id)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, 3)
            self.assertIsNotNone(self.proc.returncode)
            self.assertFalse(self.partial.exists())

    async def test_cancel_aria2_removes_private_staging_without_http_retry(self):
        from bot.download_handlers import _smart_download_pipeline_job
        from services.downloader_service import DownloaderService

        with patch.object(DownloaderService, "_resolve_binary", return_value="aria2c"), \
                patch.object(DownloaderService, "_download_http_direct") as fallback:
            await self.cancel_writer("download", _smart_download_pipeline_job,
                                     None, 123, "https://example.invalid/video.mkv", self.root)
            fallback.assert_not_awaited()
            self.assertFalse(self.partial.parent.exists())

    async def test_cancel_handbrake_preserves_previous_output(self):
        from services.handbrake_service import HandBrakeService, MKVService

        video, sub, preset, output = [self.root / name for name in
                                      ("in.mkv", "in.srt", "preset.json", "out.mp4")]
        video.write_bytes(b"input")
        sub.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf8")
        preset.write_text("{}")
        output.write_bytes(b"previous")
        with patch.object(MKVService, "merge_softsub"), \
                patch.object(MKVService, "list_subtitle_tracks", return_value=[{"codec": "SRT"}]), \
                patch.object(HandBrakeService, "_build_all_audio_cli_flags", return_value=[]):
            await self.cancel_writer("handbrake", HandBrakeService.encode_hardsub,
                                     video, sub, output, str(preset), "test", sync_mode="reviewed")
        self.assertEqual(output.read_bytes(), b"previous")
        self.assertFalse(list(self.root.glob("_temp_*")))

    async def test_cancel_during_spawn(self):
        from services.process_utils import managed_process

        started, release = asyncio.Event(), asyncio.Event()

        async def delayed_spawn(*cmd):
            self.proc = await self.spawn(*cmd)
            started.set()
            await release.wait()
            return self.proc

        async def run():
            async with managed_process(sys.executable, "-c", "import time; time.sleep(60)"):
                self.fail("Cancelled job entered the process body")

        with patch("asyncio.create_subprocess_exec", delayed_spawn):
            task = asyncio.create_task(run())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        self.assertIsNotNone(self.proc.returncode)


class QueueLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_download_runtimes_for_all_files(self):
        from core.queue_manager import QueueManager
        from services.mkv_service import MKVService

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = [root / f"part{i}.mkv" for i in range(7)] + [root / "last.mp4"]
        for path in files:
            path.touch()
        manager = MagicMock(QUEUE_LABELS=QueueManager.QUEUE_LABELS)
        manager._notify_admins = AsyncMock()
        task = MagicMock(batch_id=None, args=[], queue_type="download")

        def metadata(value):
            return {"container": {"properties": {"duration": value}}}

        with patch.object(MKVService, "_inspect_tracks_with_mkvmerge",
                          side_effect=[metadata(i * 10**9) for i in range(1, 8)] + [OSError()]), \
             patch.object(MKVService, "_inspect_tracks_with_ffprobe",
                          side_effect=[metadata("89999.9996"), metadata("N/A")]):
            await QueueManager._send_completion_notification(manager, task, files)
            self.assertEqual(await MKVService.playback_duration(files[-1]), "نامشخص")
        message = manager._notify_admins.await_args.args[0]
        for i, path in enumerate(files[:-1], 1):
            self.assertIn(path.name, message)
            self.assertIn(f"00:00:0{i}.000", message)
        self.assertIn("25:00:00.000", message)

    async def test_one_server_prompt_per_series_destination(self):
        from services.cuteftp_service import ServerSelectionRequired
        queue = app.queue_mod.QueueManager()
        queue._notify_admins = AsyncMock()
        token = "series-" + os.urandom(5).hex()

        async def upload(video, dest, server_id=None):
            if not server_id:
                raise ServerSelectionRequired(dest, [{"id": "a"}, {"id": "b"}])
            return server_id

        try:
            async with asyncio.timeout(4):
                jobs = [await queue.add_task("upload", "video", upload, n, "/show", batch_id=token)
                        for n in range(3)]
                while not all(job.awaiting_server_selection for job in jobs):
                    await asyncio.sleep(.01)
                queue._notify_admins.assert_awaited_once()
                prompt = queue._notify_admins.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
                queue.cancel_task(jobs[0].task_id)
                self.assertTrue(await queue.resume_task_with_server(prompt.callback_data.split(":")[1], "a"))
                jobs.append(await queue.add_task("upload", "video", upload, 4, "/show", batch_id=token))
                while not all(job.is_finished for job in jobs):
                    await asyncio.sleep(.01)
                self.assertEqual([job.result for job in jobs[1:]], ["a"] * 3)
                queue._notify_admins.assert_awaited_once()
        finally:
            for worker in queue._workers:
                worker.cancel()
            await asyncio.gather(*queue._workers, return_exceptions=True)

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


class SubtitleReviewChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage
        from bot import subtitle_handlers as handlers
        from services.automation_service import AutomationPlan, SoftSubTarget

        self.h = handlers
        self.state = FSMContext(MemoryStorage(), StorageKey(1, 2, 3))
        self.call = AsyncMock()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.original = self.root / "Show.S01E01.EBTV.srt"
        self.original.write_text("1\n00:00:01,000 --> 00:00:02,000\nسلام\n", encoding="utf-8")
        plan = AutomationPlan(True, "Series", self.root, "Show", "S01E01")
        self.qualities = ["720p-EBTV", "1080p-EBTV"]
        for quality in self.qualities:
            video = self.root / f"Show.S01E01.{quality}.mkv"
            video.touch()
            plan.softsub_targets.append(SoftSubTarget(video, quality, self.root, video.with_suffix(".out.mkv")))
        self.enterContext(patch.object(handlers.AutomationService, "analyze_multi_episodes_plan", return_value=[plan]))
        self.enterContext(patch.object(handlers.AutomationService, "compute_server_remote_dir_for_local_path",
                                       return_value="/show"))
        self.enterContext(patch.object(handlers, "_watch_smart_automation_batch", new_callable=AsyncMock))
        self.queue = self.enterContext(patch.object(handlers.queue_engine, "add_task", return_value=MagicMock()))
        self.report = self.enterContext(patch.object(handlers, "sample_report", return_value=(
            "sample", [(1000, 2000, "سلام")], [(3000, 4000, "Hello")])))

    async def asyncSetUp(self):
        await self.state.update_data(sauto_target_dir=str(self.root), sauto_ep_tags=["S01E01"],
                                     sauto_final_fa_map={"S01E01": str(self.original)},
                                     sauto_selected_soft_quals=self.qualities)

    async def decide(self, action):
        token = (await self.state.get_data())["timing_token"]
        self.call.data = f"timing:{action}:{token}"
        await self.h.cb_review_timing(self.call, self.state)

    async def test_reuse_requires_review_and_preserves_original_during_upload(self):
        self.enterContext(patch.object(self.h.MKVService, "playback_duration",
                                       side_effect=["00:42:11.123", "00:42:12.456"] + ["00:42:12.456"] * 8))
        await self.h._execute_smart_automation_batch(self.call, self.state, self.qualities, [], True)
        self.assertIn("00:42:11.123", (await self.state.get_data())["timing_header"])
        for action in ("sync", "fa0", "en0", "yes"):
            await self.decide(action)
        data = await self.state.get_data()
        self.assertIn("00:42:12.456", data["timing_header"])
        synced = Path(data["timing_choices"][0])
        self.assertIn("00:00:03,000", synced.read_text(encoding="utf-8-sig"))
        await self.decide("use0")
        self.assertEqual(self.report.await_args.args[3], synced)
        self.queue.assert_not_awaited()
        await self.decide("original")
        self.assertEqual(self.report.await_args.args[3], self.original)
        await self.decide("use0")
        await self.decide("yes")
        jobs = self.queue.await_args_list
        uploads = [j for j in jobs if j.args[0] == "upload"]
        self.assertEqual(len(uploads), 2)
        self.assertEqual([j.args[5] for j in jobs if j.args[0] == "mkvtoolnix"], [synced, synced])
        self.assertEqual(uploads[1].args[3], synced)
        self.assertTrue(uploads[1].kwargs["preserve_filename"])

        async def verify(path, remote, **kwargs):
            self.assertEqual(path.name, self.original.name)
            self.assertEqual(path.read_bytes(), synced.read_bytes())
            self.assertTrue(kwargs["preserve_filename"])

        job = uploads[0]
        with patch.object(self.h.CuteFTPService, "upload_path", side_effect=verify) as ftp:
            await job.args[2](*job.args[3:], filename=job.kwargs["filename"])
            ftp.assert_awaited_once()
        self.assertIn("00:00:01,000", self.original.read_text(encoding="utf-8"))

    async def test_toggle_skips_review_and_respects_disabled_upload(self):
        markup = self.h.smart_auto_final_selection_kb([], set(), set())
        self.assertTrue(any("🟢" in b.text for row in markup.inline_keyboard for b in row
                            if b.callback_data == "sauto_hbq:toggle_timing"))
        for action in ("toggle_timing", "toggle_upload", "launch"):
            self.call.data = f"sauto_hbq:{action}"
            await self.h.cb_sauto_hb_quality_action(self.call, self.state)
        self.report.assert_not_awaited()
        self.assertEqual([j.args[0] for j in self.queue.await_args_list], ["mkvtoolnix"] * 2)

    def test_only_shared_non_hevc_sync_can_replace_main(self):
        synced, other = Path("synced.srt"), Path("other.srt")
        first = (Path("a.mkv"), "720p-EBTV", synced)
        for second in [(Path("b.mkv"), "1080p-x265-PSA", synced),
                       (Path("b.H.265.mkv"), "1080p", synced),
                       (Path("b.HEVC.mkv"), "1080p", synced),
                       (Path("b.mkv"), "1080p", other),
                       (Path("b.mkv"), "720p", synced)]:
            files = self.h.reviewed_uploads(self.original, [first, second])
            self.assertEqual(files[self.original.name], self.original)
            self.assertEqual(files[synced.name], synced)
            self.assertEqual(files[second[2].name], second[2])


if __name__ == "__main__":
    unittest.main()
