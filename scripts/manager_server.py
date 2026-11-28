#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
manager_server.py —— 本地打开管理面板，并把本机 GitHub Token 自动交给页面。

浏览器出于安全限制，不允许 file:// 页面读取本地文件，所以「自动读取本机 Token」
必须借助一个小小的本地服务：

    python3 scripts/manager_server.py          # 自动开浏览器
    python3 scripts/manager_server.py --no-open

macOS 上直接双击仓库根目录的 start_manager.command 即可，等价于上面第一条。

它会：
  1. 依次尝试从 环境变量 / gh CLI / git credential / macOS 钥匙串 / ~/.config/gh
     取到本机已登录的 GitHub Token；
  2. 把仓库根目录的 manager.html 作为首页提供出来；
  3. 提供 http://127.0.0.1:8787/api/local-token，页面一打开就自己来拿。

Token 只在内存里，不落盘、不打印完整值、也不会上传；服务只监听 127.0.0.1。
"""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANAGER = ROOT / "manager.html"
DEFAULT_PORT = 8787


# --------------------------------------------------------------------------
# Token 发现
# --------------------------------------------------------------------------
def _run(cmd, stdin=None, timeout=8):
    """跑一个命令，失败一律返回空字符串，绝不抛异常。"""
    try:
        r = subprocess.run(
            cmd, input=stdin, capture_output=True, text=True, timeout=timeout
        )
        if r.returncode == 0:
            return (r.stdout or "").strip()
    except Exception:
        pass
    return ""


def _looks_like_token(s):
    if not s:
        return False
    s = s.strip()
    # ghp_ / gho_ / ghu_ / ghs_ / ghr_ / github_pat_
    if re.fullmatch(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})", s):
        return True
    # 部分 git credential 里放的是 40 位老式 token
    return bool(re.fullmatch(r"[0-9a-f]{40}", s))


def _from_env():
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT"):
        v = os.environ.get(key, "").strip()
        if _looks_like_token(v):
            return v, "环境变量 " + key
    return None, None


def _from_gh_cli():
    v = _run(["gh", "auth", "token"])
    if _looks_like_token(v):
        return v, "gh CLI（gh auth token）"
    return None, None


def _from_gh_config():
    cfg = Path.home() / ".config" / "gh" / "hosts.yml"
    if not cfg.is_file():
        return None, None
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None, None
    m = re.search(r"oauth_token:\s*(\S+)", text)
    if m and _looks_like_token(m.group(1)):
        return m.group(1), "gh 配置文件 hosts.yml"
    return None, None


def _from_git_credential():
    payload = "protocol=https\nhost=github.com\n\n"
    out = _run(["git", "credential", "fill"], stdin=payload)
    for line in out.splitlines():
        if line.startswith("password="):
            v = line.split("=", 1)[1].strip()
            if _looks_like_token(v):
                return v, "git credential（系统钥匙串）"
    return None, None


def _from_macos_keychain():
    if sys.platform != "darwin":
        return None, None
    for args in (
        ["security", "find-internet-password", "-s", "github.com", "-w"],
        ["security", "find-generic-password", "-s", "gh:github.com", "-w"],
    ):
        v = _run(args, timeout=6)
        if _looks_like_token(v):
            return v, "macOS 钥匙串"
    return None, None


def find_token():
    for fn in (_from_env, _from_gh_cli, _from_gh_config,
               _from_git_credential, _from_macos_keychain):
        try:
            token, source = fn()
        except Exception:
            token, source = None, None
        if token:
            return token, source
    return None, None


def mask(token):
    if not token:
        return "(none)"
    if len(token) <= 12:
        return token[:4] + "…"
    return token[:7] + "…" + token[-4:]


def whoami(token):
    """问一下 GitHub 这个 Token 属于谁，用来在面板上显示身份。"""
    if not token:
        return None
    out = _run([
        "curl", "-s", "-m", "8",
        "-H", "Authorization: Bearer " + token,
        "-H", "Accept: application/vnd.github+json",
        "https://api.github.com/user",
    ], timeout=12)
    if not out:
        return None
    try:
        d = json.loads(out)
        return d.get("login") if isinstance(d, dict) else None
    except Exception:
        return None


def detect_slug():
    """从 git remote 猜 owner/repo。"""
    out = _run(["git", "-C", str(ROOT), "remote", "get-url", "origin"], timeout=6)
    if not out:
        return ""
    m = re.search(r"github\.com[:/]+([^/]+)/([^/\s]+?)(?:\.git)?$", out)
    if m:
        return m.group(1) + "/" + m.group(2)
    return ""


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(SimpleHTTPRequestHandler):
    token = None
    token_source = None
    slug = ""
    login = None

    def log_message(self, fmt, *args):  # 安静一点，只报页面请求
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]

        if path in ("/api/local-token", "/api/token"):
            self._json({
                "token": self.token or "",
                "source": self.token_source or "",
                "slug": self.slug or "",
                "login": self.login or "",
            })
            return

        if path in ("/", "/index.html", "/manager.html"):
            try:
                data = MANAGER.read_bytes()
            except Exception as e:
                self._json({"error": "读不到 manager.html：" + str(e)}, 500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/favicon.ico":
            f = ROOT / "icons" / "repo.png"
            if f.is_file():
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(204)
            self.end_headers()
            return

        self._json({"error": "not found"}, 404)


def port_free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main():
    import argparse

    ap = argparse.ArgumentParser(description="本地打开 GitCydia 管理面板并自动填入 Token")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--slug", default="", help="owner/repo，默认从 git remote 读取")
    args = ap.parse_args()

    if not MANAGER.is_file():
        print("找不到 manager.html，确认脚本放在仓库的 scripts/ 目录下")
        return 1

    port = args.port
    for _ in range(20):
        if port_free(port):
            break
        port += 1
    else:
        print("找不到空闲端口")
        return 1

    Handler.token, Handler.token_source = find_token()
    Handler.slug = args.slug or detect_slug()
    Handler.login = whoami(Handler.token)

    url = "http://127.0.0.1:%d/" % port
    print("")
    print("  GitCydia Manager")
    print("  " + "-" * 46)
    print("  地址    : " + url)
    print("  仓库    : " + (Handler.slug or "(未检测到，请在面板里填)"))
    if Handler.token:
        print("  Token   : %s  来源：%s" % (mask(Handler.token), Handler.token_source))
        if Handler.login:
            print("  账号    : " + Handler.login)
        if Handler.login and Handler.slug:
            print("  权限    : 见面板右上角（只读会明确提示）")
    else:
        print("  Token   : 未找到，请用 gh auth login 登录，或在面板里手动填")
    print("  " + "-" * 46)
    print("  关掉这个窗口即停止服务")
    print("")

    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as e:
        print("启动失败：" + str(e))
        return 1

    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
