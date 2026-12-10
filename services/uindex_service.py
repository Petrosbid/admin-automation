import asyncio
import time

from bs4 import BeautifulSoup
from patchright.async_api import Error as BrowserError
from patchright.async_api import async_playwright
from patchright.async_api import TimeoutError as BrowserTimeoutError

from core.config_loader import cfg
from core.proxy_manager import ProxyManager


URL = "https://uindex.org/search.php?c=2"
CHALLENGE_WAIT = 30
TABLE_SELECTOR = "table.uk-table, table.sr-table"

# Read both signals from the same document, even across automatic redirects.
READ_LISTING = """root => {
    const doc = root.ownerDocument;
    const table = doc.readyState === 'loading' ? null : (
        root.querySelector('%s') || Array.from(root.querySelectorAll('tr')).find(row =>
            row.querySelector('a[href^="/details.php?id="]') &&
            row.querySelector('a[href^="magnet:?xt="]')
        )?.closest('table')
    );
    const challenge = !!root.querySelector(
        "#challenge-form, #challenge-running, iframe[src*='challenges.cloudflare.com/']"
    ) || /just a moment|security verification/i.test(doc.title);
    return [table?.outerHTML, challenge, doc.title.slice(0, 120),
            doc.location.origin + doc.location.pathname];
}""" % TABLE_SELECTOR


def parse_listing(table):
    releases = []
    for row in table.select("tr"):
        title = row.select_one('a[href^="/details.php?id="]')
        magnet = row.select_one('a[href^="magnet:?xt="]')
        if not title or not magnet:
            continue
        cell = row.select_one("td.c-seed, td.sr-col-seeders")
        seeds = cell.get_text(strip=True).replace(",", "") if cell else ""
        releases.append(dict(id="uindex:" + title["href"], title=title.get_text(" ", strip=True),
                             link=magnet["href"], seeders=int(seeds) if seeds.isdecimal() else None,
                             published_at=None, source="UIndex"))
    return releases


class UIndexMonitor:
    def __init__(self):
        self.driver = self.context = self.page = None
        self.next_check = 0.0
        self.releases = []
        self.pending = False
        self.proxy = None

    async def close(self):
        try:
            if self.context:
                await self.context.close()
        finally:
            if self.driver:
                await self.driver.stop()
            self.driver = self.context = self.page = None
            self.pending = False

    async def _wait_for_listing(self, status=None):
        root = self.page.locator("html")
        deadline = time.monotonic() + 10
        saw_challenge = False
        while True:
            try:
                html, challenge, title, location = await root.evaluate(READ_LISTING, timeout=2000)
            except BrowserError as exc:
                # The document can be replaced between locating and evaluating the root.
                transient = isinstance(exc, BrowserTimeoutError) or any(
                    msg in str(exc).lower() for msg in (
                        "execution context was destroyed", "cannot find context with specified id",
                        "element is not attached", "frame was detached", "page is navigating",
                    )
                )
                if not transient or self.page.is_closed() or time.monotonic() >= deadline:
                    raise
            else:
                if html:
                    return BeautifulSoup(html, "html.parser").find("table")
                now = time.monotonic()
                if challenge and not saw_challenge:
                    saw_challenge = True
                    deadline = now + CHALLENGE_WAIT
                if challenge and (self.pending or now >= deadline):
                    return None
                if now >= deadline:
                    self.pending = False
                    details = f"{title or 'بدون عنوان'} • {location}"
                    if status is not None:
                        details += f" • HTTP {status} (پاسخ اولیه)"
                    raise RuntimeError(f"جدول سریال‌های UIndex در صفحه پیدا نشد. {details}")
            await asyncio.sleep(min(0.5, max(0, deadline - time.monotonic())))

    async def fetch(self, notify, *, force=False):
        if not force and not self.pending and time.monotonic() < self.next_check:
            return self.releases
        self.releases = []
        proxy = ProxyManager.get_proxy_url()
        if not proxy:
            raise RuntimeError("برای پایش UIndex پروکسی V2Ray را در تنظیمات فعال کنید.")
        if not self.page or self.page.is_closed() or self.proxy != proxy:
            await self.close()
            self.driver = await async_playwright().start()
            self.context = await self.driver.chromium.launch_persistent_context(
                str(cfg.data_dir / "uindex-browser"), headless=False, proxy={"server": proxy}
            )
            self.proxy = proxy
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        status = None
        if not self.pending:
            try:
                response = await self.page.goto(URL, wait_until="domcontentloaded", timeout=45000)
            except BrowserError as exc:
                if any(code in str(exc) for code in (
                    "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
                    "ERR_SOCKS_CONNECTION_FAILED",
                )):
                    raise RuntimeError("اتصال به UIndex از طریق پروکسی برقرار نشد. وضعیت V2Ray و پورت پروکسی را بررسی کنید.") from exc
                raise
            status = response.status if response else None
        table = await self._wait_for_listing(status)
        if table is None:
            if not self.pending:
                await notify("پس از ۳۰ ثانیه، تأیید خودکار Cloudflare انجام نشد. برای ادامه پایش UIndex، تأیید را در پنجره مرورگر UIndex روی دستگاه ربات انجام دهید.")
            self.pending = True
            return []
        self.pending = False
        self.releases = parse_listing(table)
        self.next_check = time.monotonic() + 600
        return self.releases
