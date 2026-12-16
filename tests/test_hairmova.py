import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from services.hairmova import HOST, _run_stage, _visit_offer, is_hairmova_link


class HairmovaBrowser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pw = await self.enterAsyncContext(async_playwright())
        browser = await self.enterAsyncContext(await pw.chromium.launch())
        self.page = await browser.new_page()
        self.notify = AsyncMock()

    async def test_four_countdowns_end_at_wrapped_link(self):
        visits = []

        async def route(request):
            url = urlsplit(request.request.url)
            visits.append(url.path)
            if url.hostname == HOST:
                step = int(url.path[1:])
                next_url = f"/{step + 1}" if step < 4 else "https://www.google.com/url?q=https%3A%2F%2Fget-to.link%2Fr%3Fx%3Da%252Fb%26b%3Dc"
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
            else:
                body = "<title>Just a moment...</title>"
            await request.fulfill(content_type="text/html", body=body)

        await self.page.context.route("**/*", route)
        url = f"https://{HOST}/1?sgt=test"
        self.assertTrue(is_hairmova_link(url))
        self.assertFalse(is_hairmova_link(url.replace(HOST, HOST + ".test")))
        await self.page.goto(url)
        for step in range(1, 4):
            self.assertIsNone(await _run_stage(self.page, step, self.notify))
        self.assertEqual(await _run_stage(self.page, 4, self.notify), "https://get-to.link/r?x=a%2Fb&b=c")
        self.assertEqual(visits, ["/1", "/2", "/3", "/4"])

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

    async def test_final_widget_outputs(self):
        url = "https://premium.hairmova.com/stage4"
        visits = []
        samples = (
            ('<a id="safegate-go" href="https://get-to.link/r?id=1&amp;x=2">Continue</a>',
             "https://get-to.link/r?id=1&x=2"),
            ('<div id="safegate-final">aBc</div>', "aBc"),
            ('<div id="safegate-final"><input readonly value="aB"><button>Copy</button></div>', "aB"),
            ('''<button id="safegate-go" onclick="this.hidden=true;setTimeout(() =>
                 document.getElementById('safegate-final').textContent='Code: aD2fQ',300)">Continue</button>
                 <div id="safegate-final"></div>''', "aD2fQ"),
            ('''<button id="safegate-go" onclick="window.open('https://get-to.link/popup')">Continue</button>''',
             "https://get-to.link/popup"),
            ('''<button id="safegate-go" onclick="document.body.innerText='ZqWT'">Continue</button>''', "ZqWT"),
        )
        for widget, expected in samples:
            with self.subTest(expected=expected):
                body = ('<div id="safegate-top-ui"><button id="safegate-proceed-btn" '
                        'onclick="document.querySelector(\'section\').hidden=false">Continue</button></div>'
                        f'<section id="safegate-bottom-ui" hidden>{widget}</section>')

                async def route(req):
                    visits.append(req.request.url)
                    await req.fulfill(content_type="text/html", body=body)

                await self.page.context.route("**/*", route)
                await self.page.goto(url)
                self.assertEqual(await _run_stage(self.page, 4, self.notify), expected)
                await self.page.context.unroute("**/*", route)
        self.assertEqual(visits, [url] * len(samples))

    async def test_hairmova_handoff_to_google_redirect(self):
        start = f"https://{HOST}/stage4"
        visits = []

        async def route(req):
            visits.append(req.request.url)
            if req.request.url == start:
                body = ('<div id="safegate-top-ui"><button id="safegate-proceed-btn">Continue</button></div>'
                        '<div id="safegate-bottom-ui"><a id="safegate-go" href="/finish">Continue</a></div>')
            else:
                body = """<script>location.replace("https://www.google.com/url?q=https%3A%2F%2Fget-to.link%2Fr")</script>"""
            await req.fulfill(content_type="text/html", body=body)

        await self.page.context.route("**/*", route)
        await self.page.goto(start)
        self.assertEqual(await _run_stage(self.page, 4, self.notify), "https://get-to.link/r")
        self.assertEqual(visits, [start, f"https://{HOST}/finish"])
