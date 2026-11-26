# 架构

```text
浏览器（校内） -> https://bnu.jort.top（校内 Nginx/HTTPS）
  /healthz、/api/files/upload/ -> gateway 127.0.0.1:8010
  /f/<ticket> -> auth_request 回公网 -> /srv/bnusparks/by-id/<id>.<ext>
  /f/<ticket>/preview.<ext> -> 同一文件，inline 返回（PDF/图片预览）
  本地缺文件 -> 302 公网 /api/files/<id>/download/?aticket=<ticket>&<args>

agent -> 公网 SSE 任务通知 + MaterialSyncTask 持久任务表
      -> HTTP 内部文件接口（默认，校内主动出站）
      -> 或 rsync over SSH（环境变量切换）
```

鉴权响应里的 `X-Accel-Storage-Name`（如 `42.pdf`）指向 `by-id` 链接。链接名
必须带真实扩展名，Nginx 才能按内部 URI 后缀返回 `application/pdf` 等类型；
无扩展名时只能给 `octet-stream`，配合 `nosniff` 浏览器不会内联渲染。

公网保持唯一数据库与审核入口；本仓库不保存业务数据库、用户会话或主站签名密钥。

## 组件

- `gateway/`：Django 上传网关，只做 multipart 接收、落盘、EXIF 清理、SHA-256、
  调用公网 `prepare/complete`。无业务数据库。
- `agent/sync_agent.py`：SSE 接收任务；调用公网文件接口或 rsync 传输；回传哈希；
  维护 `by-id` 映射；按 manifest 对账。
- `agent/cache.py`：按磁盘上限淘汰已同步非热门文件；未同步唯一副本不淘汰。
- `agent/ddns.py`：腾讯云 DNSPod DDNS，仅 IP 变化时更新 `bnu.jort.top`。
- `agent/ssl_setup.sh`：acme.sh DNS-01 申请/安装证书；`ssl_renew.sh` 定时续期。
- `deploy/`：Nginx、systemd 和安装脚本。

## 接口依赖（公网）

- `POST /api/internal/accelerator/uploads/prepare/`
- `POST /api/internal/accelerator/uploads/complete/`
- `GET /api/internal/accelerator/authorize/`
- `GET /api/internal/accelerator/tasks/`
- `POST /api/internal/accelerator/tasks/<id>/start|progress|complete/`
- `GET /api/internal/accelerator/files/<id>/source/`
- `POST /api/internal/accelerator/files/<id>/target/?task_id=`
- `GET /api/internal/accelerator/manifest/`
- `POST /api/internal/accelerator/repair/`
- `GET /api/internal/accelerator/events/`（SSE）
