import asyncio
import re
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from playwright.async_api import Error as BrowserError, Locator, Page, async_playwright
from playwright.async_api import TimeoutError as BrowserTimeout


HOST = "business.hairmova.com"
HAIRMOVA_HOSTS = frozenset({"hairmova.com", "www.hairmova.com", HOST, "premium.hairmova.com"})
STAGES = 4
Notify = Callable[[str], Awaitable[object]]


class HairmovaError(Exception):
    """A message suitable for the requesting Telegram chat."""


def _web_host(url: str) -> str:
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("https", "http") and parts.netloc and not parts.username
                and not parts.password and parts.port in (None, 443, 80)
                and not re.search(r"[\s\\\x00-\x1f]", url)):
            return parts.hostname or ""
    except ValueError:
        pass
    return ""


def is_hairmova_link(url: str) -> bool:
    return (_web_host(url) in HAIRMOVA_HOSTS and url.startswith("https://")
            and bool(parse_qs(urlsplit(url).query).get("sgt")))


async def _challenge_visible(page: Page) -> bool:
    if (await page.title()).strip().lower() in {"just a moment...", "attention required! | cloudflare"}:
        return True
    return bool(await page.locator("#challenge-running:visible, #challenge-stage:visible").count())


async def _visit_offer(page: Page, notify: Notify) -> None:
    """Keep the original tab and its countdown alive during the requested visit."""
    gate = page.locator("#safegate-securitygate")
    instruction = await gate.inner_text()
    duration = re.search(r"(\d{1,3})\s*(?:seconds?|secs?|ثانیه)", instruction, re.I)
    seconds = int(duration[1]) if duration else 20
    original = page.url
    previous_tabs = set(page.context.pages)
    # Some layouts provide a publisher-labelled offer link. Others show a banner
    # without a link in the notice and ask the visitor to choose an advertisement.
    offer = gate.locator("a[href]:visible")
    if not await offer.count():
        offer = page.locator(".safegate-bottom .safegate-secitems a[href]:visible")
    if await offer.count() == 1 and _web_host(await offer.evaluate("a => a.href")):
        await notify(f"در حال باز کردن پیشنهاد سایت و انتظار برای {seconds} ثانیه…")
        await offer.click()
    else:
        await notify(f"سایت بازدید تبلیغ خواسته است. در مرورگر ربات روی تبلیغ بزنید. "
                     f"ربات پس از {seconds} ثانیه به صفحهٔ اصلی برمی‌گردد.")

    async with asyncio.timeout(150):
        while True:
            if page.is_closed():
                raise HairmovaError("پنجرهٔ Hairmova پیش از پایان بازدید بسته شد.")
            tabs = [tab for tab in page.context.pages if tab not in previous_tabs and _web_host(tab.url)]
            if tabs or (page.url != original and _web_host(page.url) not in HAIRMOVA_HOSTS):
                break
            if not await gate.is_visible():
                return
            await asyncio.sleep(0.5)

    if tabs:
        visit = tabs[-1]
        await visit.bring_to_front()
        await asyncio.sleep(seconds)
        if not visit.is_closed():
            await visit.close()
    else:
        await asyncio.sleep(seconds)
        if page.url != original:
            await page.go_back(wait_until="domcontentloaded")
    await page.bring_to_front()
    if page.url != original:
        raise HairmovaError("پس از بازدید تبلیغ، بازگشت به مرحلهٔ قبلی ممکن نشد.")


async def _wait_in_view(area: Locator, ready: Locator) -> None:
    # Article images and ads can move a running timer outside the viewport.
    async with asyncio.timeout(90):
        while not await ready.is_visible():
            await area.scroll_into_view_if_needed()
            try:
                await ready.wait_for(timeout=1500)
            except BrowserTimeout:
                continue


