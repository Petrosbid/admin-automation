import asyncio
import re
from collections.abc import Awaitable, Callable
from urllib.parse import unquote, urlsplit

from playwright.async_api import BrowserContext, Error as BrowserError, Page, async_playwright


PSA_HOSTS = {"psarips.is", "www.psarips.is"}
EXEYGO_HOSTS = {"exeygo.com", "www.exeygo.com"}
Notify = Callable[[str], Awaitable[object]]


class PSAError(Exception):
    """A message suitable for the requesting Telegram chat."""


def _host(url: str) -> str:
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("https", "http") and parts.username is None
                and parts.port in (None, 80, 443) and not re.search(r"[\s\\\x00-\x1f]", url)):
            return parts.hostname or ""
    except ValueError:
        pass
    return ""


def is_psa_link(url: str) -> bool:
    if _host(url) not in PSA_HOSTS:
        return False
    path = urlsplit(url).path
    return path.startswith("/goto/") and bool(path[6:].strip("/"))


async def _challenge_visible(page: Page) -> bool:
    if (await page.title()).lower().startswith("just a moment"):
        return True
    widgets = page.locator(
        "#challenge-form:visible, #challenge-running:visible, #challenge-stage:visible, "
        ".cf-turnstile:visible, .g-recaptcha:visible, .h-captcha:visible, "
        "iframe[src*='challenges.cloudflare.com']:visible, iframe[src*='captcha' i]:visible, "
        "input[name*='captcha' i]:visible"
    )
    return bool(await widgets.count()) or await page.get_by_text(
        re.compile(r"verify (?:that )?you(?: are|'re) (?:a )?human|confirm you are human", re.I)
    ).first.is_visible()


async def _attempt(context: BrowserContext, url: str, notify: Notify, captcha_wait: int) -> str:
    page = await context.new_page()
    destination = ""

    def observe(request):
        nonlocal destination
        if not request.is_navigation_request():
            return False
        try:
            if request.frame.parent_frame:
                return False
        except BrowserError:
            # A popup's initial request may precede its main frame.
            pass
        host = _host(request.url)
        if not host or host in PSA_HOSTS:
            return False
        if not destination or host in EXEYGO_HOSTS:
            destination = request.url
        return True

    # Routing disables the HTTP cache. Stop script-driven ad navigations as soon
    # as we have the URL. The request event also covers HTTP redirect chains.
    async def intercept(route):
        if observe(route.request):
            await route.fulfill(status=204)
        else:
            await route.fallback()

    context.on("request", observe)
    await context.route("**/*", intercept)
    navigation = asyncio.create_task(page.goto(url, wait_until="commit", timeout=30000))
    try:
        loop = asyncio.get_running_loop()
        redirect_deadline = None
        captcha_deadline = None
        error_deadline = None
        while not destination:
            if page.is_closed():
                raise PSAError("پنجرهٔ بررسی لینک PSA بسته شد.")
            if not navigation.done():
                await asyncio.sleep(0.2)
                continue
            response = navigation.result()
            try:
                challenge = await _challenge_visible(page)
            except BrowserError as exc:
                if "Execution context was destroyed" in str(exc):
                    await asyncio.sleep(0.2)
                    continue
                raise
            if destination:
                break
            now = loop.time()
            if challenge:
                redirect_deadline = None
                if captcha_deadline is None:
                    captcha_deadline = now + captcha_wait
                    await page.bring_to_front()
                    await notify(
                        f"🔐 PSA تأیید انسانی می‌خواهد. تا {captcha_wait} ثانیه فرصت دارید کپچا را "
                        "در پنجرهٔ Chromium روی دستگاه ربات حل کنید. اگر دکمهٔ ادامه دارد، آن را هم بزنید."
                    )
                elif now >= captcha_deadline:
                    raise PSAError("زمان حل دستی کپچای PSA تمام شد. لینک را دوباره بفرستید.")
            else:
                # The initial 403/503 no longer describes the page after verification.
                if captcha_deadline is None and response and response.status >= 400:
                    if error_deadline is None:
                        error_deadline = now + (3 if response.status in (403, 503) else 0)
                    if now >= error_deadline:
                        raise PSAError(f"PSA خطای HTTP {response.status} داد. لینک را بررسی کنید و بعداً دوباره بفرستید.")
                if redirect_deadline is None:
                    redirect_deadline = now + 20
                elif now >= redirect_deadline:
                    raise PSAError("PSA به سایت تبلیغاتی هدایت نکرد. یک لینک دانلود تازه از سایت بفرستید.")
            await asyncio.sleep(0.4)
        return destination
    finally:
        context.remove_listener("request", observe)
        await context.unroute("**/*", intercept)
        for tab in context.pages:
            await tab.close()
        await asyncio.gather(navigation, return_exceptions=True)


async def _resolve(context: BrowserContext, url: str, notify: Notify, captcha_wait: int) -> str:
    attempts = 0
    while True:
        attempts += 1
        destination = await _attempt(context, url, notify, captcha_wait)
        if _host(destination) in EXEYGO_HOSTS:
            return destination
        # Keep the verified session, but always request the original signed URL.
        await asyncio.sleep(min(3 + attempts // 5, 15))


async def resolve_psa(url: str, notify: Notify) -> str:
    from core.config_loader import cfg
    from core.proxy_manager import ProxyManager

    if not is_psa_link(url):
        raise PSAError("لینک دانلود PSA باید از مسیر /goto/ باشد.")
    proxy = None
    proxy_url = ProxyManager.get_proxy_url()
    if proxy_url:
        parts = urlsplit(proxy_url)
        proxy = {"server": f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"}
        if parts.username is not None:
            proxy.update(username=unquote(parts.username), password=unquote(parts.password or ""))
    try:
        captcha_wait = int(cfg.get("monitor", "captcha_wait_seconds", 300) or 300)
    except (TypeError, ValueError):
        captcha_wait = 300
    try:
        async with async_playwright() as pw:
            async with await pw.chromium.launch(headless=False, proxy=proxy) as browser:
                context = await browser.new_context(accept_downloads=False)
                return await _resolve(context, url, notify, captcha_wait)
    except BrowserError as exc:
        if "Executable doesn't exist" in str(exc):
            raise PSAError("برای نصب مرورگر ربات اجرا کنید\npython -m playwright install chromium") from exc
        raise PSAError("باز کردن لینک PSA ممکن نشد. اتصال، پروکسی و باز بودن مرورگر را بررسی کنید.") from exc
