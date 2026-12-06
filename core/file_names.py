import os
import re
from pathlib import Path


def safe_basename(raw: str | None, fallback: str = "") -> str:
    name = Path((raw or "").replace("\\", "/")).name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(". ")
    reserved = os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()
    if not name or reserved:
        return fallback
    return name
