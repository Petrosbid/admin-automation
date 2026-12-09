import uuid
from pathlib import Path


def rename_files_to(targets: list[Path], finals: list[Path]) -> list[Path]:
    if len(targets) != len(finals):
        raise ValueError('تعداد نام‌ها با فایل‌ها برابر نیست.')
    if len(set(finals)) != len(finals) or any(dst.exists() and dst not in targets for dst in finals):
        raise ValueError("فایلی با نام مقصد وجود دارد.")
    if any(not src.is_file() for src in targets):
        raise ValueError("یکی از فایل‌های انتخاب‌شده دیگر موجود نیست.")

    staged = []
    committed = []
    try:
        for src, dst in zip(targets, finals):
            if str(src) == str(dst):
                continue
            temp = src.with_name(f"_ren_tmp_{uuid.uuid4().hex}")
            src.rename(temp)
            staged.append((src, temp, dst))
        for src, temp, dst in staged:
            temp.rename(dst)
            committed.append((temp, dst))
    except OSError:
        # Move completed destinations aside before restoring overlapping source names.
        for temp, dst in reversed(committed):
            dst.rename(temp)
        for src, temp, dst in reversed(staged):
            temp.rename(src)
        raise
    return finals
