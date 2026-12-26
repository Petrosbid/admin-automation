import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
import aiohttp
import gdown
from core.config_loader import cfg
from services.process_utils import managed_process
from core.file_names import safe_basename
from core.proxy_manager import ProxyManager
from core.queue_manager import set_download_file_name
from services.fileq_service import download_fileq, is_fileq_url


class _SafeQbtError(RuntimeError):
    """Only fixed diagnostics and numeric HTTP statuses, never URLs or response bodies."""


class _TorrentAlreadySubmittedError(RuntimeError):
    """The torrent was accepted by qBittorrent; do not fall back and start a duplicate download."""


def _http_host(target: str) -> str:
    try:
        url = urlsplit(target)
        return (url.hostname or "").rstrip(".") if url.scheme in {"http", "https"} else ""
    except ValueError:
        return ""


def is_filekeeper_url(target: str) -> bool:
    host = _http_host(target)
    return host == "filekeeper.net" or host.endswith(".filekeeper.net")


def is_edge_url(target: str) -> bool:
    return _http_host(target).startswith("edge")


def is_ipt_download(target: str) -> bool:
    try:
        url = urlsplit(target.strip())
    except ValueError:
        return False
    return (
        url.scheme == "https"
        and url.hostname in {"iptorrents.com", "www.iptorrents.com"}
        and not url.username
        and bool(re.search(r"(?i)(?:^/download(?:\.php)?(?:/|$)|\.torrent$)", url.path))
    )


def _local_torrent(target: str) -> Path | None:
    if target.lower().endswith(".torrent") and not target.lower().startswith(("http:", "https:", "magnet:")):
        path = Path(target)
        if path.is_file():
            return path
    return None


