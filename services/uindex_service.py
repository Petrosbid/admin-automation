import asyncio
import logging
import os
import subprocess
import time
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from bs4 import BeautifulSoup
from patchright.async_api import Error as BrowserError
from patchright.async_api import async_playwright
from patchright.async_api import TimeoutError as BrowserTimeoutError

from core.config_loader import cfg
from core.proxy_manager import ProxyManager
from services.process_utils import managed_process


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


async def _solver_ready(client):
    try:
        async with client.get("/", timeout=3, allow_redirects=False) as response:
            response.raise_for_status()
            info = await response.json()
    except aiohttp.ClientConnectorError:
        return False
    if not isinstance(info, dict) or "FlareSolverr" not in str(info.get("msg")):
        raise RuntimeError("Unexpected service on the FlareSolverr port")
    return True


def _track_solver_children(stack, pid):
    """Include Chromium and its driver in cleanup if a request is cancelled or times out."""
    if os.name != "nt":
        return
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, "")
    stack.callback(job.Close)
    info_class = win32job.JobObjectExtendedLimitInformation
    limits = win32job.QueryInformationJobObject(job, info_class)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, info_class, limits)
    handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
    try:
        win32job.AssignProcessToJobObject(job, handle)
    finally:
        handle.Close()


async def _fetch_with_flaresolverr(proxy):
    port = int(cfg.get("uindex", "flaresolverr_port", 8191))
    timeout = aiohttp.ClientTimeout(total=70, sock_connect=3)
    async with aiohttp.ClientSession(f"http://127.0.0.1:{port}", timeout=timeout) as client, AsyncExitStack() as stack:
        # A running instance may belong to Prowlarr. Only stop a process we started.
        if not await _solver_ready(client):
            exe = Path(cfg.get("paths", "flaresolverr_bin", "tools/flaresolverr/flaresolverr.exe"))
            exe = (cfg.config_path.parent / exe).resolve()
            if not exe.is_file():
                raise FileNotFoundError(exe)
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("TELEGRAM_", "FTP_", "QBITTORRENT_"))}
            env.update(HOST="127.0.0.1", PORT=str(port), LOG_LEVEL="warning")
            proc = await stack.enter_async_context(managed_process(
                str(exe), cwd=exe.parent,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ))
            _track_solver_children(stack, proc.pid)
            # First start can include downloading the matching Chrome driver.
            async with asyncio.timeout(90):
                while not await _solver_ready(client):
                    if proc.returncode is not None:
                        raise RuntimeError("FlareSolverr exited during startup")
                    await asyncio.sleep(0.5)

        payload = {"cmd": "request.get", "url": URL, "proxy": {"url": proxy}, "maxTimeout": 60000}
        async with client.post("/v1", json=payload, allow_redirects=False) as response:
            response.raise_for_status()
            data = await response.json()

    solution = data.get("solution") if isinstance(data, dict) and data.get("status") == "ok" else None
    if not isinstance(solution, dict) or solution.get("status") != 200:
        raise RuntimeError("FlareSolverr did not return a successful response")
    html = solution.get("response")
    if not isinstance(html, str) or urlsplit(solution.get("url") or URL).hostname != urlsplit(URL).hostname:
        raise RuntimeError("Unexpected UIndex response")
    doc = BeautifulSoup(html, "html.parser")
    table = doc.select_one(TABLE_SELECTOR)
    if table is None:
        row = doc.select_one('tr:has(a[href^="/details.php?id="]):has(a[href^="magnet:?xt="])')
        table = row.find_parent("table") if row else None
    if table is None:
        raise RuntimeError("Missing UIndex listing in FlareSolverr response")
    return table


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
        if table is None and not self.pending:
            try:
                table = await _fetch_with_flaresolverr(proxy)
            except Exception as exc:
                # The optional solver (including Windows process setup) must not block manual approval.
                logging.warning("UIndex: FlareSolverr failed (%s), checking browser again", type(exc).__name__)
                # The original page may have finished verification while the solver ran.
                self.pending = True
                table = await self._wait_for_listing(status)
                if table is None:
                    await notify("تأیید خودکار UIndex با FlareSolverr انجام نشد. لطفاً Cloudflare را در پنجره مرورگر UIndex روی دستگاه ربات تأیید کنید.")
        if table is None:
            return []
        self.pending = False
        self.releases = parse_listing(table)
        self.next_check = time.monotonic() + 600
        return self.releases