async def _run_stage(page: Page, step: int, notify: Notify) -> str | None:
    await notify(f"مرحلهٔ {step} از {STAGES} · انتظار برای تایمر بالای صفحه")
    top = page.locator("#safegate-top-ui")
    bottom = page.locator("#safegate-bottom-ui")
    phase = "پیدا کردن تایمر بالای مقاله"
    try:
        await page.bring_to_front()
        if await _challenge_visible(page):
            phase = "تأیید امنیتی"
            await notify(f"در مرحلهٔ {step} تأیید امنیتی نمایش داده شد. آن را در مرورگر ربات انجام دهید.")
            async with asyncio.timeout(150):
                while await _challenge_visible(page):
                    await asyncio.sleep(1)
            phase = "پیدا کردن تایمر بالای مقاله"
        await top.wait_for(timeout=45000)
        phase = "تایمر بالای مقاله"
        proceed = top.locator("#safegate-proceed-btn")
        await _wait_in_view(top, proceed)
        await proceed.click()
        phase = "تایمر پایین مقاله"
        go = bottom.locator("#safegate-go")
        gate = bottom.locator("#safegate-securitygate")
        ready = "#safegate-go:visible"
        if step == STAGES:
            ready += ", #safegate-final:visible, #safegate-code:visible, #final-code:visible, #access-code:visible"
        await _wait_in_view(bottom, bottom.locator(ready + ", #safegate-securitygate:visible").first)
        if not await go.is_visible() and await gate.is_visible():
            phase = "بازدید تبلیغ"
            await _visit_offer(page, notify)
            phase = "ادامه پس از بازدید تبلیغ"
        await _wait_in_view(bottom, bottom.locator(ready).first)
        if step == STAGES:
            phase = "دریافت کد یا لینک نهایی"
            return await _finish_stage(page)
        original = page.url
        phase = "باز کردن صفحهٔ بعد"
        await go.click(timeout=90000)
        await page.wait_for_url(lambda url: url != original, wait_until="domcontentloaded", timeout=35000)
    except (BrowserTimeout, TimeoutError) as exc:
        raise HairmovaError(f"مرحلهٔ {step} هنگام {phase} متوقف شد. "
                            "اگر اعتبار لینک تمام شده، یک لینک تازه بفرستید.") from exc


_CODE = re.compile(r"(?:your\s+(?:access\s+|download\s+|verification\s+)?code|"
                   r"(?:access|download|verification)\s+code|(?:^|\n)\s*code|کد(?:\s+شما)?)"
                   r"(?:\s+is\s*[:：]?\s*|\s*[:：=]\s*|\s*\n\s*)"
                   r"([A-Za-z0-9][A-Za-z0-9_-]{1,63})[ \t]*[.!]?[ \t]*(?=\n|$)", re.I)


def _result_url(url: str) -> str | None:
    host = _web_host(url)
    if host in {"google.com", "www.google.com"} and urlsplit(url).path == "/url":
        query = parse_qs(urlsplit(url).query)
        url = (query.get("q") or query.get("url") or [""])[0]
        host = _web_host(url)
    return url if host in {"get-to.link", "www.get-to.link"} else None


async def _visible_result(page: Page, *, landing: bool) -> str | None:
    selector = "#safegate-final:visible, #safegate-go:visible, #safegate-code:visible, #final-code:visible, #access-code:visible"
    if landing:
        selector += ", main:visible, body:visible"
    fields = page.locator("#safegate-final input:visible, input#safegate-code:visible, input#final-code:visible, "
                          "input#access-code:visible, #safegate-final code:visible, #safegate-final output:visible")
    for value in await fields.evaluate_all("els => els.map(e => (e.value || e.innerText || '').trim())"):
        result = _result_url(value)
        if result:
            return result
        if re.fullmatch(r"[A-Za-z0-9_-]{2,64}", value):
            return value

    regions = await page.locator(selector).evaluate_all("""els => els.map(el => ({
        text: el.innerText.trim(),
        links: [el.href, ...Array.from(el.querySelectorAll('a[href]'))
            .filter(a => a.checkVisibility()).map(a => a.href)].filter(Boolean)
    }))""")
    for region in regions:
        value = region["text"]
        for candidate in [*region["links"], *re.findall(r'https?://[^\s<>"\']+', value)]:
            result = _result_url(candidate)
            if result:
                return result
        match = _CODE.search(value)
        if match:
            return match[1]
        if re.fullmatch(r"[A-Za-z0-9_-]{2,64}", value) and value.lower() not in {
            "continue", "next", "copy", "code", "loading", "wait", "proceed", "submit"
        }:
            return value
    return None


