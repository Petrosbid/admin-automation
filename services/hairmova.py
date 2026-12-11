import asyncio
import re
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as BrowserError, Locator, Page, async_playwright
from playwright.async_api import TimeoutError as BrowserTimeout


HOST = "business.hairmova.com"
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
    return (_web_host(url) == HOST and url.startswith("https://")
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
            if tabs or (page.url != original and _web_host(page.url) != HOST):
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
            ready += ", #safegate-final:visible"
        await _wait_in_view(bottom, bottom.locator(ready + ", #safegate-securitygate:visible").first)
        if not await go.is_visible() and await gate.is_visible():
            phase = "بازدید تبلیغ"
            await _visit_offer(page, notify)
            phase = "ادامه پس از بازدید تبلیغ"
        await _wait_in_view(bottom, bottom.locator(ready).first)
        if step == STAGES and not await go.is_visible():
            final = bottom.locator("#safegate-final")
            value = (await final.inner_text()).strip()
            match = _CODE.search(value)
            if match:
                return match[1]
            if re.fullmatch(r"[A-Za-z0-9_-]{3,64}", value):
                return value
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
                   r"([A-Za-z0-9][A-Za-z0-9_-]{2,63})[ \t]*[.!]?[ \t]*(?=\n|$)", re.I)


async def _read_destination(page: Page, notify: Notify) -> str:
    if _web_host(page.url) in {"google.com", "www.google.com"} and urlsplit(page.url).path == "/url":
        query = parse_qs(urlsplit(page.url).query)
        target = (query.get("q") or query.get("url") or [""])[0]
        if not _web_host(target):
            raise HairmovaError("صفحهٔ انتقال Google مقصد معتبری نشان نداد.")
        # Follow only the displayed destination that matches Google's redirect notice.
        links = page.locator("a[href]:visible")
        for link in await links.all():
            if await link.evaluate("a => a.href") == target:
                try:
                    await link.click()
                    await page.wait_for_url(lambda url: _web_host(url) not in {"google.com", "www.google.com"},
                                            wait_until="domcontentloaded")
                except BrowserError as exc:
                    raise HairmovaError(f"چهار مرحله طی شد، اما صفحهٔ مقصد باز نشد. لینک مقصد:\n{target}") from exc
                break
        else:
            raise HairmovaError("لینک مقصد در صفحهٔ انتقال Google پیدا نشد.")

    destination = page.url
    if not _web_host(destination) or _web_host(destination) == HOST:
        raise HairmovaError("چهار مرحله طی شد، اما صفحهٔ مقصد تشخیص داده نشد.")

    await notify("چهار مرحله طی شد. در حال خواندن نتیجه از صفحهٔ مقصد…")
    challenge = False
    loop = asyncio.get_running_loop()
    content_since = None
    try:
        async with asyncio.timeout(150):
            while True:
                if await _challenge_visible(page):
                    if not challenge:
                        await notify("مقصد تأیید امنیتی می‌خواهد. آن را در مرورگر ربات انجام دهید تا کد خوانده شود.")
                        challenge = True
                    content_since = None
                    await asyncio.sleep(1)
                    continue
                if not _web_host(page.url):
                    raise HairmovaError(f"اتصال به صفحهٔ مقصد قطع شد. لینک به‌دست‌آمده از مرحلهٔ چهارم:\n{destination}")
                text = await page.locator("body").inner_text()
                match = _CODE.search(text)
                if match:
                    return match[1]
                code = page.locator("input[readonly][id*=code i]:visible, #final-code:visible, #access-code:visible")
                if await code.count() == 1:
                    value = await code.evaluate("e => (e.value || e.innerText || '').trim()")
                    if re.fullmatch(r"[A-Za-z0-9_-]{3,64}", value):
                        return value
                result_link = page.locator("a#final-link[href]:visible, a#destination-link[href]:visible")
                if await result_link.count() == 1:
                    href = await result_link.evaluate("a => a.href")
                    if _web_host(href) and href != page.url:
                        return href
                if text.strip():
                    if content_since is None:
                        content_since = loop.time()
                    elif loop.time() - content_since >= 45:
                        return page.url
                await asyncio.sleep(0.5)
    except TimeoutError:
        raise HairmovaError(f"چهار مرحله طی شد. کدی از مقصد دریافت نشد. لینک صفحهٔ مقصد:\n{destination}") from None


async def resolve_hairmova(url: str, notify: Notify) -> str:
    if not is_hairmova_link(url):
        raise HairmovaError("لینک ورودی Hairmova باید پارامتر sgt داشته باشد.")
    try:
        async with async_playwright() as pw:
            async with await pw.chromium.launch(headless=False) as browser:
                page = await browser.new_page(accept_downloads=False)
                page.set_default_timeout(30000)
                await page.goto(url, wait_until="domcontentloaded")
                for step in range(1, STAGES + 1):
                    if _web_host(page.url) != HOST:
                        raise HairmovaError(f"پیش از مرحلهٔ {step} سایت مسیر دیگری باز کرد.")
                    result = await _run_stage(page, step, notify)
                    if result:
                        return result
                return await _read_destination(page, notify)
    except BrowserTimeout as exc:
        raise HairmovaError("زمان بارگذاری لینک یا صفحهٔ مقصد تمام شد.") from exc
    except BrowserError as exc:
        if "Executable doesn't exist" in str(exc):
            raise HairmovaError("Chromium نصب نیست. در محیط پایتون ربات اجرا کنید: python -m playwright install chromium") from exc
        raise HairmovaError("مرورگر نتوانست مسیر Hairmova را کامل کند. اتصال شبکه و باز بودن پنجره را بررسی کنید.") from exc
