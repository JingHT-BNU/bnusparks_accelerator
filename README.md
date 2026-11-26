# BNU Sparks 校内文件加速站

香橙派（Ubuntu 22.04 / aarch64）上的校内文件网关与同步 agent。公网主站仍是
唯一数据库、审核入口和权威文件源；本仓库只保存文件镜像、上传网关和同步状态。

## 组件

| 目录 | 作用 |
|---|---|
| `gateway/` | 无业务数据库的 Django 上传网关（gunicorn :8010） |
| `agent/sync_agent.py` | SSE + HTTP（默认）或 rsync 同步 agent |
| `agent/cache.py` | 磁盘上限淘汰（只删公网已有副本的 synced 文件） |
| `agent/ddns.py` | 腾讯云 DNSPod DDNS（仅 IP 变化时调用 API） |
| `agent/ssl_setup.sh` | acme.sh DNS-01 申请/部署 `bnu.jort.top` 证书 |
| `deploy/nginx/` | 校内 Nginx 站点模板 |
| `deploy/systemd/` | gateway/agent/cache/DDNS/cert 服务与定时器 |
| `deploy/install.sh` | 香橙派一键安装 |

## 架构

```text
浏览器（校内） -> https://bnu.jort.top
  /healthz, /api/files/upload/ -> gateway 127.0.0.1:8010
  /f/<ticket> -> auth_request 回公网 -> /srv/bnusparks/by-id/<id>.<ext>
  /f/<ticket>/preview.<ext> -> 同上，但 Content-Disposition: inline
  本地缺文件 -> 302 公网 /api/files/<id>/download/?aticket=<ticket>&<args>

agent -> 公网 SSE 任务通知 + 持久任务表
agent -> 公网内部文件接口（HTTP，默认；无需公网 SSH）
     或 rsync over SSH（BNUSPARKS_TRANSFER_MODE=rsync）
```

`by-id` 链接名带扩展名：Nginx 由内部 URI 后缀决定 `Content-Type`，这是浏览器
内联渲染 PDF/图片的前提；无扩展名会退回 `application/octet-stream`。

## 安装

```bash
sudo apt-get update
sudo apt-get install -y git
sudo git clone git@github.com:JingHT-BNU/bnusparks_accelerator.git /opt/bnusparks-accelerator-src
cd /opt/bnusparks-accelerator-src
sudo cp env.example /etc/bnusparks-accelerator/accelerator.env
sudo chmod 600 /etc/bnusparks-accelerator/accelerator.env
# 编辑 env：公网内部密钥、Tencent SecretId/Key、SSH 目标、域名等
sudo bash deploy/install.sh
```

`install.sh` 会安装 nginx/venv/依赖、渲染 Nginx、申请证书、启动服务。

## 必需配置

- 公网 `.env`：`BNUSPARKS_ACCELERATOR_URL=https://bnu.jort.top` 与共享
  `BNUSPARKS_ACCELERATOR_SECRET`。
- DNSPod：`bnu` A 记录指向香橙派私网 IP；`_acme-challenge.bnu` 由 acme.sh
  通过腾讯云 API 自动创建。
- 公网 Nginx：只允许校内来源访问 `/api/internal/`，CSP `connect-src` 加入
  `https://bnu.jort.top`。
- 校内 SSH：agent 需要能免密 rsync 到公网主机的材料目录（建议 WireGuard +
  受限账号）。

## 运维

```bash
systemctl status bnusparks-accelerator-gateway bnusparks-accelerator-agent nginx
journalctl -u bnusparks-accelerator-agent -f
/opt/bnusparks-accelerator/venv/bin/python /opt/bnusparks-accelerator/agent/ddns.py --dry-run
/opt/bnusparks-accelerator/venv/bin/python /opt/bnusparks-accelerator/agent/cache.py --dry-run
```

- 证书：acme.sh 自动续期；`bnusparks-accelerator-cert.timer` 每日兜底。
- DDNS：每 5 分钟检查本机 IP，仅在变化时调用 DNSPod。
- 缓存：每日淘汰非热门已同步文件；写入 `.accelerator-evicted.json` 防止回补。
- 未同步的 `campus_to_public` 文件永远不会被淘汰。

## 安全

- 不在本仓库保存任何密钥；`/etc/bnusparks-accelerator/accelerator.env` 权限 600。
- 公网内部接口必须同时有网络层来源限制与 `X-Accelerator-Secret`。
- 校内 Nginx 只暴露 `/f/`、`/healthz`、`/api/files/upload/`，其余 404。
- 客户端不能传文件路径；`by-id` 只由 agent 维护。
