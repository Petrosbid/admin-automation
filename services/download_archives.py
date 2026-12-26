import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

from core.file_names import safe_basename
from services.subtitle_service import SubtitleService


def _volume(name):
    """Return family, base and sequence. Classic ZIP ends with the .zip file."""
    name = name.casefold()
    if m := re.fullmatch(r"(.+)\.part(\d{1,9})\.rar", name):
        return "part", m[1], int(m[2])
    if m := re.fullmatch(r"(.+\.(?:rar|zip))\.(\d{3,9})", name):
        return "split", m[1], int(m[2])
    if m := re.fullmatch(r"(.+)\.([rz])(\d{2,9})", name):
        return ("rar", m[1], int(m[3]) + 2) if m[2] == "r" else ("zip", m[1], int(m[3]))
    if m := re.fullmatch(r"(.+)\.(rar|zip)", name):
        return m[2], m[1], 1 if m[2] == "rar" else None


def _name(url):
    if not url.startswith(("http://", "https://")):
        return ""
    return safe_basename(unquote(urlsplit(url).path.rstrip("/").split("/")[-1]))


def download_groups(links):
    groups = {}
    for i, link in enumerate(links):
        part = _volume(_name(link))
        groups.setdefault(part[:2] if part else i, []).append(link)
    for group in groups.values():
        parts = [_volume(_name(link)) for link in group]
        standalone = parts[0] and (parts[0][0], parts[0][2]) in (("rar", 1), ("zip", None))
        if len(group) == 1 or (standalone and len(set(parts)) == 1):
            yield from ([link] for link in group)
        else:
            yield sorted(group, key=lambda link: _volume(_name(link))[2] or 0)


def _validate(parts):
    family, base, _ = parts[0]
    numbers = [p[2] for p in parts]
    if len(set(numbers)) != len(numbers):
        raise ValueError(f"پارت تکراری برای {base}")
    if family == "zip" and None not in numbers:
        raise ValueError(f"فایل پایانی {base}.zip موجود نیست")
    for expected, actual in enumerate(sorted(n for n in numbers if n is not None), 1):
        if actual != expected:
            raise ValueError(f"ترتیب پارت‌های {base} ناقص است. پارت مورد انتظار {expected}، دریافت‌شده {actual}")


async def download_parts(links, directory, download, progress):
    parts = [_volume(_name(link)) for link in links]
    _validate(parts)
    family, base, _ = parts[0]
    width = len(re.search(r"\d+(?=\.rar$|$)", _name(links[0]), re.I)[0]) if family == "part" else 3
    for i, (link, (_, _, number)) in enumerate(zip(links, parts), 1):
        if progress:
            progress(f"دانلود پارت {i} از {len(links)}")
        # Content-Disposition and signed URLs can produce unrelated local names.
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            await download(link, Path(temp), progress_callback=progress)
            files = [p for p in Path(temp).rglob("*") if p.is_file() and p.suffix != ".aria2"]
            if len(files) != 1 or not files[0].stat().st_size:
                raise RuntimeError(f"دانلود پارت {i} معتبر نیست")
            if family == "part":
                suffix = f".part{number:0{width}d}.rar"
            elif family == "split":
                suffix = f".{number:03d}"
            elif family == "rar":
                suffix = ".rar" if number == 1 else f".r{number-2:02d}"
            else:
                suffix = ".zip" if number is None else f".z{number:02d}"
            files[0].rename(directory / (base + suffix))


def extract_downloads(directory, progress=None):
    groups = {}
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        part = _volume(path.name)
        if part:
            groups.setdefault((path.parent, *part[:2]), []).append(path)
        elif path.suffix.lower() == ".7z":
            groups[path] = [path]

    for files in groups.values():
        first = files[0]
        part = _volume(first.name)
        if part:
            _validate([_volume(p.name) for p in files])
            files.sort(key=lambda p: _volume(p.name)[2] or 0)
            first = files[0]
        if progress:
            progress(f"در حال استخراج {first.name} ({len(files)} فایل)")
        with tempfile.TemporaryDirectory(dir=first.parent) as temp:
            source = first
            if part and part[0] == "split":
                source = Path(temp) / first.stem
                with source.open("xb") as dst:
                    for file in files:
                        with file.open("rb") as src:
                            shutil.copyfileobj(src, dst)
            options = {}
            if source == first and (len(files) > 1 or (part and part[0] == "part")):
                options["multipart"] = True
            SubtitleService.extract_archive(source, first.parent, False, False, **options)
        for file in files:
            file.unlink(missing_ok=True)