class DownloaderService:
    VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".ts", ".m4v", ".webm"}

    @staticmethod
    def _resolve_binary(config_key: str, exe_name: str, common_paths: list[str] = None) -> str:
        configured = cfg.get("paths", config_key)
        if configured and Path(configured).is_file():
            return str(Path(configured))

        in_path = shutil.which(exe_name)
        if in_path:
            return in_path

        for cp in (common_paths or []):
            if Path(cp).is_file():
                return cp

        return configured or exe_name

    @staticmethod
    def list_workspace_folders() -> list[Path]:
        """لیست کردن تمامی پوشه‌های فیلم/سریال موجود در Workspace"""
        workspace = Path(cfg.get("paths", "workspace_dir", "./workspace")).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        return sorted(
            [
                p for p in workspace.iterdir()
                if p.is_dir() and not p.name.startswith("_") and p.name != "browser_profile"
            ],
            key=lambda x: x.name.lower()
        )

    @staticmethod
    def create_movie_folders(movie_title: str) -> dict[str, Path]:
        """ساخت پوشه فیلم به همراه زیرپوشه‌های استاندارد SoftSub, Hardsub, srt"""
        workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
        safe_name = re.sub(r'[<>:"/\\|?*]', "", movie_title).strip().replace(" ", ".")
        safe_name = safe_basename(safe_name, "Media_Download")
        base_dir = workspace / safe_name

        folders = {
            "base": base_dir,
            "softsub": base_dir / "SoftSub",
            "hardsub": base_dir / "Hardsub",
            "sub": base_dir / "srt",
        }
        for p in folders.values():
            p.mkdir(parents=True, exist_ok=True)
        return folders

    @classmethod
    def find_video_files(cls, directory: Path, recursive: bool = True) -> list[Path]:
        """پیدا کردن فایل‌های ویدئویی موجود در پوشه"""
        if not directory.exists():
            return []
        iterator = directory.rglob("*") if recursive else directory.iterdir()
        videos = [
            f for f in iterator
            if f.is_file()
               and f.suffix.lower() in cls.VIDEO_EXTENSIONS
               and not f.name.startswith("_temp_")
        ]
        return sorted(videos, key=lambda f: f.stat().st_size, reverse=True)

    @staticmethod
    def is_torrent_target(target: str) -> bool:
        t_low = target.lower().strip()
        if t_low.startswith("magnet:?") or is_ipt_download(target):
            return True
        if t_low.split("?")[0].endswith(".torrent"):
            return True
        try:
            p = Path(target)
            if p.is_file() and p.suffix.lower() == ".torrent":
                return True
        except OSError:
            pass
        return False

    @classmethod
    async def download(
            cls,
            url_or_magnet: str,
            dest_dir: Path,
            progress_callback: Callable[[str], None] = None,
            *, private_torrent: bool = False,
    ) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = url_or_magnet.strip()
        url_lower = target.lower()

        local = _local_torrent(target)
        # A private .torrent contains the bencoded private=1 flag. Err on the
        # side of keeping data if the same marker also occurs in another field.
        if private_torrent or is_ipt_download(target) or (local and b"7:privatei1e" in local.read_bytes()):
            return await cls._download_private_torrent(target, dest_dir, progress_callback)

        # aria2 only receives HTTP proxies, so it would bypass SOCKS5.
        if is_filekeeper_url(target) or is_edge_url(target):
            return await cls._download_http_direct(target, dest_dir, progress_callback, require_proxy=True)

        if is_fileq_url(target):
            return await download_fileq(target, dest_dir, progress_callback)

        if cls.is_torrent_target(target):
            try:
                return await cls._download_qbt_webui_api(target, dest_dir, progress_callback)
            except _TorrentAlreadySubmittedError:
                raise
            except Exception as webui_err:
                logging.warning(f"qBittorrent WebUI API fallback ({webui_err}), trying qbt.exe / aria2c...")

            qbt_bin = cls._resolve_binary("qbt_bin", "qbt.exe", [r"C:\Tools\qbt\qbt.exe"])
            if Path(qbt_bin).is_file():
                try:
                    return await cls._download_qbt_cli(qbt_bin, target, dest_dir, progress_callback)
                except _TorrentAlreadySubmittedError:
                    raise
                except Exception as qbt_err:
                    logging.warning(f"qbt.exe failed ({qbt_err}), falling back to aria2c...")

            return await cls._download_aria2(target, dest_dir, progress_callback)

        elif "drive.google.com" in url_lower:
            return await cls._download_gdrive(target, dest_dir, progress_callback)
        elif "mega.nz" in url_lower:
            return await cls._download_mega(target, dest_dir, progress_callback)
        else:
            try:
                return await cls._download_aria2(target, dest_dir, progress_callback)
            except Exception as aria_err:
                logging.warning(f"aria2c failed ({aria_err}), falling back to direct HTTP stream download...")
                return await cls._download_http_direct(target, dest_dir, progress_callback)

    @classmethod
    async def _download_private_torrent(cls, target: str, dest_dir: Path, progress_callback) -> Path:
        # qBittorrent owns this directory. The pipeline can freely modify or
        # discard its separate working copy, even on cancellation or rejection.
        seed_dir = cfg.data_dir / "_seeding" / uuid.uuid4().hex
        seed_dir.mkdir(parents=True)
        try:
            await cls._download_qbt_webui_api(target, seed_dir, progress_callback, keep_seeding=True)
        except Exception as exc:
            # Never pass a private link to a command line or a non-seeding fallback.
            tracking = isinstance(exc, _TorrentAlreadySubmittedError)
            cause = exc.__cause__ if tracking and exc.__cause__ else exc
            detail = str(cause) if isinstance(cause, _SafeQbtError) else type(cause).__name__
            if tracking:
                detail = f"پیگیری پس از ارسال تورنت: {detail}"
            raise RuntimeError(f"دانلود خصوصی با qBittorrent WebUI ناموفق بود. ({detail})") from None
        finally:
            # Only an empty directory from a failed/cancelled submission can go.
            with suppress(OSError):
                seed_dir.rmdir()
        if progress_callback:
            progress_callback("دانلود کامل شد. در حال کپی برای پردازش؛ سید در qBittorrent ادامه دارد.")
        copying = asyncio.create_task(asyncio.to_thread(
            shutil.copytree, seed_dir, dest_dir, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("*.!qB", ".*.parts"),
        ))
        try:
            await asyncio.shield(copying)
        except asyncio.CancelledError:
            # A filesystem worker cannot be cancelled mid-write. Do not let
            # the pipeline remove its staging directory while it is still busy.
            with suppress(OSError):
                await copying
            raise
        return dest_dir

    @staticmethod
    async def _run_qbt_download(dest_dir, list_torrents, add, remove, progress_callback, *, keep_seeding=False):
        """Track only a new torrent in this job's private staging directory."""
        dest_key = os.path.normcase(os.path.normpath(str(dest_dir.resolve())))
        before = {item["hash"].casefold() for item in await list_torrents()}
        matched_hash = None

        async def find_new():
            candidates = [
                item for item in await list_torrents()
                if item.get("hash") and item["hash"].casefold() not in before
                and item.get("save_path")
                and os.path.normcase(os.path.normpath(item["save_path"])) == dest_key
            ]
            return candidates[0] if len(candidates) == 1 else None

        async def cancel_download():
            # The add request may already have reached qBittorrent even if we
            # were cancelled before receiving its response or seeing the hash.
            nonlocal matched_hash
            async with asyncio.timeout(90 if not matched_hash else 10):
                while True:
                    try:
                        if matched_hash and keep_seeding:
                            item = next((t for t in await list_torrents() if t["hash"] == matched_hash), None)
                            if not item or float(item.get("progress", 0)) >= 1:
                                return
                        elif not matched_hash:
                            item = await find_new()
                            if item:
                                if keep_seeding and float(item.get("progress", 0)) >= 1:
                                    return
                                matched_hash = item["hash"]
                        if matched_hash:
                            await remove(matched_hash, True)
                            return
                    except Exception:
                        logging.warning("qBittorrent cancellation failed, retrying", exc_info=True)
                    await asyncio.sleep(.5)

        try:
            await add()
            try:
                deadline = time.monotonic() + 90
                while (item := await find_new()) is None:
                    if time.monotonic() >= deadline:
                        raise _SafeQbtError("شناسه یکتای تورنت در پوشه اختصاصی دانلود پیدا نشد.")
                    await asyncio.sleep(2)

                matched_hash = item["hash"]
                while item is not None:
                    name = str(item.get("name") or "")
                    set_download_file_name(name)
                    progress = float(item.get("progress", 0)) * 100
                    speed = float(item.get("dlspeed", 0)) / (1024 * 1024)
                    if progress_callback:
                        progress_callback(f"{progress:.1f}% | سرعت: {speed:.2f} MB/s ({name[:25]})")
                    if (progress >= 100 and not item.get("amount_left")
                            and item.get("state") not in {"moving", "checkingUP", "checkingDL", "checkingResumeData"}):
                        if keep_seeding:
                            return dest_dir
                        await remove(matched_hash, False)
                        break
                    await asyncio.sleep(3)
                    item = next((t for t in await list_torrents()
                                 if t["hash"].casefold() == matched_hash.casefold()), None)
                if item is None:
                    raise _SafeQbtError("تورنت پیش از تأیید تکمیل دانلود از qBittorrent حذف شد.")
            except Exception as exc:
                # A fallback after submission would start a second download.
                raise _TorrentAlreadySubmittedError(
                    f"تورنت به qBittorrent تحویل شد اما در پیگیری دانلود خطا رخ داد: {exc}"
                ) from exc
        except asyncio.CancelledError:
            try:
                await cancel_download()
            except TimeoutError:
                logging.error("Could not confirm qBittorrent cancellation for %s", dest_dir)
            raise
        return dest_dir

    @classmethod
    async def _download_qbt_webui_api(
            cls, target: str, dest_dir: Path, progress_callback: Callable[[str], None] = None,
            *, keep_seeding: bool = False,
    ) -> Path:
        settings = cfg.get("qbittorrent") or {}
        base = str(settings.get("webui_url", "http://127.0.0.1:8080")).rstrip("/") + "/api/v2"
        timeout = aiohttp.ClientTimeout(total=30)
        # qBittorrent commonly serves its SID cookie from a loopback IP.
        async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
            login = await session.post(f"{base}/auth/login", data={
                "username": settings.get("username", "admin"),
                "password": settings.get("password", "adminpassword"),
            })
            if login.status not in (200, 204):
                raise _SafeQbtError(f"qBittorrent login failed (HTTP {login.status})")
            if login.status == 200 and (await login.text()).strip() == "Fails.":
                raise _SafeQbtError(f"qBittorrent rejected login (HTTP {login.status}, Fails.)")

            async def list_torrents():
                response = await session.get(f"{base}/torrents/info")
                if response.status != 200:
                    raise _SafeQbtError(f"qBittorrent info HTTP {response.status}")
                items = await response.json()
                if not isinstance(items, list):
                    raise _SafeQbtError("Invalid qBittorrent torrent list")
                return items

            data = aiohttp.FormData()
            data.add_field("savepath", str(dest_dir.resolve()))
            data.add_field("sequentialDownload", "true")
            data.add_field("firstLastPiecePrio", "true")
            if keep_seeding:
                for field in ("ratioLimit", "seedingTimeLimit", "inactiveSeedingTimeLimit"):
                    data.add_field(field, "-1")
                for field in ("autoTMM", "stopped", "paused", "useDownloadPath"):
                    data.add_field(field, "false")
            if path := _local_torrent(target):
                data.add_field("torrents", path.read_bytes(), filename=path.name,
                               content_type="application/x-bittorrent")
            else:
                data.add_field("urls", target)

            async def add():
                response = await session.post(f"{base}/torrents/add", data=data)
                if response.status not in (200, 202, 204):
                    raise _SafeQbtError(f"qBittorrent add failed (HTTP {response.status})")
                if response.status != 204 and (await response.text()).strip() == "Fails.":
                    raise _SafeQbtError(f"qBittorrent rejected add (HTTP {response.status}, Fails.)")

            async def remove(torrent_hash, delete_files):
                response = await session.post(f"{base}/torrents/delete", data={
                    "hashes": torrent_hash, "deleteFiles": "true" if delete_files else "false",
                })
                if response.status not in (200, 204):
                    raise _SafeQbtError(f"qBittorrent delete HTTP {response.status}")
                await response.read()

            return await cls._run_qbt_download(
                dest_dir, list_torrents, add, remove, progress_callback, keep_seeding=keep_seeding,
            )

    @classmethod
    async def _download_qbt_cli(
            cls, qbt_bin: str, target: str, dest_dir: Path, progress_callback: Callable[[str], None] = None
    ) -> Path:
        settings = cfg.get("qbittorrent") or {}
        auth_args = []
        for key, option in (("webui_url", "--url"), ("username", "--username"), ("password", "--password")):
            if settings.get(key):
                auth_args.extend([option, settings[key]])

        async def run(*args):
            async with managed_process(
                qbt_bin, "torrent", *args, *auth_args,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            ) as proc:
                stdout, _ = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"qbt {args[0]} failed (exit {proc.returncode})")
            return stdout

        async def list_torrents():
            items = json.loads(await run("list", "--format", "json"))
            if not isinstance(items, list):
                raise RuntimeError("Invalid qbt torrent list")
            return items

        async def add():
            local = target.lower().endswith(".torrent") and Path(target).is_file()
            await run("add", "file" if local else "url", str(Path(target).resolve()) if local else target,
                      "--folder", str(dest_dir.resolve()), "--sequential", "--first-last-prio")

        async def remove(torrent_hash, delete_files):
            flags = ["--with-files"] if delete_files else []
            await run("delete", torrent_hash, *flags)

        return await cls._run_qbt_download(dest_dir, list_torrents, add, remove, progress_callback)

    @classmethod
    async def _download_aria2(
            cls,
            target: str,
            dest_dir: Path,
            progress_callback: Callable[[str], None] = None
    ) -> Path:
        aria2_bin = cls._resolve_binary(
            "aria2c_bin",
            "aria2c.exe",
            [r"C:\Tools\aria2\aria2c.exe", r"C:\Program Files\aria2\aria2c.exe"]
        )
        cmd = [
            aria2_bin,
            f"--dir={dest_dir.resolve()}",
            "--seed-time=0",
            "--max-connection-per-server=16",
            "--split=16",
            "--continue=true",
            "--check-certificate=false",
            "--summary-interval=2",
        ]
        proxy_url = ProxyManager.get_proxy_url()
        if proxy_url and proxy_url.startswith("http"):
            cmd.append(f"--all-proxy={proxy_url}")

        cmd.append(target)

        async with managed_process(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT
        ) as proc:
            last_err_lines = []
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    last_err_lines.append(text)
                    if len(last_err_lines) > 10:
                        last_err_lines.pop(0)
                if ("%" in text or "[#" in text) and progress_callback:
                    progress_callback(text[:70])

            await proc.wait()
        if proc.returncode != 0:
            err_detail = " | ".join(last_err_lines[-3:])
            raise RuntimeError(f"Aria2c Exit {proc.returncode}: {err_detail}")

        return dest_dir

    @staticmethod
    async def _download_http_direct(
            url: str,
            dest_dir: Path,
            progress_callback: Callable[[str], None] = None,
            *, require_proxy: bool = False,
    ) -> Path:
        edge = is_edge_url(url)
        connector = ProxyManager.get_aiohttp_connector()
        timeout = None
        if require_proxy:
            if connector is None:
                source = _http_host(url) if edge else "Filekeeper"
                raise RuntimeError(f"برای دانلود از {source} پروکسی HTTP یا SOCKS5 را در تنظیمات فعال کنید.")
            # Large videos can exceed aiohttp's default five-minute total timeout.
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                filename = safe_basename(url.split("?")[0].rstrip("/").split("/")[-1], "downloaded_video.mkv")
                if edge:
                    # Signed edge paths can be opaque tokens longer than a Windows filename.
                    if disposition := resp.content_disposition:
                        filename = safe_basename(disposition.filename, filename)
                    if len(filename.encode("utf-8")) > 240:
                        filename = f"download_{uuid.uuid4().hex[:12]}.mkv"
                if "." not in filename:
                    filename += ".mkv"
                out_file = dest_dir / filename
                set_download_file_name(out_file.name)
                total = int(resp.headers.get("Content-Length", 0))
                downloaded = 0
                last_report = 0.0

                with open(out_file, "wb") as f:
                    async for chunk in resp.content.iter_chunked(1024 * 256):
                        f.write(chunk)
                        downloaded += len(chunk)
                        now = time.time()
                        if progress_callback and (now - last_report >= 2.0):
                            last_report = now
                            if total > 0:
                                pct = (downloaded / total) * 100
                                progress_callback(f"{pct:.1f}% ({downloaded / (1024 * 1024):.1f} MB)")
                            else:
                                progress_callback(f"{downloaded / (1024 * 1024):.1f} MB دانلود شد...")

        return dest_dir

    @staticmethod
    async def _download_gdrive(
            gdrive_url: str,
            dest_dir: Path,
            progress_callback: Callable[[str], None] = None
    ) -> Path:
        if progress_callback:
            progress_callback("در حال دانلود از Google Drive...")

        proxy_url = ProxyManager.get_proxy_url()

        def _sync_gdown():
            if "/folders/" in gdrive_url:
                gdown.download_folder(url=gdrive_url, output=str(dest_dir), quiet=False, proxy=proxy_url)
            else:
                gdown.download(url=gdrive_url, output=str(dest_dir) + os.sep, quiet=False, proxy=proxy_url)

        await asyncio.to_thread(_sync_gdown)
        return dest_dir

    @classmethod
    async def _download_mega(
            cls,
            mega_url: str,
            dest_dir: Path,
            progress_callback: Callable[[str], None] = None
    ) -> Path:
        megadl_bin = cls._resolve_binary(
            "megadl_bin",
            "megatools.exe",
            [r"C:\Tools\megatools\megatools.exe", r"C:\Tools\megatools\megadl.exe"]
        )
        cmd = (
            [megadl_bin, "dl", "--path", str(dest_dir)]
            if "megatools" in megadl_bin.lower()
            else [megadl_bin, "--path", str(dest_dir)]
        )
        proxy_url = ProxyManager.get_proxy_url()
        if proxy_url:
            cmd.extend(["--proxy", proxy_url])
        cmd.append(mega_url)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT
        )

        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if "%" in text and progress_callback:
                progress_callback(text)

        await proc.wait()
        if proc.returncode != 0:
            raise RuntimeError("خطا در دانلود از Mega.nz")
        return dest_dir
