# 架构

```text
浏览器（校内） -> https://bnu.jort.top（校内 Nginx/HTTPS）
  /healthz -> 固定 JSON（CORS + PNA）
  /f/<ticket> -> auth_request 回公网 -> /srv/bnusparks/by-id/<id>.<ext>
  本地缺文件 -> 302 公网 /api/files/<id>/download/?aticket=<ticket>

agent -> 每 10 秒轮询 /api/internal/accelerator/tasks/
      -> 下载 /api/internal/accelerator/files/<id>/source/
      -> 上报 SHA-256；定期 manifest 对账、补齐缺失、清理孤儿
```

公网保持唯一数据库与审核入口；本仓库不保存业务数据库、用户会话或主站签名密钥。
校内节点只读，不接收上传、不提供预览，因此不需要 Django/gunicorn/Pillow。

## 组件

- `agent/sync_agent.py`：轮询任务；HTTP 下载；SHA-256 校验；维护 `by-id` 映射；
  按 manifest 对账；孤儿副本 GC。
- `agent/cache.py`：按磁盘上限淘汰最久未用/低下载量的副本；淘汰后可重新拉取。
- `agent/ddns.py`：腾讯云 DNSPod DDNS，仅 IP 变化时更新 `bnu.jort.top`。
- `agent/ssl_setup.sh`：acme.sh DNS-01 申请/安装证书；`ssl_renew.sh` 定时续期。
- `deploy/`：Nginx、systemd 和安装脚本。

## 接口依赖（公网）

- `GET /api/internal/accelerator/authorize/`
- `GET /api/internal/accelerator/tasks/`
- `POST /api/internal/accelerator/tasks/<id>/start|progress|complete/`
- `GET /api/internal/accelerator/files/<id>/source/`
- `GET /api/internal/accelerator/manifest/`
- `POST /api/internal/accelerator/repair/`

所有内部接口要求 `X-Accelerator-Secret`。

鉴权响应里的 `X-Accel-Storage-Name`（如 `42.pdf`）指向 `by-id` 链接。链接名
必须带真实扩展名，Nginx 才能按内部 URI 后缀返回正确的 `Content-Type`。

## 任务与对账

- 任务由公网创建（仅 `approved` 资料），agent 每 10 秒拉取一次；
- 失败由公网按 1m / 5m / 15m / 1h / 4h 退避，超过 5 次停在 `error`；
- 领取超时（30 分钟无进度）自动回到 `pending`；
- 进度上报按 5–10MB 或 10 秒节流，避免 SQLite 高频写；
- manifest 对账默认每 10 分钟一次；manifest 中消失的副本超过 1 小时后删除。

## 容量

- `BNUSPARKS_ACCELERATOR_MAX_BYTES` 控制缓存上限，建议不超过磁盘可用空间的
  60–70%；
- `BNUSPARKS_ACCELERATOR_KEEP_DAYS` 保护最近上传；
- 淘汰只影响校内副本，公网始终保有权威文件，可随时重新拉取。
