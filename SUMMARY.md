# 方案总结：校外访问 USTC 内网 LLM API

## 问题

学校的大语言模型 API（`api.llm.ustc.edu.cn`）仅限校内网络访问。在校外或需要将 API 暴露给
其他设备使用时，直接连接不可行。

## 整体架构

```
[本地电脑]                              [vlab 跳板机（校内网）]         [USTC 内网]
    │                                          │                          │
    │ OpenCode / curl                           │                          │
    │  ↓ HTTPS                                 │                          │
    │ frp-six.com:50766                        │                          │
    │  ═════════════════ frp 隧道 ══════════════>                          │
    │                                          │  proxy (main.py)         │
    │                                          │  端口 6789 (HTTPS)       │
    │                                          │  端口 6790 (HTTP)        │
    │                                          │  ↓ HTTPS (SNI 固定)      │
    │                                          │  ═══════════════════════> │
    │                                          │                          │ api.llm.ustc.edu.cn
```

三层转发：

1. **frp 隧道**（`walnut-frp/frpc.ini`）：将公网 `frp-six.com:50766` 的流量 TCP 转发
   到 vlab 本地的 `127.0.0.1:6789`（HTTPS 代理端口）
2. **透明代理**（`proxy/main.py`）：接收请求，剥离 hop-by-hop 头部，透传 API key，
   判断是否为流式请求（`stream: true`），然后转发到上游
3. **上游 API**（`api.llm.ustc.edu.cn`）：处理请求并返回响应，代理逐块回传给客户端

## 关键技术决策

### 1. 双端口并行：HTTP + HTTPS

| 端口 | 协议 | 用途 |
|------|------|------|
| 6789 | HTTPS（自签名证书） | 加密通信，供 frp 隧道对外暴露 |
| 6790 | HTTP | 明文调试 + 证书下载 `/crt` |

两个端口同时监听，用 `multiprocessing.Process` 各自独立运行 uvicorn 实例。

### 2. 自签名证书 + 自定义 SAN

生成证书时通过 `-addext` 指定 Subject Alternative Name（SAN），使证书能被多个域名信任：

```bash
openssl req -x509 -newkey rsa:4096 -keyout server.key -out server.crt -days 3650 -nodes \
  -subj "/C=CN/.../CN=frp-six.com" \
  -addext "subjectAltName=DNS:localhost,DNS:proxy.llm.ustc.edu.cn,DNS:frp-six.com,IP:127.0.0.1"
```

SAN 包含了 `frp-six.com`，所以客户端通过 `frp-six.com:50766` 访问时证书域名匹配。

### 3. 流式响应（SSE）支持

最初使用 `httpx.AsyncClient.request()` 会完整缓冲上游响应，导致流式输出失效。
改为检测请求体中 `"stream": true`，使用 `client.build_request()` +
`client.send(req, stream=True)` + FastAPI `StreamingResponse` 逐块转发 SSE 事件。

### 4. 证书信任链（Node.js vs 系统 CA）

`curl` 使用系统 OpenSSL 的 CA 信任存储，安装证书到 `/etc/pki/ca-trust/source/anchors/`
后即可生效。但 Node.js（CodeWhale 等）使用自己内置的 CA 包，不读系统 CA 存储。
需要设置环境变量 `NODE_EXTRA_CA_CERTS` 指向证书文件，或将证书追加到 Node.js 的
CA bundle 中。

## 代码文件结构

```
proxy/
├── main.py          # 主代理程序（FastAPI + uvicorn）
├── server.crt       # 自签名证书
├── server.key       # 证书私钥
├── main.py.bak      # 备份原始代码
├── pyproject.toml   # 项目配置
└── README.md
```

## 启动方式

```bash
cd ~/proxy && python3 main.py
```

```bash
# tmux 后台运行（退出终端后保持运行）
cd ~/proxy && tmux new-session -d -s proxy 'python3 main.py'
# 重新连接：tmux attach -t proxy
# 停止：tmux kill-session -t proxy
```

自动同时启动 HTTP（6790）和 HTTPS（6789）两个服务。