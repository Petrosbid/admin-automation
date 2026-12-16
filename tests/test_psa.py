import asyncio
import unittest
from unittest.mock import AsyncMock

from playwright.async_api import async_playwright

from services.psa import PSAError, _resolve, is_psa_link


SOURCE = "https://psarips.is/goto/ABC/a+b/c=:xyz:80/a=="
TARGET = "http://exeygo.com/aB7?key=x%2Fy&v=A+B"


class PSALinks(unittest.TestCase):
    def test_only_download_links(self):
        self.assertTrue(is_psa_link(SOURCE))
        for invalid in ("https://psarips.is/movie/example/", "https://psarips.is/goto/",
                        SOURCE.replace(".is/", ".is.invalid/"), SOURCE.replace("psarips", "user@psarips"),
                        SOURCE.replace(".is/", ".is:99999/"), SOURCE.replace("https:", "ftp:")):
            self.assertFalse(is_psa_link(invalid))


class PSABrowser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pw = await self.enterAsyncContext(async_playwright())
        browser = await self.enterAsyncContext(await pw.chromium.launch())
        # A redirect can skip Playwright routing. Keep all traffic local.
        self.context = await browser.new_context(proxy={"server": "http://127.0.0.1:1"})
        self.notify = AsyncMock()

    async def test_manual_challenge_wrong_ad_then_popup_in_same_session(self):
        visits = []

        async def route(route):
            request = route.request
            if request.url != SOURCE:
                return await route.fulfill(status=204)
            visits.append((request.url, await request.header_value("cookie")))
            if len(visits) == 1:
                return await route.fulfill(status=403, content_type="text/html", body="""
                    <title>Just a moment...</title>
                    <iframe src="https://exeygo.com/iframe"></iframe>
                    <button onclick="document.cookie='passed=yes; path=/';
                        location.href='https://exeygo.com.invalid/wrong'">Verify</button>""")
            await route.fulfill(content_type="text/html", body=f"""
                <script>setTimeout(() => window.open('{TARGET}'), 150)</script>""")

        await self.context.route("**/*", route)
        notified = asyncio.Event()
        self.notify.side_effect = lambda text: notified.set()
        task = asyncio.create_task(_resolve(self.context, SOURCE, self.notify, 10))
        try:
            await asyncio.wait_for(notified.wait(), 5)
            await asyncio.sleep(0.6)
            self.assertEqual(len(visits), 1)
            await self.context.pages[0].get_by_text("Verify").click(timeout=2000)
            self.assertEqual(await asyncio.wait_for(task, 8), TARGET)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.notify.assert_awaited_once()
        self.assertEqual(visits, [(SOURCE, None), (SOURCE, "passed=yes")])
        self.assertFalse(self.context.pages)

    async def test_redirect_to_https(self):
        target = "https://www.exeygo.com/path?token=a%2Bb"

        async def route(route):
            if route.request.url == SOURCE:
                return await route.fulfill(status=302, headers={"location": target})
            await route.fulfill(status=204)

        await self.context.route("**/*", route)
        self.assertEqual(await asyncio.wait_for(_resolve(self.context, SOURCE, self.notify, 5), 5), target)
        self.notify.assert_not_awaited()

    async def test_captcha_timeout_stops_retries(self):
        async def route(route):
            await route.fulfill(content_type="text/html", body='<input name="captcha">')
        await self.context.route("**/*", route)
        with self.assertRaisesRegex(PSAError, "کپچا"):
            await asyncio.wait_for(_resolve(self.context, SOURCE, self.notify, 1), 5)
        self.notify.assert_awaited_once()
        self.assertFalse(self.context.pages)

    async def test_expired_link_is_not_retried(self):
        async def route(route):
            await route.fulfill(status=410, content_type="text/html", body="Expired")
        await self.context.route("**/*", route)
        with self.assertRaisesRegex(PSAError, "410"):
            await asyncio.wait_for(_resolve(self.context, SOURCE, self.notify, 5), 5)
        self.notify.assert_not_awaited()
