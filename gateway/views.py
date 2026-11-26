"""校内上传网关：接收文件 → 本地落盘 → 公网登记 Material。

不连接业务数据库，不持有用户 JWT 签名密钥。公网收到带用户 Authorization
的 prepare/complete 请求后自行校验账号和权限。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from PIL import Image as PILImage


class UploadTooLarge(ValueError):
    pass


def _atomic_write_chunks(uploaded_file, destination):
    """网关独立实现，避免导入完整 Django views 包/业务模型。"""
    max_size = int(settings.MAX_UPLOAD_FILE_SIZE)
    if uploaded_file.size is not None and uploaded_file.size > max_size:
        raise UploadTooLarge("文件大小超过限制")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.uploading")
    total = 0
    try:
        with open(temp_path, "xb") as handle:
            for chunk in uploaded_file.chunks():
                total += len(chunk)
                if total > max_size:
                    raise UploadTooLarge("文件大小超过限制")
                handle.write(chunk)
        temp_path.replace(destination)
        return total
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _strip_exif(file_path):
    ext = Path(file_path).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return
    try:
        image = PILImage.open(file_path)
        image.load()
        fmt = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}[ext.lstrip(".")]
        kwargs = {"format": fmt}
        if fmt == "JPEG":
            kwargs["quality"] = 85
        buffer = io.BytesIO()
        image.save(buffer, **kwargs)
        with open(file_path, "wb") as handle:
            handle.write(buffer.getvalue())
    except Exception:
        pass


def _cors(response, request):
    origin = request.headers.get("Origin", "")
    if origin and origin in settings.ACCELERATOR_ALLOWED_ORIGINS:
        response["Access-Control-Allow-Origin"] = origin
        response["Vary"] = "Origin"
    response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    response["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    response["Access-Control-Allow-Private-Network"] = "true"
    response["Access-Control-Max-Age"] = "600"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _json(payload, status=200, request=None):
    response = JsonResponse(payload, status=status, json_dumps_params={"ensure_ascii": False})
    return _cors(response, request) if request is not None else response


def _error(message, status=400, request=None):
    return _json({"ok": False, "error": str(message)}, status=status, request=request)


def _public_post(path, payload, authorization):
    url = settings.PUBLIC_BASE_URL + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Accelerator-Secret": settings.ACCELERATOR_INTERNAL_SECRET,
            "Authorization": authorization,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
            return response.status, json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (TypeError, ValueError):
            parsed = {"ok": False, "error": "公网接口返回异常"}
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError) as exc:
        return 0, {"ok": False, "error": f"公网接口不可达：{exc}"}


def _safe_target(target_path):
    root = Path(settings.MEDIA_ROOT).resolve()
    target = (root / target_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("目标路径越界") from exc
    return target


def _storage_name(material_id, target_path):
    """by-id 链接带扩展名，供 Nginx 从内部 URI 后缀推导 Content-Type。

    必须与公网 authorize 的扩展名规则一致（ASCII、1–10 位），否则两边算出的
    链接名不同，校内会 404 后回退公网。
    """
    ext = Path(target_path).suffix.lower().lstrip(".")
    if not re.fullmatch(r"[a-z0-9]{1,10}", ext or ""):
        ext = ""
    return f"{material_id}{('.' + ext) if ext else ''}"


def _ensure_by_id(material_id, target_path):
    """Make the just-uploaded campus file immediately downloadable via /f/. """
    if not material_id:
        return
    by_id = Path(settings.ACCELERATOR_BY_ID)
    by_id.mkdir(parents=True, exist_ok=True)
    target = (Path(settings.MEDIA_ROOT) / target_path).resolve()
    link = by_id / _storage_name(material_id, target_path)
    rel = os.path.relpath(target, by_id)
    if link.is_symlink() and os.readlink(link) == rel:
        return
    # 迁移旧版无扩展名链接，避免同一资料留下两份指向。
    for pattern in (str(material_id), f"{material_id}.*"):
        for stale in by_id.glob(pattern):
            if stale.exists() or stale.is_symlink():
                stale.unlink()
    link.symlink_to(rel)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def health(request):
    if request.method != "GET":
        return _error("仅支持 GET", 405, request)
    response = HttpResponse("ok", content_type="text/plain; charset=utf-8")
    response["Cache-Control"] = "no-store"
    return _cors(response, request)


@csrf_exempt
def upload(request):
    if request.method == "OPTIONS":
        return _cors(HttpResponse(status=204), request)
    if request.method != "POST":
        return _error("仅支持 POST", 405, request)
    if not settings.ACCELERATOR_INTERNAL_SECRET:
        return _error("加速站未配置内部密钥", 503, request)

    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return _error("请先登录", 401, request)

    uploaded = request.FILES.get("file")
    if uploaded is None:
        return _error("文件不能为空", 400, request)

    fields = {
        "course_code": (request.POST.get("course_code") or "").strip(),
        "teaching_code": (request.POST.get("teaching_code") or "").strip(),
        "category_id": (request.POST.get("category_id") or "").strip(),
        "title": (request.POST.get("title") or "").strip(),
        "description": (request.POST.get("description") or "").strip(),
        "teacher": (request.POST.get("teacher") or "").strip(),
        "material_type_id": (request.POST.get("material_type_id") or "").strip(),
        "file_name": uploaded.name,
        "file_size": uploaded.size,
    }
    status, prepared = _public_post(
        "/api/internal/accelerator/uploads/prepare/", fields, authorization,
    )
    if status != 200 or not prepared.get("ok"):
        return _error(
            prepared.get("error") or "上传登记失败",
            status if 400 <= status < 500 else 502,
            request,
        )

    data = prepared.get("data") or {}
    session_id = data.get("session_id") or ""
    target_path = data.get("target_path") or ""
    if not session_id or not target_path:
        return _error("公网返回的上传目标无效", 502, request)

    try:
        destination = _safe_target(target_path)
        file_size = _atomic_write_chunks(uploaded, destination)
        _strip_exif(destination)
        file_size = destination.stat().st_size
        digest = _sha256(destination)
    except UploadTooLarge as exc:
        try:
            destination.unlink(missing_ok=True)
        except Exception:
            pass
        return _error(str(exc), 413, request)
    except (OSError, ValueError) as exc:
        return _error(f"文件保存失败：{exc}", 500, request)

    status, completed = _public_post(
        "/api/internal/accelerator/uploads/complete/",
        {"session_id": session_id, "file_size": file_size, "sha256": digest},
        authorization,
    )
    if status != 200 or not completed.get("ok"):
        # 4xx 表示公网拒绝元数据/会话，删除本次落盘；5xx/网络错误保留文件，
        # 便于运维排查，不能因为响应丢失就丢掉唯一副本。
        if 400 <= status < 500:
            try:
                destination.unlink(missing_ok=True)
            except Exception:
                pass
        return _error(
            completed.get("error") or "公网登记失败",
            status if 400 <= status < 500 else 502,
            request,
        )

    try:
        _ensure_by_id((completed.get("data") or {}).get("id"), target_path)
    except OSError:
        pass

    return _json(completed, status=200, request=request)
