"""Run beside main.py to inspect FTP settings offline without printing secrets."""
import os
from pathlib import Path
from unittest.mock import patch


def main():
    inherited = set(os.environ)
    # ConfigManager normally creates media directories at import time.
    with patch.object(Path, "mkdir"):
        from core.config_loader import cfg
        from services.cuteftp_service import CuteFTPService

    path = cfg.config_path.with_name(".env")
    print("config", cfg.config_path, "dotenv", path, "exists", path.exists())
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            key = key.strip()
            if sep and key.startswith("FTP_"):
                if key in values:
                    print("Duplicate key", key)
                values[key] = value.strip().strip('"').strip("'")
    servers = CuteFTPService.get_servers()
    for item in cfg.get("ftp", "servers", []) or []:
        if not any(s["id"] == item.get("id") for s in servers):
            print("Inactive or incomplete", item.get("id"))
    for server in servers:
        sid = server["id"]
        legacy = any(s.get("id") == sid and s.get("use_legacy")
                     for s in cfg.get("ftp", "servers", []) or [])
        prefix = "FTP_" if legacy else f"FTP_{sid.upper()}_"
        domain = server["username"].rpartition("@")[2] or "(no domain)"
        print(sid, server["host"], server["port"], server["protocol"], "account domain", domain)
        for field in ("username", "password"):
            key = prefix + field.upper()
            status = "missing" if not values.get(key) else (
                "MATCH" if values[key] == server[field] else "MISMATCH")
            print(" ", key, "vs .env", status, "inherited", key in inherited)


if __name__ == "__main__":
    main()
