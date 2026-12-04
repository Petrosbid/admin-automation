import time

from bs4 import BeautifulSoup
from patchright.async_api import async_playwright
from patchright.async_api import TimeoutError as BrowserTimeoutError

from core.config_loader import cfg
from core.proxy_manager import ProxyManager


URL = "https://uindex.org/search.php?c=2"


def parse_listing(table):
    releases = []
    for row in table.select("tr"):
        title = row.select_one('a[href^="/details.php?id="]')
        magnet = row.select_one('a[href^="magnet:?xt="]')
        if not title or not magnet:
            continue
        cell = row.select_one("td.sr-col-seeders")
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
        if not self.pending:
            await self.page.goto(URL, wait_until="domcontentloaded", timeout=45000)
        try:
            await self.page.locator("table.sr-table").first.wait_for(state="attached", timeout=10000)
        except BrowserTimeoutError:
            pass  # Inspect the current document after allowing automatic redirects to finish.
        soup = BeautifulSoup(await self.page.content(), "html.parser")
        table = soup.select_one("table.sr-table")
        if table is None:
            challenge = soup.select_one("#challenge-form, #challenge-running, iframe[src*='challenges.cloudflare.com/']")
            title = soup.title.get_text(strip=True).lower() if soup.title else ""
            if challenge or "just a moment" in title or "security verification" in title:
                if not self.pending:
                    await notify("برای ادامه پایش UIndex، تأیید Cloudflare را در پنجره مرورگر UIndex روی دستگاه ربات انجام دهید.")
                self.pending = True
                return []
            self.pending = False
            raise RuntimeError("جدول سریال‌های UIndex در صفحه پیدا نشد.")
        self.pending = False
        self.releases = parse_listing(table)
        self.next_check = time.monotonic() + 600
        return self.releases
