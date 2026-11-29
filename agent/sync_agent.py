#!/usr/bin/env python3
"""BNU Sparks 校内文件镜像 agent（公网 → 校内，仅下载）。

- 轮询公网任务列表，下载已过审文件到本地并校验 SHA-256；
- 维护 ``by-id/<id>.<ext>`` 符号链接，供 Nginx ``/f/<ticket>`` 直接读本地文件；
- 定期按 manifest 对账：补齐缺失文件、移除失效链接、清理孤儿副本；
- 不处理上传、不处理预览、不建立长连接。

必需环境变量：
  BNUSPARKS_PUBLIC_BASE_URL     公网主站，例如 https://bnusparks.cn
  BNUSPARKS_ACCELERATOR_SECRET  与公网共享的内部密钥

可选环境变量：
  BNUSPARKS_ACCELERATOR_MEDIA_ROOT   默认 /srv/bnusparks/materials
  BNUSPARKS_ACCELERATOR_BY_ID        默认 <media_root>/../by-id
  BNUSPARKS_ACCELERATOR_POLL_INTERVAL 轮询秒数，默认 10
  BNUSPARKS_ACCELERATOR_RECONCILE_INTERVAL 对账秒数，默认 600
  BNUSPARKS_ACCELERATOR_ORPHAN_GRACE 孤儿文件宽限秒数，默认 3600
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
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
MANIFEST_STATE = MEDIA_ROOT.parent / ".accelerator-manifest.etag"
MANIFEST_ROWS = MEDIA_ROOT.parent / ".accelerator-manifest.json"
ORPHAN_STATE = MEDIA_ROOT.parent / ".accelerator-orphans.json"

POLL_INTERVAL = max(3, int(os.environ.get("BNUSPARKS_ACCELERATOR_POLL_INTERVAL", "10")))
RECONCILE_INTERVAL = max(
    POLL_INTERVAL, int(os.environ.get("BNUSPARKS_ACCELERATOR_RECONCILE_INTERVAL", "600"))
)
ORPHAN_GRACE_SECONDS = max(
    300, int(os.environ.get("BNUSPARKS_ACCELERATOR_ORPHAN_GRACE", "3600"))
)
PROGRESS_BYTES = max(1024 * 1024, int(os.environ.get("BNUSPARKS_ACCELERATOR_PROGRESS_BYTES", str(5 * 1024 * 1024))))
PROGRESS_SECONDS = max(2.0, float(os.environ.get("BNUSPARKS_ACCELERATOR_PROGRESS_SECONDS", "10")))


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def api(path, method="GET", payload=None, timeout=60):
    if not PUBLIC or not SECRET:
        raise RuntimeError("BNUSPARKS_PUBLIC_BASE_URL / BNUSPARKS_ACCELERATOR_SECRET 未配置")
    url = PUBLIC + path
    data = None
    headers = {"X-Accelerator-Secret": SECRET}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            if not body:
                return {}
            return json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (TypeError, ValueError):
            parsed = {"ok": False, "error": f"HTTP {exc.code}"}
        raise RuntimeError(parsed.get("error") or f"HTTP {exc.code}") from exc


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_evicted():
    try:
        return set(json.loads(EVICTED_STATE.read_text(encoding="utf-8")).get("ids") or [])
    except (OSError, ValueError, AttributeError):
        return set()


def save_evicted(ids):
    try:
        EVICTED_STATE.parent.mkdir(parents=True, exist_ok=True)
        temp = EVICTED_STATE.with_name(EVICTED_STATE.name + ".tmp")
        temp.write_text(json.dumps({"ids": sorted(ids)}), encoding="utf-8")
        temp.replace(EVICTED_STATE)
    except OSError:
        pass


def _atomic_json_write(path, payload):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
    except OSError:
        pass


def _load_manifest_etag():
    try:
        return MANIFEST_STATE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _load_manifest_rows():
    try:
        data = json.loads(MANIFEST_ROWS.read_text(encoding="utf-8"))
        rows = data.get("rows")
        return rows if isinstance(rows, list) else None
    except (OSError, ValueError, AttributeError):
        return None


def fetch_manifest(force=False):
    """拉取 manifest；304 时优先使用上次缓存的 rows。"""
    etag = "" if force else _load_manifest_etag()
    request = urllib.request.Request(
        PUBLIC + "/api/internal/accelerator/manifest/",
        headers={
            "X-Accelerator-Secret": SECRET,
            **({"If-None-Match": etag} if etag else {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            if response.status == 304:
                rows = _load_manifest_rows()
                return rows if rows is not None else fetch_manifest(force=True)
            payload = json.loads(response.read().decode("utf-8"))
            rows = payload.get("rows") or []
            new_etag = response.headers.get("ETag", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            rows = _load_manifest_rows()
            return rows if rows is not None else fetch_manifest(force=True)
        raise
    _atomic_json_write(MANIFEST_ROWS, {"rows": rows})
    if new_etag:
        try:
            MANIFEST_STATE.parent.mkdir(parents=True, exist_ok=True)
            MANIFEST_STATE.write_text(new_etag, encoding="utf-8")
        except OSError:
            pass
    return rows


def storage_name(material_id, file_path):
    """by-id 存储名带扩展名：Nginx 由内部 URI 后缀推导 Content-Type。"""
    ext = Path(file_path).suffix.lower().lstrip(".")
    if not re.fullmatch(r"[a-z0-9]{1,10}", ext or ""):
        ext = ""
    return f"{material_id}{('.' + ext) if ext else ''}"


def _clear_links(material_id):
    for pattern in (str(material_id), f"{material_id}.*"):
        for stale in BY_ID.glob(pattern):
            try:
                if stale.exists() or stale.is_symlink():
                    stale.unlink()
            except OSError:
                pass


def ensure_link(material_id, file_path):
    BY_ID.mkdir(parents=True, exist_ok=True)
    target = MEDIA_ROOT / file_path
    if not target.is_file():
        _clear_links(material_id)
        return False
    link = BY_ID / storage_name(material_id, file_path)
    rel = os.path.relpath(target, BY_ID)
    if link.is_symlink() and os.readlink(link) == rel:
        return True
    _clear_links(material_id)
    link.symlink_to(rel)
    return True


def remove_link(material_id):
    _clear_links(material_id)


# ── HTTP 下载 ──────────────────────────────────────────────────

def _http_conn():
    parsed = urllib.parse.urlparse(PUBLIC)
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(
            parsed.hostname, parsed.port or 443, timeout=120,
            context=ssl.create_default_context(),
        )
    return http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=120)


def _public_path(path):
    parsed = urllib.parse.urlparse(PUBLIC)
    return (parsed.path.rstrip("/") + path) or path


def _progress(task_id, done):
    try:
        api(f"/api/internal/accelerator/tasks/{task_id}/progress/",
            "POST", {"bytes_done": done}, timeout=20)
    except Exception as exc:
        log(f"progress report failed task={task_id}: {exc}")


def http_download(task_id, material_id, local, total_bytes):
    """下载公网源文件到 local，返回 (sha256, 字节数)。"""
    connection = _http_conn()
    try:
        connection.request(
            "GET",
            _public_path(f"/api/internal/accelerator/files/{material_id}/source/"),
            headers={"X-Accelerator-Secret": SECRET},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"公网下载失败 HTTP {response.status}")
        declared = int(response.getheader("Content-Length") or total_bytes or 0)
        local.parent.mkdir(parents=True, exist_ok=True)
        temp = local.with_name(f".{local.name}.{os.getpid()}.syncing")
        digest = hashlib.sha256()
        done = 0
        last_bytes = 0
        last_time = time.monotonic()
        try:
            with open(temp, "wb") as handle:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    # 节流：每 5–10MB 或每 10 秒上报一次，减少 SQLite 写。
                    if done - last_bytes >= PROGRESS_BYTES or now - last_time >= PROGRESS_SECONDS:
                        _progress(task_id, done)
                        last_bytes = done
                        last_time = now
            temp.replace(local)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
        return digest.hexdigest(), done
    finally:
        connection.close()


# ── 任务处理 ──────────────────────────────────────────────────

def process_tasks():
    try:
        result = api("/api/internal/accelerator/tasks/?status=active&limit=20")
    except Exception as exc:
        log(f"fetch tasks failed: {exc}")
        return 0
    processed = 0
    for task in (result.get("data") or {}).get("tasks", []):
        task_id = task.get("id")
        material_id = task.get("material_id")
        direction = task.get("direction")
        path = task.get("file_path") or ""
        total = int(task.get("total_bytes") or 0)
        expected = (task.get("sha256") or "").lower()
        if not task_id or not material_id or not path:
            continue
        if direction != "public_to_campus":
            log(f"skip unexpected direction={direction} task={task_id}")
            continue
        try:
            api(f"/api/internal/accelerator/tasks/{task_id}/start/", "POST", {})
        except Exception as exc:
            log(f"claim failed task={task_id}: {exc}")
            continue
        try:
            local = MEDIA_ROOT / path
            local.parent.mkdir(parents=True, exist_ok=True)
            digest = sha256(local) if local.is_file() else ""
            if not (expected and digest == expected):
                digest, _size = http_download(task_id, material_id, local, total)
            try:
                os.chmod(local, 0o644)
            except OSError:
                pass
            if expected and digest != expected:
                raise RuntimeError("SHA-256 校验失败")
            ensure_link(material_id, path)
            evicted = load_evicted()
            if str(material_id) in evicted:
                evicted.discard(str(material_id))
                save_evicted(evicted)
            api(f"/api/internal/accelerator/tasks/{task_id}/complete/", "POST", {
                "success": True, "sha256": digest,
            }, timeout=120)
            log(f"synced task={task_id} material={material_id}")
            processed += 1
        except Exception as exc:
            log(f"sync failed task={task_id} material={material_id}: {exc}")
            try:
                api(f"/api/internal/accelerator/tasks/{task_id}/complete/", "POST", {
                    "success": False, "error": str(exc)[:500],
                }, timeout=30)
            except Exception as report_exc:
                log(f"report failure failed task={task_id}: {report_exc}")
    return processed


# ── 对账与孤儿清理 ────────────────────────────────────────────

def load_orphans():
    try:
        data = json.loads(ORPHAN_STATE.read_text(encoding="utf-8"))
        mapping = data.get("files")
        return dict(mapping) if isinstance(mapping, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def save_orphans(mapping):
    _atomic_json_write(ORPHAN_STATE, {"files": mapping})


def gc_orphans(expected_paths):
    """删除 manifest 中已不存在的本地副本（带宽限期，避免误删临界文件）。"""
    if not MEDIA_ROOT.is_dir():
        return 0
    now = time.time()
    orphans = load_orphans()
    removed = 0
    for path in MEDIA_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(MEDIA_ROOT)
        if rel.parts and rel.parts[0] == "trash":
            continue
        if path.suffix in (".uploading", ".part", ".tmp", ".syncing"):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        key = rel.as_posix()
        if resolved in expected_paths:
            orphans.pop(key, None)
            continue
        first_seen = orphans.get(key)
        if first_seen is None:
            orphans[key] = now
            continue
        if now - float(first_seen) < ORPHAN_GRACE_SECONDS:
            continue
        try:
            path.unlink()
            removed += 1
            log(f"removed orphan {key}")
        except OSError as exc:
            log(f"remove orphan failed {key}: {exc}")
            continue
        orphans.pop(key, None)
    save_orphans(orphans)
    return removed


def reconcile():
    """按公网 manifest 校验本地文件，维护 by-id 映射并清理孤儿。"""
    rows = fetch_manifest()
    expected_ids = set()
    expected_paths = set()
    expected_links = set()
    repaired = 0
    for row in rows:
        material_id = row.get("id")
        path = row.get("file_path") or ""
        if not material_id or not path:
            continue
        # 只有已过审资料会镜像；未过审/驳回的旧副本走孤儿清理。
        if row.get("review_status") != "approved":
            continue
        expected_ids.add(str(material_id))
        expected_paths.add((MEDIA_ROOT / path).resolve())
        expected_links.add(storage_name(material_id, path))
        if ensure_link(material_id, path):
            continue
        if row.get("sync_state") == "synced":
            try:
                api("/api/internal/accelerator/repair/", "POST", {"material_id": material_id})
                repaired += 1
                log(f"repair queued material={material_id}")
            except Exception as exc:
                log(f"repair failed material={material_id}: {exc}")

    evicted = load_evicted() & expected_ids
    save_evicted(evicted)

    if BY_ID.is_dir():
        for link in BY_ID.iterdir():
            if link.name not in expected_links:
                try:
                    link.unlink()
                except OSError:
                    pass

    removed = gc_orphans(expected_paths)
    log(f"reconcile done rows={len(rows)} repaired={repaired} orphans={removed}")


def run_forever():
    last_reconcile = 0.0
    while True:
        try:
            process_tasks()
        except Exception as exc:
            log(f"process tasks failed: {exc}")
        if time.time() - last_reconcile >= RECONCILE_INTERVAL:
            try:
                reconcile()
            except Exception as exc:
                log(f"reconcile failed: {exc}")
            last_reconcile = time.time()
        time.sleep(POLL_INTERVAL)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    args = parser.parse_args()
    if not PUBLIC or not SECRET:
        print("缺少 BNUSPARKS_PUBLIC_BASE_URL / BNUSPARKS_ACCELERATOR_SECRET", file=sys.stderr)
        return 2
    if args.reconcile:
        reconcile()
        return 0
    if args.once:
        process_tasks()
        reconcile()
        return 0
    # 首次对账失败（公网未启用、校园网未认证等）不应让进程退出并被 systemd
    # 反复重启；进入主循环后每轮都会重试。
    try:
        reconcile()
    except Exception as exc:
        log(f"initial reconcile failed: {exc}")
    run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
