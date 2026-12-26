import io
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

from services.download_archives import download_groups, download_parts, extract_downloads


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def test_groups(self):
        urls = ["https://test/" + n for n in (
            "A%20B.part02.RAR?key=2", "c.z01", "movie.zip", "a%20b.part01.rar",
            "c.zip", "x.r00", "x.rar", "other.rar")]
        self.assertEqual(list(download_groups(urls)), [
            [urls[3], urls[0]], [urls[4], urls[1]], [urls[2]],
            [urls[6], urls[5]], [urls[7]]])

    async def test_missing(self):
        download = AsyncMock()
        for names in (["x.part1.rar", "x.part3.rar"], ["a.z01", "a.z02"],
                      ["a.zip.001", "a.zip.003"], ["x.r00", "x.r01"], ["x.part1.rar", "x.part01.rar"]):
            with self.assertRaises(ValueError):
                await download_parts(["https://test/"+n for n in names], Path("."), download, None)
        download.assert_not_awaited()

    async def test_split_zip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("folder/video.mkv", b"payload")
        data = buf.getvalue()
        pieces = {"https://test/movie.zip.002": data[16:], "https://test/movie.zip.001": data[:16]}

        async def download(link, directory, **kwargs):
            (directory / "generic.bin").write_bytes(pieces[link])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            await download_parts(next(download_groups(pieces)), root, download, None)
            extract_downloads(root)
            self.assertEqual((root / "folder/video.mkv").read_bytes(), b"payload")
            self.assertFalse(list(root.glob("movie*")))

    @unittest.skipUnless(Path(r"C:\Program Files\WinRAR\Rar.exe").exists(), "requires RAR CLI")
    def test_real_rar(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / "folder/video.mkv"
            file.parent.mkdir()
            data = os.urandom(220000)
            file.write_bytes(data)
            subprocess.run([r"C:\Program Files\WinRAR\Rar.exe", "a", "-v80k", "-m0",
                            "movie.rar", "folder"], cwd=root, check=True, capture_output=True, timeout=15)
            self.assertGreater(len(list(root.glob("*.rar"))), 1)
            file.unlink()
            extract_downloads(root)
            self.assertEqual(file.read_bytes(), data)