async def _finish_stage(page: Page) -> str:
    # Usually the final widget already contains the result. A Continue button can
    # also reveal it in place or lead through a Hairmova redirect.
    original = page.url
    result = await _visible_result(page, landing=False)
    if result:
        return result

    context = page.context
    previous_pages = set(context.pages)
    destination = None

    def capture_navigation(request):
        nonlocal destination
        if not request.is_navigation_request() or destination:
            return
        try:
            frame = request.frame
            if frame.parent_frame or (frame.page != page and frame.page in previous_pages):
                return
        except BrowserError:
            # A new popup's initial navigation can precede its main frame.
            pass
        value = _result_url(request.url)
        if value:
            destination = value

    async def stop_at_link(route):
        if route.request.is_navigation_request() and _result_url(route.request.url):
            capture_navigation(route.request)
            await route.fulfill(status=204)
        else:
            await route.fallback()

    links = re.compile(r"^https?://(?:www\.)?(?:get-to\.link(?:/|$)|google\.com/url\?)", re.I)
    context.on("request", capture_navigation)
    await context.route(links, stop_at_link)
    clicked = False
    try:
        async with asyncio.timeout(45):
            while True:
                if destination:
                    return destination
                for tab in [page, *(p for p in context.pages if p not in previous_pages)]:
                    if tab.is_closed():
                        continue
                    result = _result_url(tab.url)
                    if result:
                        return result
                    if _web_host(tab.url) not in HAIRMOVA_HOSTS:
                        continue
                    try:
                        landing = tab.url != original or tab != page or (
                            clicked and not await tab.locator("#safegate-bottom-ui").count()
                        )
                        result = await _visible_result(tab, landing=landing)
                    except BrowserError as exc:
                        if tab.is_closed() or "Execution context was destroyed" in str(exc):
                            continue
                        raise
                    if result:
                        return result
                go = page.locator("#safegate-go:visible")
                if not clicked and not page.is_closed() and await go.is_visible():
                    clicked = True
                    await go.click(no_wait_after=True)
                await asyncio.sleep(0.25)
    finally:
        context.remove_listener("request", capture_navigation)
        await context.unroute(links, stop_at_link)


async def resolve_hairmova(url: str, notify: Notify) -> str:
    from core.proxy_manager import ProxyManager

    if not is_hairmova_link(url):
        raise HairmovaError("لینک ورودی Hairmova باید پارامتر sgt داشته باشد.")
    proxy_url = ProxyManager.get_proxy_url()
    if not proxy_url:
        raise HairmovaError("برای دریافت نتیجهٔ Hairmova، پروکسی V2Ray را در تنظیمات برنامه فعال کنید.")
    proxy = urlsplit(proxy_url)
    if proxy.scheme not in {"http", "socks5"} or not proxy.hostname or not proxy.port:
        raise HairmovaError("آدرس ورودی HTTP یا SOCKS5 کلاینت V2Ray را در تنظیمات پروکسی وارد کنید.")
    settings = {"server": f"{proxy.scheme}://{proxy.netloc.rsplit('@', 1)[-1]}"}
    if proxy.username is not None:
        if proxy.scheme == "socks5":
            raise HairmovaError("برای پروکسی رمزدار در Chromium، ورودی HTTP کلاینت V2Ray را انتخاب کنید.")
        settings.update(username=unquote(proxy.username), password=unquote(proxy.password or ""))
    try:
        async with async_playwright() as pw:
            async with await pw.chromium.launch(headless=False, proxy=settings) as browser:
                page = await browser.new_page(accept_downloads=False)
                page.set_default_timeout(30000)
                await page.goto(url, wait_until="domcontentloaded")
                for step in range(1, STAGES + 1):
                    if _web_host(page.url) not in HAIRMOVA_HOSTS:
                        raise HairmovaError(f"پیش از مرحلهٔ {step} سایت مسیر دیگری باز کرد.")
                    result = await _run_stage(page, step, notify)
                    if result:
                        return result
                raise HairmovaError("کد یا لینک نهایی Hairmova پیدا نشد.")
    except BrowserTimeout as exc:
        raise HairmovaError("زمان بارگذاری لینک یا صفحهٔ مقصد تمام شد.") from exc
    except BrowserError as exc:
        if any(code in str(exc) for code in ("ERR_PROXY_", "ERR_TUNNEL_", "ERR_SOCKS_", "ERR_INVALID_AUTH_CREDENTIALS")):
            raise HairmovaError("اتصال Hairmova از طریق پروکسی برقرار نشد. وضعیت V2Ray، پورت و اطلاعات ورود را بررسی کنید.") from exc
        if "Executable doesn't exist" in str(exc):
            raise HairmovaError("Chromium نصب نیست. در محیط پایتون ربات اجرا کنید: python -m playwright install chromium") from exc
        raise HairmovaError("مرورگر نتوانست مسیر Hairmova را کامل کند. اتصال شبکه و باز بودن پنجره را بررسی کنید.") from exc
