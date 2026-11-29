# BNU Sparks 校内文件加速节点

香橙派（Ubuntu 22.04 / aarch64）上的只读文件镜像与同步 agent。公网主站是唯一
数据库、审核入口和权威文件源；本仓库只负责把**已过审资料**镜像到校内，用于校园
局域网下载加速。

- 上传：全部直连主站（保留主站的 EXIF 剥离、占位码转正和审核规则）。
- 预览：全部在主站完成。
- 下载：主站可达时前端自动换用校内票据；本地缺文件时 302 回主站，配额只计一次。

## 组件

| 目录 | 作用 |
|---|---|
| `agent/sync_agent.py` | 轮询任务、下载并校验文件、维护 `by-id`、manifest 对账与孤儿清理 |
| `agent/cache.py` | 磁盘上限淘汰（校内副本都可从公网重新拉取） |
| `agent/ddns.py` | 腾讯云 DNSPod DDNS（仅 IP 变化时调用 API） |
| `agent/ssl_setup.sh` | acme.sh DNS-01 申请/部署 `bnu.jort.top` 证书 |
| `deploy/nginx/` | 校内 Nginx 站点模板（健康探测 + 下载票据） |
| `deploy/systemd/` | agent / cache / DDNS / cert 服务与定时器 |
| `deploy/install.sh` | 香橙派安装脚本 |

## 架构

```text
浏览器（校内） -> https://bnu.jort.top
  /healthz -> 固定 JSON（带 CORS / PNA 头）
  /f/<ticket> -> auth_request 回公网 -> /srv/bnusparks/by-id/<id>.<ext>
    本地缺文件 -> 302 公网 /api/files/<id>/download/?aticket=<ticket>

agent -> 每 10 秒轮询 /api/internal/accelerator/tasks/
      -> 下载 /api/internal/accelerator/files/<id>/source/
      -> 上报 SHA-256，定期按 manifest 对账并清理孤儿副本
```

`/healthz` 返回 `{"ok": true, "service": "bnusparks-accelerator"}`。主站用该
标识区分真正的加速站和校园网 Captive Portal（后者会用 200 HTML 冒充成功）。

`by-id` 链接名带扩展名（如 `42.pdf`），Nginx 才能按内部 URI 后缀给出正确的
`Content-Type`。

## 安装

```bash
sudo apt-get update
sudo apt-get install -y git
sudo git clone git@github.com:JingHT-BNU/bnusparks_accelerator.git /opt/bnusparks-accelerator-src
cd /opt/bnusparks-accelerator-src
sudo cp env.example /etc/bnusparks-accelerator/accelerator.env
sudo chmod 600 /etc/bnusparks-accelerator/accelerator.env
# 编辑 env：公网地址、共享密钥、域名、DDNS/证书配置
sudo bash deploy/install.sh
```

`install.sh` 会安装 nginx/venv/依赖、渲染 Nginx、申请证书并启动服务。

## 必需配置

- 公网 `.env`：`BNUSPARKS_ACCELERATOR_URL=https://bnu.jort.top` 与共享
  `BNUSPARKS_ACCELERATOR_SECRET`。
- DNSPod：`bnu` A 记录指向校内节点地址；`_acme-challenge.bnu` 由 acme.sh 通过
  腾讯云 API 自动创建。
- 公网 Nginx：只允许校内出口访问 `/api/internal/`，CSP `connect-src` 加入
  `https://bnu.jort.top`。
- 校内 Nginx：只暴露 `/healthz`、`/f/`，其余 404。

### 固定来源 IP（WireGuard）

校园网出口 IP 会变动，建议用 WireGuard 让节点以固定隧道地址访问主站：

```ini
# /etc/wireguard/wg0.conf（客户端）
[Interface]
Address = 10.66.0.2/32
PrivateKey = <节点私钥>

[Peer]
PublicKey = <主站服务端公钥>
Endpoint = <主站公网地址>:51820
AllowedIPs = 10.66.0.1/32
PersistentKeepalive = 25
```

同时设置：

```bash
# 让 agent 的域名请求走隧道（也为 Nginx 兜底）
echo '10.66.0.1 bnusparks.cn www.bnusparks.cn' >> /etc/hosts
# 让 Nginx 鉴权子请求直接访问隧道 IP，避免运行期 DNS 解析绕回公网出口
# /etc/bnusparks-accelerator/accelerator.env
BNUSPARKS_PUBLIC_INTERNAL_URL="https://10.66.0.1"
```

`AllowedIPs` 只放服务端隧道 IP；不要把 `Endpoint` 公网 IP 放进 `AllowedIPs`，
否则会形成隧道死循环。

## 运维

```bash
systemctl status bnusparks-accelerator-agent nginx
journalctl -u bnusparks-accelerator-agent -f
/opt/bnusparks-accelerator/venv/bin/python /opt/bnusparks-accelerator/agent/ddns.py --dry-run
/opt/bnusparks-accelerator/venv/bin/python /opt/bnusparks-accelerator/agent/cache.py --dry-run
```

- 证书：acme.sh 自动续期；`bnusparks-accelerator-cert.timer` 每日兜底。
- DDNS：每 5 分钟检查本机 IP，仅在变化时调用 DNSPod。
- 缓存：每日按磁盘上限淘汰；淘汰的文件会在需要时重新从公网拉取。
- 孤儿清理：manifest 中消失超过 1 小时的副本会被自动删除，避免目录改码/删除
  留下旧文件。

## 安全

- 不在本仓库保存任何密钥；`/etc/bnusparks-accelerator/accelerator.env` 权限 600。
- 公网内部接口必须同时有网络层来源限制与 `X-Accelerator-Secret`。
- 客户端不能传文件路径；`by-id` 只由 agent 维护。
