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
  3. 提供 http://127.0.0.1:8787/api/local-token，页面一打开就自己来拿；
  4. 提供 /api/panel/info 与 /api/panel/update，面板检测到新版本时可以把新版
     写回仓库根目录的 manager.html（先备份成 manager.html.bak，再原子替换）。

Token 只在内存里，不落盘、不打印完整值、也不会上传；服务只监听 127.0.0.1。
"""

import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANAGER = ROOT / "manager.html"
DEFAULT_PORT = 8787
APP_SECRET = os.environ.get("GITCYDIA_APP_SECRET", "").strip()
STAGED_FILES = {}
STAGED_LOCK = threading.Lock()

PANEL_VERSION_RE = re.compile(r"PANEL_VERSION\s*=\s*['\"]([^'\"]+)['\"]")
PANEL_MAX_BYTES = 8 * 1024 * 1024


def panel_version_of(data: bytes) -> str:
    """从面板 HTML 里取 PANEL_VERSION，取不到返回空串。"""
    m = PANEL_VERSION_RE.search(data.decode("utf-8", "replace"))
    return m.group(1) if m else ""


def origin_is_loopback(origin: str) -> bool:
    """只允许本机面板发起写操作，防止任意网页 POST 过来替换面板。

    file:// 打开时浏览器发的 Origin 是 null，这种情况不授权写入（降级成下载文件）。
    """
    return bool(re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
                         (origin or "").strip()))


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
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?")[0]

        if path == "/api/panel/update":
            if not origin_is_loopback(self.headers.get("Origin") or ""):
                self._json({"error": "只接受本机页面的更新请求"}, 403)
                return

            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > PANEL_MAX_BYTES:
                self._json({"error": "内容为空或超过 8MB"}, 400)
                return

            body = self.rfile.read(length)
            head = body[:4096].upper()
            if b"<!DOCTYPE HTML" not in head and b"<HTML" not in head:
                self._json({"error": "内容不像 HTML，拒绝写入"}, 400)
                return
            new_ver = panel_version_of(body)
            if not new_ver:
                self._json({"error": "缺少 PANEL_VERSION，拒绝写入"}, 400)
                return

            backup = MANAGER.with_name(MANAGER.name + ".bak")
            try:
                if MANAGER.is_file():
                    shutil.copy2(MANAGER, backup)
                tmp = MANAGER.with_name(MANAGER.name + ".tmp")
                tmp.write_bytes(body)
                os.replace(tmp, MANAGER)   # 原子替换，写一半断电也不会留下半个文件
            except OSError as e:
                self._json({"error": "写入失败：" + str(e)}, 500)
                return

            print("  面板已更新 → v%s（旧版备份在 %s）" % (new_ver, backup.name))
            self._json({"ok": True, "version": new_ver, "bytes": len(body),
                        "backup": str(backup)})
            return

        if path == "/api/stage-files":
            secret = self.headers.get("X-App-Secret", "")
            if not APP_SECRET or not hmac.compare_digest(secret, APP_SECRET):
                self._json({"error": "forbidden"}, 403)
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(max(0, min(length, 1024 * 1024)))
                payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception as e:
                self._json({"error": "bad json: " + str(e)}, 400)
                return

            items = []
            for p_str in payload.get("paths") or []:
                try:
                    p = Path(str(p_str)).resolve()
                    if not p.is_file() or p.suffix.lower() != ".deb":
                        continue
                    fid = uuid.uuid4().hex
                    with STAGED_LOCK:
                        STAGED_FILES[fid] = p
                    items.append({"id": fid, "name": p.name, "size": p.stat().st_size})
                except Exception:
                    continue
            self._json({"items": items})
            return

        self._json({"error": "not found"}, 404)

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

        if path == "/api/panel/info":
            try:
                data = MANAGER.read_bytes()
            except OSError as e:
                self._json({"error": "读不到 manager.html：" + str(e)}, 500)
                return
            self._json({
                "version": panel_version_of(data),
                "path": str(MANAGER),
                "bytes": len(data),
            })
            return

        if APP_SECRET and path.startswith("/api/staged-file/"):
            fid = path[len("/api/staged-file/"):]
            with STAGED_LOCK:
                target = STAGED_FILES.pop(fid, None)
            if not target or not target.is_file():
                self._json({"error": "not found"}, 404)
                return
            try:
                size = target.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with target.open("rb") as fp:
                    while True:
                        chunk = fp.read(256 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except Exception:
                pass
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

    if APP_SECRET:
        # 桌面 App 模式下后台查询登录名，不阻塞窗口启动
        def _bg_whoami():
            Handler.login = whoami(Handler.token)
        threading.Thread(target=_bg_whoami, daemon=True).start()

        # 父进程退出后自动结束，避免残留后台服务
        parent_pid = os.getppid()
        def _watch_parent():
            while True:
                time.sleep(2)
                if os.getppid() != parent_pid:
                    os._exit(0)
                try:
                    os.kill(parent_pid, 0)
                except OSError:
                    os._exit(0)
        threading.Thread(target=_watch_parent, daemon=True).start()
    else:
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
        print("启动失败：" + str(e), flush=True)
        return 1

    if APP_SECRET:
        print("READY " + url, flush=True)

    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
