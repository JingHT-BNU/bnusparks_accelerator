#!/usr/bin/env python3
"""校内文件缓存淘汰（只删除公网已有完整副本的 synced 文件）。

安全规则：
- 绝不动 campus_to_public 尚未同步完成的唯一副本；
- 不动正在传输/待同步/错误状态；
- 不动置顶文件和最近 N 天上传文件；
- 优先删除访问时间最久、下载量最低的大文件；
- 删除前先移除 by-id 映射，已有 Nginx 打开句柄仍可完成当前请求。

环境变量同 scripts/accelerator_agent.py；额外：
  BNUSPARKS_ACCELERATOR_MAX_BYTES   缓存上限，例如 500GB / 500G
  BNUSPARKS_ACCELERATOR_KEEP_DAYS   最近保留天数，默认 14
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import time
import urllib.request
from pathlib import Path

PUBLIC = (os.environ.get("BNUSPARKS_PUBLIC_BASE_URL") or "").rstrip("/")
SECRET = os.environ.get("BNUSPARKS_ACCELERATOR_SECRET") or ""
MEDIA_ROOT = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_MEDIA_ROOT")
    or Path(__file__).resolve().parent.parent / "data" / "materials"
)
BY_ID = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_BY_ID")
    or MEDIA_ROOT.parent / "by-id"
)
EVICTED_STATE = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_EVICTED")
    or MEDIA_ROOT.parent / ".accelerator-evicted.json"
)


def load_evicted():
    try:
        return set(json.loads(EVICTED_STATE.read_text(encoding="utf-8")).get("ids") or [])
    except (OSError, ValueError, AttributeError):
        return set()


def save_evicted(ids):
    EVICTED_STATE.parent.mkdir(parents=True, exist_ok=True)
    temp = EVICTED_STATE.with_name(EVICTED_STATE.name + ".tmp")
    temp.write_text(json.dumps({"ids": sorted(ids)}), encoding="utf-8")
    temp.replace(EVICTED_STATE)


def parse_size(value):
    value = str(value or "").strip().upper()
    match = re.match(r"^(\d+)([KMGT]?)(I?B)?$", value)
    if not match:
        return 0
    number = int(match.group(1))
    unit = match.group(2)
    factor = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[unit]
    return number * factor


def manifest():
    request = urllib.request.Request(
        PUBLIC + "/api/internal/accelerator/manifest/",
        headers={"X-Accelerator-Secret": SECRET},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read().decode("utf-8")).get("rows") or []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-bytes", type=int, default=parse_size(os.environ.get("BNUSPARKS_ACCELERATOR_MAX_BYTES")))
    parser.add_argument("--keep-days", type=int, default=int(os.environ.get("BNUSPARKS_ACCELERATOR_KEEP_DAYS", "14")))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not PUBLIC or not SECRET:
        raise SystemExit("缺少 BNUSPARKS_PUBLIC_BASE_URL / BNUSPARKS_ACCELERATOR_SECRET")

    now = time.time()
    rows = manifest()
    total = 0
    candidates = []
    protected = 0
    for row in rows:
        path = MEDIA_ROOT / (row.get("file_path") or "")
        if not path.is_file():
            continue
        size = path.stat().st_size
        total += size
        if not row.get("file_on_public") or row.get("sync_state") != "synced":
            protected += 1
            continue
        if row.get("review_status") != "approved":
            protected += 1
            continue
        if row.get("is_pinned") or (row.get("download_count") or 0) >= 20:
            protected += 1
            continue
        created = (row.get("created_at") or "")[:10]
        try:
            created_ts = time.mktime(time.strptime(created, "%Y-%m-%d"))
        except (TypeError, ValueError):
            created_ts = 0
        if created_ts and now - created_ts < args.keep_days * 86400:
            protected += 1
            continue
        candidates.append((path.stat().st_atime, row.get("download_count") or 0, size, row))

    limit = args.max_bytes or int(0.9 * shutil.disk_usage(str(MEDIA_ROOT)).total)
    print(f"cache total={total} limit={limit} candidates={len(candidates)} protected={protected}")
    if total <= limit:
        return 0

    need = total - limit
    candidates.sort(key=lambda item: (item[0], item[1], -item[2]))
    removed = 0
    evicted = load_evicted()
    for _atime, _downloads, size, row in candidates:
        if removed >= need:
            break
        path = MEDIA_ROOT / row["file_path"]
        print(f"{'would remove' if args.dry_run else 'remove'} material={row['id']} size={size} path={row['file_path']}")
        if not args.dry_run:
            try:
                # by-id 链接带扩展名（42.pdf）；兼容旧版无扩展名链接。
                for pattern in (str(row["id"]), f"{row['id']}.*"):
                    for link in BY_ID.glob(pattern):
                        if link.exists() or link.is_symlink():
                            link.unlink()
                path.unlink()
            except OSError as exc:
                print(f"  failed: {exc}")
                continue
        evicted.add(str(row["id"]))
        removed += size
    if not args.dry_run:
        save_evicted(evicted)
    print(f"freed={removed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
