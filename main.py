"""
proxy/main.py —— OpenAI 格式 API 透明代理
同时提供 HTTP 和 HTTPS 两个端口，将请求透明转发到 USTC 内网 LLM API。

端口分配：
  HTTP  : 6789（供 frp 隧道等客户端使用）
  HTTPS : 6790（加密通信，使用自签名证书）

使用场景：
  外部电脑 -> [frp/隧道] -> vlab:6789 (HTTP)  -> https://api.llm.ustc.edu.cn
                         -> vlab:6790 (HTTPS) -> https://api.llm.ustc.edu.cn

特点：
  - OpenAI 兼容 API 格式（/v1/chat/completions, /v1/models 等）
  - 不修改 API key（保持原始 Authorization header）
  - 通过 HTTPS 转发到上游，SNI 自动设为 api.llm.ustc.edu.cn
  - HTTP 和 HTTPS 同时监听，互不影响
  - GET /crt 可下载自签名证书
"""

import multiprocessing
import json
import os
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse

UPSTREAM_BASE = "https://api.llm.ustc.edu.cn"
LISTEN_HOST = "0.0.0.0"
HTTP_PORT = 6790
HTTPS_PORT = 6789

# HTTPS 证书路径
SSL_CERTFILE = os.path.join(os.path.dirname(__file__), "server.crt")
SSL_KEYFILE = os.path.join(os.path.dirname(__file__), "server.key")

# 自定义 SSL context —— 显式确保 SNI 为 api.llm.ustc.edu.cn
# httpx 默认从 URL hostname 提取 SNI，但这里显式创建 context 以应对
# 需要覆盖 SNI 的边缘场景（如通过 IP 连接但携带特定 SNI）。
SSL_CTX = ssl.create_default_context()


def _make_client() -> httpx.AsyncClient:
    """创建一个指向 USTC API 的异步 HTTPX 客户端。

    通过 verify 参数传入自定义 SSL context，
    确保 TLS 握手时发送的 SNI 为 api.llm.ustc.edu.cn。
    """
    return httpx.AsyncClient(
        base_url=UPSTREAM_BASE,
        verify=SSL_CTX,
        timeout=httpx.Timeout(120.0, connect=10.0),
    )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动时创建共享 HTTPX 客户端，关闭时清理。"""
    async with _make_client() as client:
        app.state.client = client
        yield


app = FastAPI(lifespan=lifespan)


@app.api_route("/", methods=["HEAD", "GET"])
async def health():
    """健康检查：OpenAI 客户端（如 ChatGPT-Next-Web, LobeChat 等）
    启动时可能 GET 或 HEAD /，直接返回 200。"""
    return Response(status_code=200)


@app.api_route("/crt", methods=["GET"])
async def download_cert():
    """下载自签名证书（server.crt），方便本地 wget/浏览器获取。

    用法：
        wget http://<vlab-ip>:6789/crt
        # 或
        curl -O http://<vlab-ip>:6789/crt
    """
    if not os.path.exists(SSL_CERTFILE):
        return Response(status_code=404, content="Certificate file not found")

    with open(SSL_CERTFILE, "rb") as f:
        cert_data = f.read()

    return Response(
        content=cert_data,
        media_type="application/x-pem-file",
        headers={
            "Content-Disposition": 'attachment; filename="server.crt"',
        },
    )


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def proxy(path: str, request: Request):
    """通用代理处理器：将所有请求透明转发到 USTC API。

    关键行为：
    - 保留原始 Authorization header，不转换、不替换
    - 剥离 hop-by-hop headers（host, transfer-encoding, connection）
    - 透传 query parameters
    - 透传请求体（JSON / 流式 SSE 等）
    """
    # 1. 构建转发 headers —— 保留原始 auth
    headers = dict(request.headers)
    for h in ["host", "transfer-encoding", "connection"]:
        headers.pop(h, None)

    # 2. 读取请求体
    body = await request.body()

    # 3. 构建 query string
    qs = ("?" + request.url.query) if request.url.query else ""

    # 4. 判断是否为流式请求（检查请求体或上游响应头）
    is_stream = False
    if "stream" in str(body).lower():
        try:
            body_json = json.loads(body)
            if body_json.get("stream", False):
                is_stream = True
        except (json.JSONDecodeError, TypeError):
            pass

    # 5. 转发到上游
    if is_stream:
        # 流式路径：使用 stream=True 让 httpx 逐块读取上游响应
        req = app.state.client.build_request(
            method=request.method,
            url=f"/{path}{qs}",
            headers=headers,
            content=body,
        )
        upstream_resp = await app.state.client.send(req, stream=True)

        resp_headers = dict(upstream_resp.headers)
        for h in ["transfer-encoding", "connection"]:
            resp_headers.pop(h, None)

        return StreamingResponse(
            content=upstream_resp.aiter_bytes(),
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )
    else:
        # 非流式路径：用 request() 完整缓冲后再返回
        upstream_resp = await app.state.client.request(
            method=request.method,
            url=f"/{path}{qs}",
            headers=headers,
            content=body,
        )
        resp_headers = dict(upstream_resp.headers)
        for h in ["transfer-encoding", "connection"]:
            resp_headers.pop(h, None)

        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
        )


def _run_server(host: str, port: int, certfile: str | None = None,
                keyfile: str | None = None) -> None:
    """在指定端口启动 uvicorn 服务器。"""
    ssl_kwargs = {}
    if certfile and keyfile and os.path.exists(certfile) and os.path.exists(keyfile):
        ssl_kwargs = dict(ssl_certfile=certfile, ssl_keyfile=keyfile)

    protocol = "https" if ssl_kwargs else "http"
    print(f"  ▶ {protocol.upper()} 服务器: {protocol}://{host}:{port} -> {UPSTREAM_BASE}")
    uvicorn.run(app, host=host, port=port, **ssl_kwargs)


if __name__ == "__main__":
    print(f"🚀 透明代理启动中...")
    print(f"📌 SNI: api.llm.ustc.edu.cn (由 SSL context 确保)")
    print()

    # 检查证书是否存在
    cert_exists = os.path.exists(SSL_CERTFILE) and os.path.exists(SSL_KEYFILE)

    processes = []

    # HTTP 服务器（6789）
    p_http = multiprocessing.Process(
        target=_run_server,
        args=(LISTEN_HOST, HTTP_PORT),
        daemon=True,
    )
    p_http.start()
    processes.append(("HTTP", HTTP_PORT, p_http))

    # HTTPS 服务器（6790）
    if cert_exists:
        p_https = multiprocessing.Process(
            target=_run_server,
            args=(LISTEN_HOST, HTTPS_PORT, SSL_CERTFILE, SSL_KEYFILE),
            daemon=True,
        )
        p_https.start()
        processes.append(("HTTPS", HTTPS_PORT, p_https))
    else:
        print(f"  ⚠ 未找到证书文件，跳过 HTTPS 服务器")
        print(f"    生成证书: openssl req -x509 -newkey rsa:2048 ...")

    print()
    print(f"  证书下载: http://{LISTEN_HOST}:{HTTP_PORT}/crt")
    print(f"  Ctrl+C 停止所有服务器")

    try:
        # 等待所有进程
        for name, port, proc in processes:
            proc.join()
    except KeyboardInterrupt:
        print("\n⏹ 正在停止所有服务器...")
        for name, port, proc in processes:
            proc.terminate()
            proc.join()