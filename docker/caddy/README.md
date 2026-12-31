# HTTPS 反代（可选）

**默认不需要这个。** 控制台默认监听 `0.0.0.0:10000`，局域网内直接用
`http://<本机IP>:10000` 访问即可，没有证书、没有警告、没有额外步骤。

这个 Caddy 服务只在两种情况下才需要：

1. 你有**公网域名**，想要真正的 Let's Encrypt 证书。
2. 你在不可信网络上，坚持要加密传输。

## 启用

```powershell
docker compose --profile https up -d
```

不启用时 Caddy 容器不会启动，80/443 端口也不会被占用。

## 情况一：有公网域名（推荐）

编辑 `Caddyfile`，把 `https://:443` 改成你的域名，并**删掉** `tls internal { on_demand }` 整个块：

```
example.com {
	encode zstd gzip
	import security_headers
	import console_proxy
}
```

Caddy 会自动申请 Let's Encrypt 证书，浏览器零警告，不用装任何东西。
需要 80 端口从公网可达（用于 ACME 验证）。

## 情况二：没有域名，但想要 TLS

直接访问 `https://<本机IP>/` 也能用。Caddy 会为该 IP 自签一张证书。

**代价：每台设备要装一次根证书。** 这是无域名 TLS 的固有成本，不是配置繁琐——
证书必须由某个 CA 签发，而公网 CA 不会给私有 IP 签证书，所以只能自签，
自签就必须让设备信任它。

安装步骤：

1. 浏览器打开 `http://<本机IP>/caddy-root.crt` 下载根证书。
2. **iPhone**：设置 → 通用 → VPN 与设备管理 → 安装；
   再到 设置 → 通用 → 关于本机 → 证书信任设置，为 `Caddy Local Authority` 打开完全信任。
3. **Android**：设置 → 安全 → 加密与凭据 → 安装证书 → CA 证书。
4. **Windows / macOS**：双击导入「受信任的根证书颁发机构」。

装完所有设备后不再有警告。

## 配置项

```ini
JINGHONG_HTTPS_PORT=443             # HTTPS 端口
JINGHONG_HTTP_PORT=80               # HTTP 端口（用于跳转和证书下载）
JINGHONG_TRUSTED_PROXIES=172.16.0.0/12  # 信任 Caddy 所在的 Docker 桥接网段，使 X-Forwarded-Proto/Host 生效于 WebSocket Origin 与 Secure Cookie 校验
```

## 安全注意

- 控制台有登录鉴权，但**不要把端口映射到公网**：这套工作台能驱动浏览器、
  读写沙盒文件、使用你的 AI 供应商密钥。外网请走 Tailscale 或 Cloudflare Tunnel。
- 登录失败有节流（同 IP 15 分钟内 10 次锁定），仍建议用 12 位以上的强密码。
