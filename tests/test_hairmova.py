import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from services.hairmova import HOST, _read_destination, _run_stage, _visit_offer, is_hairmova_link


class HairmovaBrowser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pw = await self.enterAsyncContext(async_playwright())
        browser = await self.enterAsyncContext(await pw.chromium.launch())
        self.page = await browser.new_page()
        self.notify = AsyncMock()

    async def test_real_countdowns_and_delayed_final_code(self):
        visits = []

        async def route(request):
            url = urlsplit(request.request.url)
            visits.append(url.path)
            if url.hostname == HOST:
                step = int(url.path[1:])
                next_url = f"/{step + 1}" if step < 4 else "https://www.google.com/url?q=https://destination.test/result"
                body = f"""
                  <div style="height:120vh"></div>
                  <div id="safegate-top-ui" style="min-height:80px">
                    <button hidden id="safegate-proceed-btn" onclick="started=true">Continue</button>
                  </div>
                  <div style="height:150vh"></div>
                  <div id="safegate-bottom-ui" style="min-height:80px">
                    <a hidden id="safegate-go" href="{next_url}">Continue</a>
                  </div>
                  <script>
                    let started = false;
                    const observe = (area, control, ready) => new IntersectionObserver(entries => {{
                      if (entries[0].isIntersecting && ready()) setTimeout(() => {{
                        document.getElementById(control).hidden = false;
                      }}, 80)
                    }}).observe(document.getElementById(area));
                    observe('safegate-top-ui','safegate-proceed-btn',()=>true);
                    observe('safegate-bottom-ui','safegate-go',()=>started);
                  </script>"""
            elif url.hostname == "www.google.com":
                body = '<a href="https://destination.test/result">https://destination.test/result</a>'
            else:
                body = ('Preparing…<script>setTimeout(()=>{document.body.innerText='
                        '"Your code is: aD2fQ"},600)</script>')
            await request.fulfill(content_type="text/html", body=body)

        await self.page.context.route("**/*", route)
        url = f"https://{HOST}/1?sgt=test"
        self.assertTrue(is_hairmova_link(url))
        self.assertFalse(is_hairmova_link(url.replace(HOST, HOST + ".test")))
        await self.page.goto(url)
        for step in range(1, 5):
            self.assertIsNone(await _run_stage(self.page, step, self.notify))
        self.assertEqual(await _read_destination(self.page, self.notify), "aD2fQ")
        self.assertEqual(visits, ["/1", "/2", "/3", "/4", "/url", "/result"])

    async def test_offer_duration_and_return(self):
        for target in ("_blank", "_self"):
            with self.subTest(target=target):
                async def route(request):
                    body = (f'<div id="safegate-securitygate">Visit for 1 second '
                            f'<a href="https://offer.test/open" target="{target}">Open offer</a></div>')
                    await request.fulfill(content_type="text/html", body=body)
                await self.page.context.route("**/*", route)
                original = f"https://{HOST}/stage"
                await self.page.goto(original)
                await _visit_offer(self.page, self.notify)
                self.assertEqual(self.page.url, original)
                self.assertEqual(len(self.page.context.pages), 1)
                await self.page.context.unroute("**/*", route)

    async def test_challenge_id_is_never_delivered_as_code(self):
        body = """<title>Just a moment...</title><p>Your code is: fake123</p>
        <script>setTimeout(()=>{document.title='Complete';document.body.innerText='Code: Real42'},800)</script>"""
        await self.page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
        await self.page.goto("https://destination.test/result")
        self.assertEqual(await _read_destination(self.page, self.notify), "Real42")
        self.assertEqual(self.notify.await_count, 2)
