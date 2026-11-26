#!/usr/bin/env python3
"""校内文件加速站同步 agent。

运行在校内服务器，主动连接公网内部接口；不开放校内入站端口。
- 通过 SSE 接收任务提示；断线自动重连，任务仍以公网任务表为准。
- 文件传输使用 rsync over SSH（校内发起），支持断点续传与进度上报。
- 每小时拉取 manifest，补齐缺失文件并清理多余 by-id 映射。

环境变量：
  BNUSPARKS_PUBLIC_BASE_URL       例如 https://bnusparks.cn
  BNUSPARKS_ACCELERATOR_SECRET    与公网 settings 一致
  BNUSPARKS_ACCELERATOR_MEDIA_ROOT 例如 /srv/bnusparks/materials
  BNUSPARKS_ACCELERATOR_BY_ID     默认 <media_root>/../by-id
  BNUSPARKS_PUBLIC_SSH            例如 bnusparks@public-host
  BNUSPARKS_PUBLIC_MEDIA_ROOT     例如 /opt/bnusparks/data/materials

用法：
  python3 scripts/accelerator_agent.py            # 常驻，SSE + 每小时对账
  python3 scripts/accelerator_agent.py --once     # 执行一次任务 + 对账
  python3 scripts/accelerator_agent.py --reconcile
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import posixpath
import re
import shlex
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PUBLIC = (os.environ.get("BNUSPARKS_PUBLIC_BASE_URL") or "").rstrip("/")
SECRET = os.environ.get("BNUSPARKS_ACCELERATOR_SECRET") or ""
TRANSFER_MODE = (os.environ.get("BNUSPARKS_TRANSFER_MODE") or "http").strip().lower()
MEDIA_ROOT = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_MEDIA_ROOT")
    or Path(__file__).resolve().parent.parent / "data" / "materials"
)
BY_ID = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_BY_ID")
    or MEDIA_ROOT.parent / "by-id"
)
PUBLIC_SSH = os.environ.get("BNUSPARKS_PUBLIC_SSH") or ""
PUBLIC_MEDIA_ROOT = os.environ.get("BNUSPARKS_PUBLIC_MEDIA_ROOT") or ""
MANIFEST_STATE = MEDIA_ROOT.parent / ".accelerator-manifest.etag"
EVICTED_STATE = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_EVICTED")
    or MEDIA_ROOT.parent / ".accelerator-evicted.json"
)
ACTIVE_STATUSES = {"pending", "transferring", "verifying"}
PRUNE_ORPHANS = os.environ.get("BNUSPARKS_ACCELERATOR_PRUNE_ORPHANS") == "1"
ORPHAN_GRACE_SECONDS = int(os.environ.get("BNUSPARKS_ACCELERATOR_ORPHAN_GRACE", 24 * 3600))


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


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remote_path(path):
    if not PUBLIC_MEDIA_ROOT:
        raise RuntimeError("BNUSPARKS_PUBLIC_MEDIA_ROOT 未配置")
    return f"{PUBLIC_MEDIA_ROOT.rstrip('/')}/{path}"


def remote_spec(path):
    if not PUBLIC_SSH:
        raise RuntimeError("BNUSPARKS_PUBLIC_SSH 未配置")
    return f"{PUBLIC_SSH}:{shlex.quote(_remote_path(path))}"


def ensure_remote_dir(path):
    remote_dir = posixpath.dirname(_remote_path(path))
    if not remote_dir:
        return
    result = subprocess.run(
        ["ssh", PUBLIC_SSH, f"mkdir -p {shlex.quote(remote_dir)}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"创建公网目录失败：{result.stdout.strip()}")


def rsync(source, destination, task_id, total_bytes):
    command = [
        "rsync", "-a", "--partial", "--info=progress2",
        "--no-inc-recursive", source, destination,
    ]
    log(f"rsync task={task_id}: {' '.join(command)}")
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    last_report = 0.0
    for line in process.stdout or []:
        match = re.search(r"(\d+)%", line)
        if match and total_bytes:
            done = int(total_bytes * int(match.group(1)) / 100)
            now = time.monotonic()
            if now - last_report >= 2:
                last_report = now
                try:
                    api(f"/api/internal/accelerator/tasks/{task_id}/progress/",
                        "POST", {"bytes_done": done}, timeout=20)
                except Exception as exc:
                    log(f"progress report failed task={task_id}: {exc}")
    code = process.wait()
    if code != 0:
        raise RuntimeError(f"rsync exit {code}")


def _http_conn():
    parsed = urllib.parse.urlparse(PUBLIC)
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=120, context=ssl.create_default_context())
    return http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=120)


def _public_path(path):
    parsed = urllib.parse.urlparse(PUBLIC)
    return (parsed.path.rstrip("/") + path) or path


def _progress(task_id, done, total):
    if total:
        try:
            api(f"/api/internal/accelerator/tasks/{task_id}/progress/",
                "POST", {"bytes_done": done}, timeout=20)
        except Exception as exc:
            log(f"progress report failed task={task_id}: {exc}")


def http_download(task_id, material_id, local, total_bytes):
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
        done = 0
        last = time.monotonic()
        try:
            with open(temp, "wb") as handle:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    if time.monotonic() - last >= 2:
                        _progress(task_id, done, declared)
                        last = time.monotonic()
            temp.replace(local)
        finally:
            temp.unlink(missing_ok=True)
        return done
    finally:
        connection.close()


def http_upload(task_id, material_id, local, total_bytes):
    digest = sha256(local)
    connection = _http_conn()
    try:
        path = _public_path(f"/api/internal/accelerator/files/{material_id}/target/?task_id={task_id}")
        connection.putrequest("POST", path)
        connection.putheader("X-Accelerator-Secret", SECRET)
        connection.putheader("Content-Type", "application/octet-stream")
        connection.putheader("Content-Length", str(total_bytes))
        connection.putheader("X-File-Sha256", digest)
        connection.endheaders()
        done = 0
        last = time.monotonic()
        with open(local, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                connection.send(chunk)
                done += len(chunk)
                if time.monotonic() - last >= 2:
                    _progress(task_id, done, total_bytes)
                    last = time.monotonic()
        response = connection.getresponse()
        body = response.read().decode("utf-8", "replace")
        if response.status != 200:
            raise RuntimeError(f"公网上传失败 HTTP {response.status}: {body[:300]}")
        return digest
    finally:
        connection.close()


def storage_name(material_id, file_path):
    """by-id 存储名带扩展名：Nginx 由内部 URI 后缀推导 Content-Type。

    不带扩展名时 Nginx 只能给 application/octet-stream，配合 nosniff 后
    浏览器不会内联渲染 PDF/图片。
    """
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


def process_tasks():
    try:
        result = api("/api/internal/accelerator/tasks/?status=active&limit=20")
    except Exception as exc:
        log(f"fetch tasks failed: {exc}")
        return 0
    processed = 0
    for task in (result.get("data") or {}).get("tasks", []):
        task_id = task.get("id")
        direction = task.get("direction")
        path = task.get("file_path") or ""
        material_id = task.get("material_id")
        total = int(task.get("total_bytes") or 0)
        if not task_id or not path:
            continue
        try:
            api(f"/api/internal/accelerator/tasks/{task_id}/start/", "POST", {})
        except Exception as exc:
            log(f"claim failed task={task_id}: {exc}")
            continue
        try:
            local = MEDIA_ROOT / path
            if TRANSFER_MODE == "http":
                if direction == "campus_to_public":
                    local.parent.mkdir(parents=True, exist_ok=True)
                    if not local.is_file():
                        raise RuntimeError(f"本地源文件不存在：{local}")
                    digest = http_upload(task_id, material_id, local, local.stat().st_size)
                elif direction == "public_to_campus":
                    http_download(task_id, material_id, local, total)
                    digest = sha256(local)
                else:
                    raise RuntimeError(f"未知同步方向 {direction}")
            elif direction == "campus_to_public":
                local.parent.mkdir(parents=True, exist_ok=True)
                if not local.is_file():
                    raise RuntimeError(f"本地源文件不存在：{local}")
                ensure_remote_dir(path)
                rsync(str(local), remote_spec(path), task_id, total)
                digest = sha256(local)
            elif direction == "public_to_campus":
                local.parent.mkdir(parents=True, exist_ok=True)
                rsync(remote_spec(path), str(local), task_id, total)
                digest = sha256(local)
            else:
                raise RuntimeError(f"未知同步方向 {direction}")
            if not local.is_file():
                raise RuntimeError(f"同步后文件不存在：{local}")
            try:
                os.chmod(local, 0o644)
            except OSError:
                pass
            expected = (task.get("sha256") or "").lower()
            if TRANSFER_MODE != "http" or direction == "public_to_campus":
                digest = sha256(local)
            if expected and digest != expected:
                raise RuntimeError("SHA-256 校验失败")
            api(f"/api/internal/accelerator/tasks/{task_id}/complete/", "POST", {
                "success": True, "sha256": digest,
            }, timeout=120)
            ensure_link(material_id, path)
            evicted = load_evicted()
            if str(material_id) in evicted:
                evicted.discard(str(material_id))
                save_evicted(evicted)
            processed += 1
            log(f"synced task={task_id} material={material_id}")
        except Exception as exc:
            log(f"task failed task={task_id}: {exc}")
            try:
                api(f"/api/internal/accelerator/tasks/{task_id}/complete/", "POST", {
                    "success": False, "error": str(exc)[:1000],
                }, timeout=20)
            except Exception:
                pass
    return processed


def _load_manifest_etag():
    try:
        return MANIFEST_STATE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def reconcile():
    """按公网 manifest 校验本地文件，清理多余 by-id 映射。"""
    etag = _load_manifest_etag()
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
                log("manifest unchanged")
                return
            payload = json.loads(response.read().decode("utf-8"))
            new_etag = response.headers.get("ETag", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            log("manifest unchanged")
            return
        raise
    rows = payload.get("rows") or []
    evicted = load_evicted()
    expected = set()
    expected_links = set()
    expected_paths = set()
    repaired = 0
    for row in rows:
        material_id = row.get("id")
        path = row.get("file_path") or ""
        if not material_id or not path:
            continue
        expected.add(str(material_id))
        expected_links.add(storage_name(material_id, path))
        expected_paths.add((MEDIA_ROOT / path).resolve())
        if row.get("file_on_campus"):
            if ensure_link(material_id, path):
                if str(material_id) in evicted:
                    evicted.discard(str(material_id))
                continue
            if str(material_id) in evicted:
                # 主动缓存淘汰：不回补，下载由 Nginx 302 回公网。
                continue
            if row.get("file_on_public"):
                try:
                    api("/api/internal/accelerator/repair/", "POST", {"material_id": material_id})
                    repaired += 1
                    log(f"repair queued material={material_id}")
                except Exception as exc:
                    log(f"repair failed material={material_id}: {exc}")
            else:
                log(f"CRITICAL campus-only file missing material={material_id} path={path}")
        else:
            remove_link(material_id)
            if row.get("file_on_public") and row.get("sync_state") == "error":
                try:
                    api("/api/internal/accelerator/repair/", "POST", {"material_id": material_id})
                    repaired += 1
                    log(f"retry queued material={material_id}")
                except Exception as exc:
                    log(f"retry failed material={material_id}: {exc}")
    evicted &= expected
    save_evicted(evicted)
    if BY_ID.is_dir():
        for link in BY_ID.iterdir():
            # 链接名是 <id>.<ext>（无扩展名时是 <id>）。
            if link.name not in expected_links:
                try:
                    link.unlink()
                except OSError:
                    pass
    if PRUNE_ORPHANS and expected_paths and MEDIA_ROOT.is_dir():
        now = time.time()
        for path in MEDIA_ROOT.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(MEDIA_ROOT)
            if rel.parts and rel.parts[0] == "trash":
                continue
            if path.suffix in (".uploading", ".part", ".tmp"):
                continue
            try:
                if path.resolve() in expected_paths:
                    continue
                if now - path.stat().st_mtime < ORPHAN_GRACE_SECONDS:
                    continue
                path.unlink()
                log(f"pruned orphan {rel}")
            except OSError as exc:
                log(f"prune failed {rel}: {exc}")
    if new_etag:
        try:
            MANIFEST_STATE.write_text(new_etag, encoding="utf-8")
        except OSError:
            pass
    log(f"reconcile done rows={len(rows)} repaired={repaired}")


def run_forever():
    last_reconcile = 0.0
    while True:
        try:
            request = urllib.request.Request(
                PUBLIC + "/api/internal/accelerator/events/",
                headers={"X-Accelerator-Secret": SECRET, "Accept": "text/event-stream"},
            )
            with urllib.request.urlopen(request, timeout=3600) as response:
                log("SSE connected")
                for raw in response:
                    line = raw.decode("utf-8", "ignore").strip()
                    if line.startswith("event: sync"):
                        process_tasks()
                    if line.startswith(": ping"):
                        if time.time() - last_reconcile > 3600:
                            reconcile()
                            last_reconcile = time.time()
        except Exception as exc:
            log(f"SSE disconnected: {exc}; retry in 5s")
            time.sleep(5)
            try:
                process_tasks()
            except Exception as task_exc:
                log(f"fallback tasks failed: {task_exc}")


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
    if TRANSFER_MODE == "rsync" and (not PUBLIC_SSH or not PUBLIC_MEDIA_ROOT):
        print("rsync 模式缺少 BNUSPARKS_PUBLIC_SSH / BNUSPARKS_PUBLIC_MEDIA_ROOT", file=sys.stderr)
        return 2
    if args.once:
        process_tasks()
        reconcile()
        return 0
    reconcile()
    run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
