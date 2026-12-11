#!/usr/bin/env python3
"""Expose a local OpenAI-compatible model to an authorized Agent Base server."""
from __future__ import annotations

import argparse
import getpass
import hmac
import http.client
import ipaddress
import os
import socket
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


ENDPOINTS = {
    "/v1/models": "GET",
    "/v1/chat/completions": "POST",
    "/v1/responses": "POST",
}
MAX_REQUEST_BYTES = 32 * 1024 * 1024


def local_endpoint(value):
    try:
        url = urlsplit(value)
        local = url.hostname == "localhost" or ipaddress.ip_address(url.hostname).is_loopback
        port = url.port
    except (TypeError, ValueError):
        local = False
    if (not local or url.scheme not in {"http", "https"} or url.username is not None
            or url.query or url.fragment or port == 0
            or any(not 33 <= ord(character) <= 126 for character in value)):
        raise argparse.ArgumentTypeError("本地模型 API 必须是回环地址，例如 http://127.0.0.1:11434/v1")
    return url


class ModelBridge(ThreadingHTTPServer):
    def __init__(self, address, *, allowed_servers, token, local_api, local_key, tls):
        self.address_family = socket.AF_INET6 if ipaddress.ip_address(address[0]).version == 6 else socket.AF_INET
        self.allowed_servers = frozenset(allowed_servers)
        self.authorization = ("Bearer " + token).encode("ascii")
        self.local_api = local_api
        self.local_key = local_key
        self.tls = tls
        super().__init__(address, ModelRequest)

    def verify_request(self, request, address):
        ip = ipaddress.ip_address(address[0])
        # A dual-stack socket can represent an IPv4 peer as a mapped IPv6 address.
        return (getattr(ip, "ipv4_mapped", None) or ip) in self.allowed_servers

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(15)
        try:
            return self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False), address
        except OSError:
            request.close()
            raise


class ModelRequest(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def handle_expect_100(self):
        self.send_error(417)
        return False

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def forward(self):
        self.close_connection = True
        credentials = self.headers.get_all("Authorization", [])
        if (len(credentials) != 1 or not hmac.compare_digest(
                credentials[0].encode("latin-1"), self.server.authorization)):
            self.send_error(401)
            return
        path = self.path
        if path not in ENDPOINTS:
            self.send_error(404)
            return
        if self.command != ENDPOINTS[path]:
            self.send_error(405)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
            self.send_error(400)
            return
        body = None
        if self.command == "POST":
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 10:
                self.send_error(411)
                return
            size = int(lengths[0])
            if size > MAX_REQUEST_BYTES:
                self.send_error(413)
                return
            body = self.rfile.read(size)
            if len(body) != size:
                self.send_error(400)
                return
        self.forward_to_local_model(path, body)

    def forward_to_local_model(self, path, body):
        url = self.server.local_api
        connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        upstream = connection(url.hostname, url.port, timeout=300)
        headers = {"Accept": "application/json, text/event-stream"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.server.local_key:
            headers["Authorization"] = "Bearer " + self.server.local_key
        try:
            try:
                upstream.request(self.command, url.path.rstrip("/") + path[len("/v1"):], body, headers)
                response = upstream.getresponse()
            except (OSError, http.client.HTTPException):
                self.send_error(502)
                return
            if 300 <= response.status < 400:
                self.send_error(502)
                return
            self.send_response(response.status)
            self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            length = response.getheader("Content-Length")
            if length is not None and not response.chunked and length.isascii() and length.isdecimal():
                self.send_header("Content-Length", length)
            self.end_headers()
            while chunk := response.read1(64 * 1024):
                self.wfile.write(chunk)
        except (OSError, http.client.HTTPException):
            pass
        finally:
            upstream.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True, type=ipaddress.ip_address, help="本机供 Agent Base 访问的网卡 IP")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--allow-server", required=True, action="append", type=ipaddress.ip_address,
                        help="Agent Base 发起连接时的来源 IP，可重复指定")
    parser.add_argument("--local-api", required=True, type=local_endpoint, help="例如 http://127.0.0.1:11434/v1")
    parser.add_argument("--tls-cert", required=True, help="服务器信任的 TLS 证书链 PEM")
    parser.add_argument("--tls-key", required=True, help="TLS 私钥 PEM")
    args = parser.parse_args()
    if args.listen.is_unspecified or not 1 <= args.port <= 65535:
        parser.error("请指定网卡 IP 和 1–65535 的监听端口")
    token = os.environ.get("AGENT_BASE_BRIDGE_TOKEN") or getpass.getpass("Agent Base 访问令牌：")
    if len(token) < 32 or any(not 33 <= ord(character) <= 126 for character in token):
        parser.error("访问令牌须至少 32 个可见 ASCII 字符")
    local_key = os.environ.get("LOCAL_MODEL_API_KEY")
    if local_key and any(not 33 <= ord(character) <= 126 for character in local_key):
        parser.error("本地模型 API Key 须使用可见 ASCII 字符")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        tls.load_cert_chain(args.tls_cert, args.tls_key)
        with ModelBridge((str(args.listen), args.port), allowed_servers=args.allow_server,
                         token=token, local_api=args.local_api, local_key=local_key, tls=tls) as bridge:
            print(f"本地模型转发已监听 {args.listen}:{args.port}。按 Ctrl+C 停止。", flush=True)
            bridge.serve_forever()
    except OSError as error:
        parser.exit(1, f"无法启动本地模型转发：{error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
