# demu-fans-gate

多平台粉丝激活网关。抖音私信读取的**浏览器兜底通道**。

## 现状

抖音没有可用的个人开放 API，网页 IM 走 WebSocket + protobuf，因此采用双通道：

| 通道 | 实现 | 延迟 | 依赖 |
|---|---|---|---|
| 快通道 | root 手机 LSPosed 注入抖音进程，进程内调 IM SDK | 1~2 秒 | 手机常开 Tailscale |
| 兜底 | 服务器常驻 Chromium，页面停在 `/chat` | 列表 20ms / 读会话 4s | 家宽 SOCKS5 出口 |

本仓库当前只含兜底通道。

## 接口

```
GET /health                           -> {ready, uptime, channel}
GET /conversations                    -> {ok, count, data:[{name, sec_uid, lines}]}
GET /messages?sec_uid=&limit=20       -> {ok, data:[{side:"me"|"them", text}]}
GET /debug?sec_uid=                   -> DOM 结构探测，用于适配改版
```

## 关键实现点

- 会话的对方唯一 ID 不在 DOM 文本里，要从元素的 `__reactProps$*` 里挖 `toParticipantSecUserId`（sec_uid）
- 会话项外层容器也会被选择器命中，必须按 sec_uid 去重并取信息最全的那条
- 消息节点：`[class*="MessageItemTextcontainer"]`，正文在 `[class*="pureText"]`
- 发送方判定：气泡中心 x 与视口中线 720 比较，小于为对方、大于为我方
- 点开会话必须用 `mouse.click` 坐标，DOM 点击会被透明遮罩吞掉
- 必须走家宽出口：腾讯云机房 IP 提交登录验证码会被判「不支持此验证方式 · 该应用无权限」

## 部署

```bash
apt install -y chromium xvfb
pip3 install --break-system-packages playwright aiohttp
cp douyin_browser.py /opt/demu-fans-gate/
systemctl enable --now demu-fans-gate
```

systemd 需要用 `xvfb-run` 包住进程（`headless=False` 才不会被判定为自动化环境）。
