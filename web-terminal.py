#!/usr/bin/env python3
"""Validate Web terminal settings and start ttyd without shell interpolation."""

import os
import sys
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass(frozen=True)
class Terminal:
    port: int
    credential: str | None


def credential(user, password):
    if not user or not password:
        raise ValueError("终端用户名和密码必须同时设置且非空")
    if ":" in user or any(ord(c) < 32 or ord(c) == 127 for c in user + password):
        raise ValueError("终端用户名不能含冒号，凭据不能含控制字符")
    # ttyd 1.7.3 uses fixed 256-byte buffers for Base64 credentials/HTTP headers.
    value = f"{user}:{password}"
    if len(value.encode("utf-8")) > 186:
        raise ValueError("终端用户名与密码合计（含冒号）不能超过 186 字节")
    return value


def terminal_settings(env, name):
    ssh_password = env.get("SSH_PWD", "")
    if ssh_password == "pwd123":
        raise ValueError("SSH_PWD=pwd123 是旧镜像公开密码，请设置新的密码")
    if any(ord(c) < 32 or ord(c) == 127 for c in ssh_password):
        raise ValueError("SSH_PWD 不能含控制字符")
    value = env.get("TTYD_P1" if name == "p1" else "TTYD_P2", "")
    if name == "p2" and not value:
        return None
    port = (env.get("TTYD_PORT") or "7681") if name == "p1" else "7682"
    auth = None
    if value:
        parts = value.split(":", 2)
        port = parts[0] or port
        if len(parts) > 1:
            if len(parts) != 3:
                raise ValueError(f"TTYD_{name.upper()} 格式应为 端口:用户:密码")
            if parts[1] or parts[2]:
                auth = credential(parts[1], parts[2])
    elif name == "p1" and env.get("TTYD"):
        parts = env["TTYD"].split(":", 1)
        if len(parts) != 2:
            raise ValueError("TTYD 格式应为 用户:密码")
        auth = credential(*parts)
    if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError(f"TTYD_{name.upper()} 端口必须在 1–65535 之间")
    if auth is None and ssh_password:
        auth = credential(env.get("SSH_USER") or "zv", ssh_password)
    return Terminal(int(port), auth)


SETUP_PAGE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ZVPS-Super · 尚未启用终端</title>
<style>body{font:18px/1.7 system-ui,sans-serif;max-width:720px;margin:12vh auto;padding:24px;color:#243047;background:#f6f8fb}code{background:#e8edf5;padding:3px 6px;border-radius:4px}</style>
<h1>请先设置终端密码</h1>
<p>应用正在运行。Web 终端已禁用，配置密码后才能使用。</p>
<p>在平台的环境变量设置中添加 <code>SSH_PWD</code>，填入你自己的密码，然后重新部署或重启应用。终端默认用户名为 <code>zv</code>；设置了 <code>SSH_USER</code> 时使用该用户名。</p>
<p>也可以单独设置终端：<code>TTYD_P1=7681:admin:你的密码</code>，然后重新部署或重启。</p>
</html>""".encode("utf-8")


class SetupHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self.send_error(403, "Web terminal is disabled")
            return
        if self.path.split("?", 1)[0] not in ("/", "/healthz"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(SETUP_PAGE)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(SETUP_PAGE)

    do_HEAD = do_GET

    def log_message(self, format, *args):
        pass


def main():
    settings = {name: terminal_settings(os.environ, name) for name in ("p1", "p2")}
    if settings["p2"] and settings["p1"].port == settings["p2"].port:
        raise ValueError("两个终端不能使用同一端口")
    action = sys.argv[1]
    if action == "ports":
        print(f"{settings['p1'].port}:{settings['p2'].port if settings['p2'] else ''}")
        return
    terminal = settings[action]
    if terminal is None:
        raise ValueError("第二终端未启用")
    if terminal.credential:
        print(f"🔐 {action}: Web 终端已启用密码鉴权（端口 {terminal.port}）", flush=True)
        # Level 3 logs errors/warnings only. Default level 7 prints Base64 passwords.
        os.execv("/usr/local/bin/ttyd", ["ttyd", "-d", "3", "-c", terminal.credential,
                                      "-p", str(terminal.port), "-W", "bash"])
    print(f"🔒 {action}: 未设置密码，终端禁用；端口 {terminal.port} 仅提供配置提示页", flush=True)
    ThreadingHTTPServer(("0.0.0.0", terminal.port), SetupHandler).serve_forever()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, IndexError) as error:
        print(f"❌ Web 终端配置错误: {error}", file=sys.stderr)
        sys.exit(1)
