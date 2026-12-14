#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitCydia Manager —— APT 仓库构建器

扫描 debs/ 目录下的 .deb 文件，解析 control 元数据，
生成 Cydia / Sileo / Zebra 均可使用的 flat APT 仓库到 public/。

不依赖 dpkg-deb / apt-ftparchive，纯标准库实现（zstd 可选）。
"""

from __future__ import annotations

import argparse
import base64
import bz2
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Packages 文件中字段的输出顺序
FIELD_ORDER = [
    "Package", "Name", "Version", "Architecture", "Section", "Priority",
    "Maintainer", "Author", "Depends", "Pre-Depends", "Recommends", "Suggests",
    "Conflicts", "Replaces", "Provides", "Installed-Size", "Filename", "Size",
    "MD5sum", "SHA1", "SHA256", "Icon", "Depiction", "SileoDepiction",
    "Jailbreak", "Tag", "Homepage", "Description",
]

# 越狱环境。deb 数据文件的落盘位置决定归属，参考资料：
#   rootful  → 文件直接写进 /（Library、usr、Applications…）
#   rootless → 文件写在 /var/jb 下（iOS 15+ 的 /private/preboot 引导根）
#   roothide → 文件写在随机 jbroot（/var/containers/Bundle/Application/.jbroot-xxx），
#              deb 里的路径看着和 rootful 一样，靠 .jbroot 标记 + 架构区分
# 根目录（debs/ 下没进分类文件夹）的包归到这个分类
UNCATEGORIZED_SLUG = "uncategorized"

# 老设备（iOS 10 以下）不信任 Let's Encrypt 根证书，装源会报
# 「Method https has died unexpectedly」；源主页给一条装根证书的入口。
# 该站点的证书链挂在 GlobalSign Root CA 下，且仍支持 TLS 1.0 + CBC，
# 老设备自己就能打开。可在 config/repo.json 用 certUrl 覆盖。
DEFAULT_CERT_URL = "https://ios-certificates.gujiangjiang.com/"
JB_LABELS = {
    "rootful": "Rootful",
    "rootless": "Rootless",
    "roothide": "RootHide",
    "unknown": "未识别",
}
JB_DESC = {
    "rootful": "装在系统根目录，iOS 14 及更早 / fakefs",
    "rootless": "装在 /var/jb，iOS 15+ 主流方案",
    "roothide": "装在随机 jbroot，反检测方案",
    "unknown": "无法从 deb 判断，需手动指定",
}
# 32 / 64 位：读 deb 里可执行文件的 Mach-O 头得出，与越狱环境无关
BITS_LABELS = {
    "32": "纯 32 位",
    "64": "64 位",
    "universal": "通用 32+64",
    "unknown": "未识别",
}


# --------------------------------------------------------------------------
# iOS 版本要求：从 Depends 里的 firmware (...) 抽出来
#   Depends: mobilesubstrate, firmware (>= 15.0), preferenceloader
# → 最低 15.0；firmware (<< 18.0) 这种是「不含 18.0」的上限
# --------------------------------------------------------------------------
FW_RE = re.compile(r"firmware\s*\(\s*(>=|<=|>>|<<|=|>|<)\s*([0-9][0-9.]*)\s*\)", re.I)


def ver_tuple(text: str) -> tuple[int, int, int]:
    parts = [p for p in str(text or "").strip().rstrip(".").split(".") if p.isdigit()]
    while len(parts) < 3:
        parts.append("0")
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def parse_firmware_range(depends: str) -> dict:
    """返回 {'min': '15.0'|'', 'max': '18.0'|'', 'max_strict': bool}"""
    lo, hi, hi_strict = "", "", False
    for op, ver in FW_RE.findall(depends or ""):
        ver = ver.rstrip(".")
        if op in (">=", ">", ">>", "="):
            if not lo or ver_tuple(ver) > ver_tuple(lo):
                lo = ver
        else:
            if not hi or ver_tuple(ver) < ver_tuple(hi):
                hi, hi_strict = ver, op in ("<<", "<")
    return {"min": lo, "max": hi, "max_strict": hi_strict,
            "text": firmware_text(lo, hi, hi_strict)}


def firmware_text(lo: str, hi: str, hi_strict: bool) -> str:
    if lo and hi:
        return f"iOS {lo} ~ {'< ' if hi_strict else '≤ '}{hi}"
    if lo:
        return f"iOS ≥ {lo}"
    if hi:
        return f"iOS {'< ' if hi_strict else '≤ '}{hi}"
    return ""
# 会出现在根目录的顶层目录名，用来判断「是否直接装在系统根」
ROOT_TOPS = {
    "Library", "usr", "Applications", "System", "bin", "sbin", "etc",
    "private", "var", "Developer", "cores",
}


# --------------------------------------------------------------------------
# deb 解析
# --------------------------------------------------------------------------

def _ar_members(data: bytes):
    """解析 ar 归档，逐个产出 (name, payload)。"""
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("不是合法的 ar 归档（deb 文件损坏？）")
    off = 8
    total = len(data)
    while off + 60 <= total:
        header = data[off:off + 60]
        if header[58:60] != b"`\n":
            break
        raw_name = header[0:16].decode("utf-8", "replace").strip()
        raw_size = header[48:58].decode("utf-8", "replace").strip()
        try:
            size = int(raw_size)
        except ValueError:
            break
        start = off + 60
        end = start + size
        yield raw_name.rstrip("/"), data[start:end]
        off = end + (size % 2)  # ar 成员按偶数对齐


def _decompress(name: str, blob: bytes) -> bytes:
    if name.endswith(".gz"):
        return gzip.decompress(blob)
    if name.endswith(".xz") or name.endswith(".lzma"):
        return lzma.decompress(blob)
    if name.endswith(".bz2"):
        return bz2.decompress(blob)
    if name.endswith(".zst") or name.endswith(".zstd"):
        try:
            import zstandard  # type: ignore
            return zstandard.ZstdDecompressor().decompress(blob)
        except ImportError:
            proc = subprocess.run(["zstd", "-d", "-c"], input=blob,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if proc.returncode != 0:
                raise RuntimeError("需要 zstd 解压支持，请先安装 zstandard 或 zstd 命令")
            return proc.stdout
    return blob


def read_deb_control(deb_path: Path) -> str:
    """从 .deb 中取出 control 文本。"""
    data = deb_path.read_bytes()
    control_tar = None
    for name, blob in _ar_members(data):
        if name.startswith("control.tar"):
            control_tar = (name, blob)
            break
    if control_tar is None:
        raise ValueError(f"{deb_path.name}: 找不到 control.tar")

    tar_bytes = _decompress(control_tar[0], control_tar[1])
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            if os.path.basename(member.name) == "control" and member.isfile():
                raw = tf.extractfile(member)
                if raw is None:
                    break
                return raw.read().decode("utf-8", "replace")
    raise ValueError(f"{deb_path.name}: control 文件缺失")


# --------------------------------------------------------------------------
# 架构识别（读 deb 里真实的 Mach-O 头，不看 control 的 Architecture）
# --------------------------------------------------------------------------
# control 里的 Architecture 只代表「越狱环境」（iphoneos-arm = rootful 传统 /
# iphoneos-arm64 = rootless），跟 32/64 位没有必然关系：很多 64 位 rootful 包
# 写的也是 iphoneos-arm。要区分 32 位老包，只能看可执行文件里的 CPU 类型。

ARM32_SUBTYPES = {
    5: "armv4t", 6: "armv6", 7: "armv5", 8: "xscale",
    9: "armv7", 10: "armv7f", 11: "armv7s", 12: "armv7k",
    13: "armv8", 14: "armv6m", 15: "armv7m", 16: "armv7em",
}
BITS32 = {"armv4t", "armv5", "armv6", "armv6m", "armv7", "armv7f",
          "armv7s", "armv7k", "armv7m", "armv7em", "armv8", "arm64_32"}
BITS64 = {"arm64", "arm64e"}

# 明显不是可执行文件的扩展名，扫 data.tar 时直接跳过，省得白读
SKIP_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".pdf", ".svg",
    ".plist", ".strings", ".json", ".html", ".htm", ".css", ".js", ".txt",
    ".md", ".xml", ".yml", ".yaml", ".db", ".sqlite", ".zip", ".ttf", ".otf",
    ".woff", ".woff2", ".car", ".nib", ".pngx", ".mov", ".mp4", ".mp3", ".caf",
}


def _arch_from_cpu(cputype: int, subtype: int) -> str:
    sub = subtype & 0x00FFFFFF
    if cputype == 12:                      # CPU_TYPE_ARM
        return ARM32_SUBTYPES.get(sub, "armv7")
    if cputype == 0x0100000C:              # CPU_TYPE_ARM64
        return "arm64e" if sub == 2 else "arm64"
    if cputype == 0x0200000C:              # CPU_TYPE_ARM64_32（指针 32 位）
        return "arm64_32"
    if cputype == 7:
        return "i386"
    if cputype == 0x01000007:
        return "x86_64"
    return ""


def macho_archs(head: bytes) -> set[str]:
    """从文件头解析 Mach-O（含 fat 通用二进制）里包含的 CPU 架构。"""
    if len(head) < 8:
        return set()
    magic = head[:4]
    if magic in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        endian, fat64 = ">", magic == b"\xca\xfe\xba\xbf"
    elif magic in (b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"):
        endian, fat64 = "<", magic == b"\xbf\xba\xfe\xca"
    elif magic == b"\xce\xfa\xed\xfe":
        endian, fat64 = "<", False
    elif magic == b"\xfe\xed\xfa\xce":
        endian, fat64 = ">", False
    elif magic == b"\xcf\xfa\xed\xfe":
        endian, fat64 = "<", True
    elif magic == b"\xfe\xed\xfa\xcf":
        endian, fat64 = ">", True
    else:
        return set()

    if magic in (b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xce",
                 b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
        cputype, subtype = struct.unpack(endian + "II", head[4:12])
        one = _arch_from_cpu(cputype, subtype)
        return {one} if one else set()
    nfat = struct.unpack(endian + "I", head[4:8])[0]
    entry = 32 if fat64 else 20
    out = set()
    for i in range(min(nfat, 32)):
        off = 8 + i * entry
        if off + 12 > len(head):
            break
        cputype, subtype = struct.unpack(endian + "II", head[off:off + 8])
        one = _arch_from_cpu(cputype, subtype)
        if one:
            out.add(one)
    return out


def arch_summary(bin_files, control_arch: str = "") -> dict:
    """把架构信息归纳成 32/64/通用，给面板和源索引用。

    bin_files 是 [(文件大小, {架构...}), ...]。判断原则：
      1. 有任何一个文件本身就是 32+64 的通用二进制 → 通用；
      2. 否则看「最大的那个可执行文件」——包里常混着 32 位的辅助小工具
         （比如 CoolBooter 的 helpers），按最大文件算才不会被它们带偏；
      3. 包里没有可执行文件（主题、字体、补丁）→ 只能按环境字段猜。
    """
    files = [(size, set(a)) for size, a in (bin_files or []) if a]
    if files:
        idx = max(range(len(files)), key=lambda i: files[i][0])
        size, archs = files[idx]
        others = [f for i, f in enumerate(files) if i != idx]
        has32 = any(a in BITS32 for a in archs)
        has64 = any(a in BITS64 for a in archs)

        universal = has32 and has64
        if not universal:
            # 主体是单一架构，但包里还有另一架构的「大块头」组件（≥ 主体一半体积）
            # 也算通用；CoolBooter 那种 200KB 小工具带 arm64 切片的不算。
            other = BITS64 if has32 else BITS32
            universal = any(
                s >= size * 0.5 and any(a in other for a in arcs) for s, arcs in others
            )

        if universal:
            tags = sorted({a for _s, arcs in files for a in arcs})
            return {"bits": "universal",
                    "archText": "通用 32+64 · " + " · ".join(tags),
                    "archs": tags}

        tags = sorted({a for _s, arcs in files for a in arcs})
        bits = "64" if has64 else "32"
        text = ("64 位" if has64 else "32 位") + " · " + " · ".join(sorted(archs))
        return {"bits": bits, "archText": text, "archs": tags}

    # 包里没有可执行文件：只能按 control 的 Architecture 粗猜
    ctl = (control_arch or "").strip().lower()
    if "arm64" in ctl:
        return {"bits": "64", "archText": "64 位（按环境推断）", "archs": []}
    return {"bits": "unknown", "archText": "未识别", "archs": []}


def _open_data_tar(name: str, blob: bytes):
    """按压缩后缀打开 data.tar，尽量走流式解压（大包不整体读进内存）。"""
    key = name.rsplit(".", 1)[-1].lower()
    if key in ("gz", "xz", "bz2"):
        try:
            return tarfile.open(fileobj=io.BytesIO(blob), mode="r:" + key)
        except (tarfile.TarError, OSError, EOFError):
            pass
    try:
        return tarfile.open(fileobj=io.BytesIO(_decompress(name, blob)), mode="r:")
    except (tarfile.TarError, OSError, EOFError, RuntimeError):
        return None


def scan_deb_layout(deb_path: Path) -> dict:
    """扫描 data.tar 的文件布局，只记录判定需要的标记位。

    不保存完整文件清单，避免大包（几百兆）把内存吃满。
    """
    flags = {"rootless": False, "roothide": False, "root_level": False,
             "files": 0, "bin_files": [], "binaries": 0}
    try:
        data = deb_path.read_bytes()
    except OSError:
        return flags

    member = None
    for name, blob in _ar_members(data):
        if name.startswith("data.tar"):
            member = (name, blob)
            break
    if member is None:
        return flags

    tf = _open_data_tar(member[0], member[1])
    if tf is None:
        return flags

    with tf:
        for info in tf:
            name = info.name
            if name.startswith("./"):
                name = name[2:]
            if not name or name == ".":
                continue
            flags["files"] += 1
            if ".jbroot" in name.lower():
                flags["roothide"] = True
            if name == "var/jb" or name.startswith("var/jb/"):
                flags["rootless"] = True
            if name.split("/", 1)[0] in ROOT_TOPS:
                flags["root_level"] = True

            # 只读可执行文件的开头，识别 32/64 位（看图/字体/plist 没意义）
            if not info.isfile() or info.size < 16:
                continue
            if os.path.splitext(name.rsplit("/", 1)[-1])[1].lower() in SKIP_EXTS:
                continue
            fh = tf.extractfile(info)
            if fh is None:
                continue
            head = fh.read(4096)
            found = macho_archs(head)
            if found:
                flags["binaries"] += 1
                flags["bin_files"].append((info.size, frozenset(found)))
    return flags


def detect_environment(control: dict, layout: dict) -> dict:
    """判断 deb 面向的越狱环境，返回 {"type": ..., "by": ...}。

    by 表示判定依据：declared（control 显式声明）/ path（文件布局）/ arch（架构推断）/ none。
    """
    declared = (control.get("Jailbreak") or "").strip().lower()
    if declared in JB_LABELS and declared != "unknown":
        return {"type": declared, "by": "declared"}

    if layout.get("roothide"):
        return {"type": "roothide", "by": "path"}
    if layout.get("rootless"):
        return {"type": "rootless", "by": "path"}

    arch = (control.get("Architecture") or "").strip().lower()
    if layout.get("root_level"):
        # 直接装在根目录：iphoneos-arm 是传统 rootful；
        # rootless 一定带 var/jb，所以 arm64/arm64e 只可能是 roothide（或 fakefs rootful）
        if arch in ("iphoneos-arm64", "iphoneos-arm64e"):
            return {"type": "roothide", "by": "arch"}
        return {"type": "rootful", "by": "path"}

    return {"type": "unknown", "by": "none"}


def parse_control(text: str) -> dict:
    """解析 deb822 风格 control 文本，保留字段顺序。

    Description 的续行会被折叠进同一个值（保留换行）。
    """
    fields: dict[str, str] = {}
    current = None
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        if line[0] in (" ", "\t"):
            if current:
                fields[current] += "\n" + line[1:]
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        current = key
        fields[key] = value.strip()
    return fields


def split_description(value: str) -> tuple[str, str]:
    """把 Description 拆成 (短描述, 长描述正文)。"""
    if not value:
        return "", ""
    lines = value.split("\n")
    summary = lines[0].strip()
    body_lines = []
    for line in lines[1:]:
        stripped = line.strip()
        body_lines.append("" if stripped == "." else stripped)
    body = "\n".join(body_lines).strip("\n")
    return summary, body


def fold_description(summary: str, body: str) -> str:
    """把 (短描述, 长描述) 合成为 control 中的 Description 值。"""
    out = [summary or "No description provided."]
    if body:
        for line in body.replace("\r\n", "\n").strip("\n").split("\n"):
            out.append(" ." if not line.strip() else " " + line.rstrip())
    return "\n".join(out)


def format_control(fields: dict) -> str:
    """按固定顺序输出 control / Packages 条目。"""
    ordered = []
    seen = set()
    for key in FIELD_ORDER:
        if key in fields and fields[key] != "":
            ordered.append((key, fields[key]))
            seen.add(key)
    for key, value in fields.items():
        if key not in seen and key not in ("_file", "_mtime") and value != "":
            ordered.append((key, value))

    lines = []
    for key, value in ordered:
        value = str(value)
        if "\n" in value:
            first, _, rest = value.partition("\n")
            lines.append(f"{key}: {first}")
            lines.extend(rest.split("\n"))
        else:
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------

def human_size(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    for unit in ("KB", "MB", "GB"):
        num /= 1024.0
        if num < 1024:
            return f"{num:.1f} {unit}"
    return f"{num:.1f} TB"


def url_join(base: str, path: str) -> str:
    if not path:
        return ""
    if re.match(r"^https?://", path):
        return path
    return base.rstrip("/") + "/" + path.lstrip("/")


def pretty_name(identifier: str) -> str:
    tail = identifier.split(".")[-1]
    return tail.replace("-", " ").replace("_", " ").title()


def slugify_category(raw: str) -> str:
    """目录名 / 分类名 → 安全的 slug（只用小写字母、数字、- 和 _）。"""
    text = str(raw or "").strip().lower()
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"[^a-z0-9_-]", "", text)
    text = re.sub(r"[-_]{2,}", "-", text).strip("-_")
    return text


def prettify_category(slug: str) -> str:
    base = re.sub(r"[-_]+", " ", str(slug or "")).strip()
    return base.title() if base else ""


def dir_category(deb_path: Path, debs_root: Path) -> tuple[str, str]:
    """从 debs/ 下的相对路径推出所属分类。

    返回 (slug, 原始目录名)；直接放在 debs/ 根目录时返回 ("", "")。
    以 . 或 _ 开头的目录（例如 _backup）不参与分类。
    """
    try:
        parts = deb_path.relative_to(debs_root).parts
    except ValueError:
        return "", ""
    if len(parts) < 2:
        return "", ""
    raw = parts[0]
    if raw.startswith(".") or raw.startswith("_"):
        return "", ""
    # 规范化成 slug；中文等非 ASCII 目录名保留原名（面板端规则一致）
    slug = slugify_category(raw) or raw
    return slug, raw


def load_categories(repo_cfg: dict) -> list[dict]:
    """读取 config/repo.json 里的 categories 配置（可选）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(repo_cfg.get("categories") or []):
        if isinstance(item, str):
            item = {"slug": item}
        if not isinstance(item, dict):
            continue
        slug = slugify_category(item.get("slug") or item.get("id") or item.get("name"))
        if not slug or slug in seen:
            continue
        seen.add(slug)
        name = str(item.get("name") or "").strip() or prettify_category(slug)
        try:
            order = int(item.get("order", idx + 1))
        except (TypeError, ValueError):
            order = idx + 1
        out.append({"slug": slug, "name": name, "order": order})
    out.sort(key=lambda c: (c["order"], c["slug"]))
    return out


def merge_categories(configured: list[dict], discovered: dict[str, str]) -> list[dict]:
    """把配置里的分类和磁盘上发现的新目录合并。

    discovered: {slug: 原始目录名}
    """
    by_slug = {c["slug"]: dict(c) for c in configured}
    next_order = max([c["order"] for c in configured] or [0])
    for slug, raw in discovered.items():
        if slug in by_slug:
            continue
        next_order += 1
        name = raw if not raw.isascii() else prettify_category(slug)
        by_slug[slug] = {"slug": slug, "name": name, "order": next_order}
    return sorted(by_slug.values(), key=lambda c: (c["order"], c["slug"]))


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as exc:
        print(f"!! {path.name} 解析失败：{exc}", file=sys.stderr)
        return default


def normalize_domain(raw: str) -> str:
    """把用户填的各种写法清洗成纯域名。

    接受 https://repo.example.com/、repo.example.com、REPO.Example.com/zh 等，
    统一得到 repo.example.com；中文等国际化域名自动转成 Punycode（GitHub 只认这种）。
    非法或为空时返回空串。
    """
    text = str(raw or "").strip()
    if not text:
        return ""

    text = re.sub(r"^[a-z][a-z0-9+.\-]*://", "", text, flags=re.I)  # 去掉协议
    text = text.split("/", 1)[0]                                    # 去掉路径
    text = text.split("@")[-1]                                      # 去掉 userinfo
    text = text.split(":", 1)[0]                                    # 去掉端口
    text = text.strip(".")
    if not text:
        return ""

    if any(ord(ch) > 127 for ch in text):                           # IDN → Punycode
        try:
            text = text.encode("idna").decode("ascii")
        except (UnicodeError, UnicodeDecodeError):
            return ""

    text = text.lower()
    label = r"[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?"
    if not re.match(r"^%s(?:\.%s)+$" % (label, label), text):
        return ""
    return text



def guess_base_url(repo_cfg: dict) -> str:
    # 自定义域名优先级最高：填了就意味着对外地址换到这个域名
    domain = normalize_domain(repo_cfg.get("customDomain", ""))
    if domain:
        return f"https://{domain}"

    configured = (repo_cfg.get("baseUrl") or "").strip()
    if configured:
        return configured.rstrip("/")

    slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    owner, _, name = slug.partition("/")
    if owner and name:
        if name.lower() == f"{owner.lower()}.github.io":
            return f"https://{owner}.github.io"
        return f"https://{owner.lower()}.github.io/{name}"
    # 本地构建时的占位地址
    return "https://example.github.io/repo"



# --------------------------------------------------------------------------
# 构建流程
# --------------------------------------------------------------------------

def collect_packages(repo_cfg: dict, overrides: dict, base_url: str) -> tuple[list[dict], list[dict]]:
    """扫描 debs/（含子目录），返回 (条目列表, 分类列表)。

    子目录即分类：debs/tweaks/xxx.deb 归入 tweaks 分类，
    分类的显示名取自 repo.json 的 categories，缺省时用目录名。
    """
    debs_dir = ROOT / "debs"
    entries = []

    deb_files = sorted(p for p in debs_dir.rglob("*.deb") if p.is_file())

    # 先扫一遍目录，确定分类清单
    discovered: dict[str, str] = {}
    for deb_path in deb_files:
        slug, raw = dir_category(deb_path, debs_dir)
        if slug and slug not in discovered:
            discovered[slug] = raw
            if not raw.isascii():
                print(f"!! 分类目录 debs/{raw}/ 含非 ASCII 字符，建议改成英文小写（如 debs/misc/）",
                      file=sys.stderr)
    categories = merge_categories(load_categories(repo_cfg), discovered)
    cat_names = {c["slug"]: c["name"] for c in categories}

    # 直接放在 debs/ 根目录、没进任何分类文件夹的包，统一算「未分类」。
    # 不能用 deb 自带的 Section：那是打包作者写的（比如「杂七杂八」），
    # 会凭空多出一堆源里没有的分类，也没法在面板里管理。
    root_section = cat_names.get(UNCATEGORIZED_SLUG) or "未分类"

    for deb_path in deb_files:
        rel_path = deb_path.relative_to(ROOT).as_posix()
        cat_slug, _raw = dir_category(deb_path, debs_dir)
        try:
            control = parse_control(read_deb_control(deb_path))
        except Exception as exc:  # noqa: BLE001
            print(f"!! 跳过 {deb_path.name}：{exc}", file=sys.stderr)
            continue

        identifier = control.get("Package", "").strip()
        if not identifier:
            print(f"!! 跳过 {deb_path.name}：control 缺少 Package 字段", file=sys.stderr)
            continue

        # 支持按包标识符或文件名定向覆盖
        override = {}
        for key in (identifier, deb_path.name):
            if key in overrides:
                override = overrides[key]
                break

        if override.get("hidden"):
            continue

        # 越狱环境：手动指定优先，否则按 data.tar 布局 + 架构推断
        layout = scan_deb_layout(deb_path)
        detected = detect_environment(control, layout)
        forced = str(override.get("jailbreak") or "").strip().lower()
        if forced in JB_LABELS:
            jb_type, jb_by = forced, "override"
        else:
            jb_type, jb_by = detected["type"], detected["by"]
        if jb_type == "unknown" and layout.get("files"):
            print(f"!! {deb_path.name}: 判断不出越狱环境，可在面板里手动指定",
                  file=sys.stderr)

        # 32 / 64 位：看 data.tar 里真实 Mach-O 的 CPU 类型，
        # control 的 Architecture 只说明越狱环境，不能拿来判断位数。
        arch = arch_summary(layout.get("bin_files") or [],
                            control.get("Architecture", ""))
        forced_bits = str(override.get("bits") or "").strip().lower()
        if forced_bits in ("32", "64", "universal"):
            arch = {"bits": forced_bits, "archs": arch["archs"],
                    "archText": {"32": "32 位", "64": "64 位",
                                 "universal": "通用 32+64"}[forced_bits] + "（手动指定）"}
        if arch["bits"] == "unknown":
            print(f"!! {deb_path.name}: 认不出 32/64 位（包里没有可执行文件）",
                  file=sys.stderr)

        summary, body = split_description(control.get("Description", ""))
        summary = override.get("summary") or summary
        body = override.get("description") or body

        fields = dict(control)
        fields["Description"] = fold_description(summary, body)
        if override.get("name"):
            fields["Name"] = override["name"]
        elif not fields.get("Name"):
            fields["Name"] = pretty_name(identifier)
        if override.get("version"):
            fields["Version"] = override["version"]
        if override.get("author"):
            fields["Author"] = override["author"]
        if override.get("depends"):
            fields["Depends"] = override["depends"]
        if override.get("homepage"):
            fields["Homepage"] = override["homepage"]
        if not fields.get("Maintainer"):
            fields["Maintainer"] = repo_cfg.get("maintainer", "unknown <unknown@example.com>")

        # Section 只由「所在目录」决定：
        # 手动覆盖 > 手动指定分类 > 所在目录名 > 根目录（未分类）
        # 刻意不读 control 自带的 Section，避免原作者的分类污染源的目录结构
        if override.get("section"):
            fields["Section"] = override["section"]
        elif override.get("category") and slugify_category(override["category"]) in cat_names:
            fields["Section"] = cat_names[slugify_category(override["category"])]
        elif cat_slug:
            fields["Section"] = cat_names.get(cat_slug) or prettify_category(cat_slug)
        else:
            fields["Section"] = root_section

        # 文件信息
        blob = deb_path.read_bytes()
        fields["Filename"] = rel_path
        fields["Size"] = str(len(blob))
        fields["MD5sum"] = hashlib.md5(blob).hexdigest()
        fields["SHA1"] = hashlib.sha1(blob).hexdigest()
        fields["SHA256"] = hashlib.sha256(blob).hexdigest()

        icon = override.get("icon") or ""
        if icon:
            fields["Icon"] = url_join(base_url, icon)
        elif "Icon" in fields:
            fields["Icon"] = url_join(base_url, fields["Icon"])

        depiction = override.get("depiction") or f"depictions/{identifier}.html"
        fields["Depiction"] = url_join(base_url, depiction)

        if jb_type != "unknown":
            fields["Jailbreak"] = jb_type

        fw = parse_firmware_range(fields.get("Depends", ""))

        entries.append({
            "identifier": identifier,
            "fields": fields,
            "name": fields.get("Name", identifier),
            "version": fields.get("Version", "0.0"),
            "summary": summary,
            "body": body,
            "icon": icon or fields.get("Icon", ""),
            "banner": override.get("banner", ""),
            "screenshots": override.get("screenshots", []) or [],
            "changelog": override.get("changelog", ""),
            "section": fields.get("Section", "Tweaks"),
            "category": cat_slug,
            "categoryName": cat_names.get(cat_slug) or fields.get("Section", ""),
            "jailbreak": jb_type,
            "jailbreakBy": jb_by,
            "jailbreakLabel": JB_LABELS[jb_type],
            "author": fields.get("Author") or fields.get("Maintainer", ""),
            "architecture": fields.get("Architecture", "iphoneos-arm"),
            "bits": arch["bits"],
            "archText": arch["archText"],
            "archs": arch["archs"],
            "size": len(blob),
            "sizeText": human_size(len(blob)),
            "filename": rel_path,
            "downloadUrl": url_join(base_url, rel_path),
            "depictionUrl": fields["Depiction"],
            "depends": fields.get("Depends", ""),
            "iosMin": fw["min"],
            "iosMax": fw["max"],
            "iosMaxStrict": fw["max_strict"],
            "iosText": fw["text"],
            "depictionSource": depiction,
            "featured": bool(override.get("featured")),
            "hidden": False,
        })

    entries.sort(key=lambda item: (not item["featured"], item["name"].lower()))
    return entries, categories



BITS32_MODES = ("cap", "hide", "show")


def bits32_policy(repo_cfg: dict) -> tuple[str, str]:
    """32 位包的处理策略。

    cap  ─ 进索引，但补一条 firmware 上界：老设备照常装，iOS 11+ 的 arm64 设备判为不兼容
    hide ─ 完全不进索引（Sileo / Cydia 里看不到，只能从网页下 deb）
    show ─ 原样进索引，不加上界（新设备会看到而且能点安装，装上必闪退）

    兼容旧配置：没有 bits32 时读 hide32 布尔值。
    """
    raw = str(repo_cfg.get("bits32") or "").strip().lower()
    if raw not in BITS32_MODES:
        raw = "show" if repo_cfg.get("hide32") is False else "hide"
    cap_ver = str(repo_cfg.get("bits32Max") or "11.0").strip() or "11.0"
    return raw, cap_ver


def cap_bits32(entries: list[dict], max_ios: str) -> int:
    """给纯 32 位包补 firmware (<< max_ios)，返回改动的包数。

    这是 Chariz 那类大源的做法：不拆索引，让每个包自己声明系统上界，
    客户端按依赖判断兼容性。32 位设备的系统天花板是 iOS 10.3.3，
    所以 << 11.0 正好把它们全包住，同时把 11+ 的 arm64 设备挡在外面。
    """
    dep_line = f"firmware (<< {max_ios})"
    changed = 0
    for item in entries:
        if item.get("bits") != "32":
            continue
        fields = item["fields"]
        parts = [p.strip() for p in (fields.get("Depends") or "").split(",") if p.strip()]
        # 作者自己已经写了更严的上界（如 Classic YouTube 的 <= 7.0）就别重复加
        has_upper = any(
            p.lower().startswith("firmware") and ("<<" in p or "<" in p)
            for p in parts
        )
        if has_upper:
            continue
        parts.append(dep_line)
        fields["Depends"] = ", ".join(parts)
        item["depends"] = fields["Depends"]
        fw = parse_firmware_range(fields["Depends"])
        item["iosMin"], item["iosMax"] = fw["min"], fw["max"]
        item["iosMaxStrict"] = fw["max_strict"]
        item["iosText"] = fw["text"]
        changed += 1
    return changed


def build_packages_file(entries: list[dict]) -> str:
    blocks = [format_control(item["fields"]) for item in entries]
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def build_release(repo_cfg: dict, base_url: str, files: list[Path], public: Path) -> str:
    now = formatdate(usegmt=True)
    archs = repo_cfg.get("architectures") or ["iphoneos-arm"]
    lines = [
        f"Origin: {repo_cfg.get('name', 'Cydia Repo')}",
        f"Label: {repo_cfg.get('name', 'Cydia Repo')}",
        f"Suite: {repo_cfg.get('suite', 'stable')}",
        f"Version: {repo_cfg.get('version', '1.0')}",
        f"Codename: {repo_cfg.get('codename', 'ios')}",
        "Architectures: " + " ".join(archs),
        "Components: main",
        f"Description: {repo_cfg.get('description', '').replace(chr(10), ' ')}",
        f"Date: {now}",
    ]

    md5_lines, sha_lines = [], []
    for path in files:
        data = path.read_bytes()
        rel = path.relative_to(public).as_posix()
        md5_lines.append(f" {hashlib.md5(data).hexdigest()} {len(data):16d} {rel}")
        sha_lines.append(f" {hashlib.sha256(data).hexdigest()} {len(data):16d} {rel}")

    lines.append("MD5Sum:")
    lines.extend(md5_lines)
    lines.append("SHA256:")
    lines.extend(sha_lines)
    return "\n".join(lines) + "\n"


DEPICTION_COMPAT_JS = """<script>
/* 兼容性提示：拿 UA 里的 iOS 版本和本包 firmware 要求做实时比对。
   越狱类型浏览器读不到，所以让用户点一次（存在 localStorage，下次自动记住）。
   这段跑在 Sileo / Cydia 的描述页 WebView 里，纯前端，不联网。 */
(function () {
  var box = document.getElementById('compat');
  if (!box) return;

  var MIN = box.getAttribute('data-min') || '';
  var MAX = box.getAttribute('data-max') || '';
  var STRICT = box.getAttribute('data-maxstrict') === '1';
  var PKGJB = box.getAttribute('data-jb') || 'unknown';
  var JBN = { rootful: 'Rootful', rootless: 'Rootless', roothide: 'RootHide' };
  var KEY = 'gc.jbtype';

  function vt(s) {
    var a = String(s || '').split('.');
    return [parseInt(a[0], 10) || 0, parseInt(a[1], 10) || 0, parseInt(a[2], 10) || 0];
  }
  function cmp(a, b) {
    for (var i = 0; i < 3; i++) { if (a[i] !== b[i]) return a[i] < b[i] ? -1 : 1; }
    return 0;
  }
  function detectIos() {
    var ua = navigator.userAgent || '';
    var m = ua.match(/OS (\\d+)[._](\\d+)(?:[._](\\d+))? like Mac OS X/);
    if (!m) return null;
    return [parseInt(m[1], 10), parseInt(m[2], 10), parseInt(m[3] || '0', 10)];
  }
  function saved() {
    try { return localStorage.getItem(KEY) || ''; } catch (e) { return ''; }
  }

  /* 把 firmware 约束拼成一句人话，例如「iOS ≥ 15.0」「iOS 16.0 ~ < 18.0」 */
  var RANGE = MIN
    ? (MAX ? 'iOS ' + MIN + ' ~ ' + (STRICT ? '< ' : '≤ ') + MAX : 'iOS ≥ ' + MIN)
    : (MAX ? 'iOS ' + (STRICT ? '< ' : '≤ ') + MAX : '');

  var ios = detectIos();
  var osTxt = '';
  var cls = 'warn';

  if (!ios) {
    osTxt = '❓ 读不到你的系统版本' + (RANGE ? '（本包要求 ' + RANGE + '）' : '');
  } else {
    var cur = 'iOS ' + ios[0] + '.' + ios[1];
    if (MIN && cmp(ios, vt(MIN)) < 0) {
      cls = 'bad';
      osTxt = '⚠️ 系统版本：' + cur + ' · 需要 ' + RANGE + '，不兼容';
    } else if (MAX && (cmp(ios, vt(MAX)) > 0 || (STRICT && cmp(ios, vt(MAX)) === 0))) {
      cls = 'bad';
      osTxt = '⚠️ 系统版本：' + cur + ' · 仅支持 ' + RANGE + '，不兼容';
    } else if (!MIN && !MAX) {
      osTxt = '🤔 系统版本：' + cur + ' · 作者没声明支持的 iOS 版本';
    } else {
      cls = 'ok';
      osTxt = '😀 系统版本：' + cur + ' · 兼容该软件包';
    }
  }

  function render() {
    var mine = saved();
    var mismatch = PKGJB !== 'unknown' && !!mine && mine !== PKGJB;
    var html = '<span class="cl">' + osTxt + '</span>';

    if (PKGJB === 'unknown') {
      html += '<span class="cl">本包没有标注越狱类型</span>';
    } else if (!mine) {
      html += '<span class="cl">你的越狱类型还没选，选一次会记住</span>';
    } else if (!mismatch) {
      html += '<span class="cl">越狱类型：' + JBN[mine] + ' · 与本包一致</span>';
    } else {
      html += '<span class="cl">⚠️ 越狱类型：你是 ' + JBN[mine] + '，本包是 ' +
              JBN[PKGJB] + '，可能装不上或装了没效果</span>';
    }

    if (PKGJB !== 'unknown') {
      html += '<div class="pick"><span>我的越狱：</span>';
      var opts = ['rootless', 'rootful', 'roothide'];
      for (var i = 0; i < opts.length; i++) {
        html += '<button type="button" data-k="' + opts[i] + '" aria-pressed="' +
                (mine === opts[i]) + '">' + JBN[opts[i]] + '</button>';
      }
      html += '</div>';
    }

    box.className = 'compat ' + (cls === 'bad' ? 'bad' : (mismatch ? 'warn' : cls));
    box.innerHTML = html;

    var btns = box.querySelectorAll('.pick button');
    for (var j = 0; j < btns.length; j++) {
      btns[j].onclick = function () {
        try { localStorage.setItem(KEY, this.getAttribute('data-k')); } catch (e) {}
        render();
      };
    }
  }

  render();
})();
</script>
"""


def render_depiction(entry: dict, repo_cfg: dict, accent: str) -> str:
    esc = html.escape
    shots = "".join(
        f'<div class="shot"><img src="{esc(url_join(repo_cfg["baseUrl"], s))}" alt=""></div>'
        for s in entry["screenshots"]
    )
    body_html = esc(entry["body"]).replace("\n", "<br>")
    changelog_html = esc(entry["changelog"]).replace("\n", "<br>") if entry["changelog"] else ""
    icon = url_join(repo_cfg["baseUrl"], entry["icon"]) if entry["icon"] else ""

    jb_type = entry.get("jailbreak", "unknown")
    jb_row = ""
    if jb_type != "unknown":
        jb_row = (f'    <div class="gr"><span>环境</span><b>{esc(JB_LABELS[jb_type])}'
                  f' · {esc(JB_DESC[jb_type])}</b></div>\n')

    # 兼容性提示条：先把静态结论写进去（没有 JS 的老客户端也能看到要求），
    # 再由页内脚本用 UA 读出当前系统版本做实时比对。
    fallback = esc(entry.get("iosText") or "作者未声明支持的 iOS 版本")
    compat = (
        f'  <div class="compat" id="compat" data-min="{esc(entry.get("iosMin", ""))}"'
        f' data-max="{esc(entry.get("iosMax", ""))}"'
        f' data-maxstrict="{"1" if entry.get("iosMaxStrict") else "0"}"'
        f' data-jb="{esc(jb_type)}">\n'
        f'    <span class="cl">⏳ 正在检测你的系统版本…</span>\n'
        f'    <span class="cl">{fallback}</span>\n'
        f'  </div>\n'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{esc(entry['name'])}</title>
<style>
  * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
  body {{
    margin: 0; padding: 18px 16px 44px;
    background: #0d0d0f; color: #f5f5f7;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue",
                 "PingFang SC", Arial, sans-serif;
    font-size: 15px; line-height: 1.55;
    -webkit-font-smoothing: antialiased;
  }}
  .head {{ overflow: hidden; margin-bottom: 18px; }}
  .icon {{
    float: left; width: 62px; height: 62px; border-radius: 14px;
    background: #1c1c1e; margin-right: 13px; overflow: hidden;
  }}
  .icon img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  h1 {{ font-size: 20px; margin: 3px 0 3px; font-weight: 650; letter-spacing: -0.3px; }}
  .ver {{ color: #98989d; font-size: 12.5px; }}
  .grid {{ background: #1c1c1e; border-radius: 14px; overflow: hidden; margin-bottom: 12px; }}
  .grid .gr {{ padding: 11px 14px; border-bottom: 1px solid rgba(255,255,255,0.07); font-size: 13px; }}
  .grid .gr:last-child {{ border-bottom: none; }}
  .grid .gr span {{ color: #98989d; display: inline-block; width: 60px; }}
  .grid .gr b {{ font-weight: 500; }}
  .card {{ background: #1c1c1e; border-radius: 14px; padding: 14px 15px; margin-bottom: 12px; }}
  .card h2 {{ font-size: 11.5px; color: #6e6e73; font-weight: 600; margin: 0 0 8px; }}
  .body {{ font-size: 14px; color: #d1d1d6; }}
  .shot {{ margin-bottom: 10px; }}
  .shot img {{ width: 100%; border-radius: 10px; display: block; }}
  .btn {{
    display: block; text-align: center; padding: 13px; border-radius: 12px;
    margin-top: 14px; background: {accent}; color: #fff;
    font-weight: 600; text-decoration: none; font-size: 14.5px;
  }}
  .compat {{
    border-radius: 12px; padding: 11px 14px; margin-bottom: 12px;
    background: #1c1c1e; color: #98989d; font-size: 13px; line-height: 1.5;
  }}
  .compat .cl {{ display: block; }}
  .compat.ok {{ background: rgba(48,209,88,0.15); color: #30d158; }}
  .compat.bad {{ background: rgba(255,69,58,0.15); color: #ff453a; }}
  .compat.warn {{ background: rgba(255,159,10,0.15); color: #ff9f0a; }}
  .compat .pick {{
    margin-top: 7px; font-size: 11.5px; opacity: .9;
    display: -webkit-box; display: flex; -webkit-box-align: center; align-items: center;
    gap: 6px; -webkit-flex-wrap: wrap; flex-wrap: wrap;
  }}
  .compat .pick button {{
    font-family: inherit; font-size: 11.5px; padding: 3px 9px; border-radius: 8px;
    border: 1px solid currentColor; background: transparent; color: inherit;
  }}
  .compat .pick button[aria-pressed="true"] {{ background: rgba(255,255,255,0.22); font-weight: 600; }}
  .compat .pick button:active {{ opacity: .65; }}
  @media (prefers-color-scheme: light) {{
    body {{ background: #f5f5f7; color: #1d1d1f; }}
    .icon {{ background: #fff; }}
    .ver {{ color: #6e6e73; }}
    .grid, .card {{ background: #fff; }}
    .compat {{ background: #fff; }}
    .compat.ok {{ color: #1f8f3e; }}
    .compat.bad {{ color: #d70015; }}
    .compat.warn {{ color: #a85a00; }}
    .compat .pick button[aria-pressed="true"] {{ background: rgba(0,0,0,0.10); }}
    .grid .gr {{ border-bottom-color: rgba(0,0,0,0.06); }}
    .grid .gr span {{ color: #6e6e73; }}
    .card h2 {{ color: #86868b; }}
    .body {{ color: #3a3a3c; }}
  }}
</style>
</head>
<body>
  <div class="head">
    <div class="icon">{f'<img src="{esc(icon)}" alt="">' if icon else ''}</div>
    <h1>{esc(entry['name'])}</h1>
    <div class="ver">{esc(entry['identifier'])} · v{esc(entry['version'])}</div>
  </div>

{compat}
  <div class="grid">
    <div class="gr"><span>作者</span><b>{esc(entry['author'] or '未知')}</b></div>
    <div class="gr"><span>大小</span><b>{esc(entry['sizeText'])}</b></div>
    <div class="gr"><span>架构</span><b>{esc(entry['architecture'])} · {esc(entry.get('archText') or BITS_LABELS['unknown'])}</b></div>
{jb_row}    <div class="gr"><span>分类</span><b>{esc(entry['section'])}</b></div>
  </div>
  <div class="card"><h2>介绍</h2><div class="body">{body_html or esc(entry['summary'])}</div></div>
  {'<div class="card"><h2>截图</h2>' + shots + '</div>' if shots else ''}
  {'<div class="card"><h2>更新日志</h2><div class="body">' + changelog_html + '</div></div>' if changelog_html else ''}
  {'<div class="card"><h2>依赖</h2><div class="body">' + esc(entry['depends']) + '</div></div>' if entry['depends'] else ''}
  <a class="btn" href="{esc(entry['downloadUrl'])}">下载 .deb</a>
{DEPICTION_COMPAT_JS}</body>
</html>
"""


def render_index(template: str, repo_cfg: dict, entries: list[dict], base_url: str,
                 accent: str, categories: list[dict] | None = None) -> str:
    esc = html.escape
    repo_url = base_url.rstrip("/")
    encoded = repo_url.replace("://", "%3A%2F%2F").replace("/", "%2F")
    b32_mode, b32_max = bits32_policy(repo_cfg)

    cards = []
    for item in entries:
        icon_url = url_join(base_url, item["icon"]) if item["icon"] else ""
        letter = esc(item["name"][:1].upper())
        if icon_url:
            icon_html = (
                f'<img src="{esc(icon_url)}" alt="" '
                f'onerror="this.style.display=\'none\';this.parentNode.className+=\' noicon\';">'
                f'<span class="letter">{letter}</span>'
            )
        else:
            icon_html = f'<span class="letter">{letter}</span>'

        summary = esc(item["summary"] or "")
        search_blob = esc(" ".join([item["name"], item["identifier"], summary,
                                    item["section"], item["author"]]).lower())
        jb = item.get("jailbreak", "unknown")
        jb_badge = f'<span class="jb jb-{jb}">{esc(JB_LABELS[jb])}</span>'
        bits = item.get("bits", "unknown")
        bits_badge = f'<span class="bits bits-{bits}">{esc(BITS_LABELS.get(bits, bits))}</span>'
        # 纯 32 位包：cap 模式进索引但限系统版本；hide 模式完全不进索引
        if bits == "32" and b32_mode == "hide":
            off_note = '<span class="bits-off">· 不在源索引</span>'
        elif bits == "32" and b32_mode == "cap":
            # 用包自己的上界（作者可能写了比 11.0 更严的），别一律写 11.0
            cap_ver = item.get("iosMax") or b32_max
            cap_op = "&lt; " if item.get("iosMaxStrict", True) else "≤ "
            off_note = f'<span class="bits-off">· 仅 iOS {cap_op}{esc(cap_ver)} 可装</span>'
        else:
            off_note = ""
        ios_meta = (" · " + esc(item["iosText"])) if item.get("iosText") else ""
        cards.append(f"""
      <li class="pkg" data-s="{search_blob}" data-cat="{esc(item['section'])}" data-jb="{esc(jb)}" data-bits="{esc(bits)}">
        <div class="pkg-ico">{icon_html}</div>
        <div class="pkg-body">
          <div class="pkg-top">
            <span class="pkg-name">{esc(item['name'])}</span>
            <span class="pkg-ver">{esc(item['version'])}</span>{jb_badge}{bits_badge}
          </div>
          <div class="pkg-id">{esc(item['identifier'])}</div>
          <div class="pkg-desc">{summary}</div>
          <div class="pkg-meta">{esc(item['section'])} · {esc(item['archText'])} · {esc(item['sizeText'])}{ios_meta} {off_note}</div>
        </div>
        <a class="pkg-go" href="{esc(item['depictionUrl'])}" aria-label="查看详情">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 5l7 7-7 7"/></svg>
        </a>
      </li>""")

    # 分类筛选条：按配置顺序排，未配置的分类排在后面按名称排
    counts: dict[str, int] = {}
    for item in entries:
        counts[item["section"]] = counts.get(item["section"], 0) + 1
    order_hint: dict[str, int] = {}
    for idx, cat in enumerate(categories or []):
        order_hint.setdefault(cat["name"], idx)
    grouped = sorted(counts.items(), key=lambda kv: (order_hint.get(kv[0], 9999), kv[0].lower()))

    chips_html = ""
    if len(grouped) > 1:
        chips = [
            f'<button type="button" class="chip active" data-cat="" onclick="pickCat(this)">'
            f'全部<b>{len(entries)}</b></button>'
        ]
        for name, count in grouped:
            chips.append(
                f'<button type="button" class="chip" data-cat="{esc(name)}" onclick="pickCat(this)">'
                f'{esc(name)}<b>{count}</b></button>'
            )
        chips_html = '<div class="chips" id="chips">' + "".join(chips) + "</div>"

    # 环境筛选条：只有存在多种越狱环境时才渲染
    jb_counts: dict[str, int] = {}
    for item in entries:
        key = item.get("jailbreak", "unknown")
        jb_counts[key] = jb_counts.get(key, 0) + 1
    jb_chips_html = ""
    if len(jb_counts) > 1:
        jb_order = [k for k in ("rootful", "rootless", "roothide", "unknown") if k in jb_counts]
        jb_chips = [
            f'<button type="button" class="chip active" data-jb="" onclick="pickJb(this)">'
            f'全部环境<b>{len(entries)}</b></button>'
        ]
        for key in jb_order:
            jb_chips.append(
                f'<button type="button" class="chip" data-jb="{key}" onclick="pickJb(this)">'
                f'{esc(JB_LABELS[key])}<b>{jb_counts[key]}</b></button>'
            )
        jb_chips_html = '<div class="chips chips-env" id="envchips">' + "".join(jb_chips) + "</div>"

    # 架构筛选条：32 / 64 / 通用
    bits_counts: dict[str, int] = {}
    for item in entries:
        key = item.get("bits", "unknown")
        bits_counts[key] = bits_counts.get(key, 0) + 1
    bits_chips_html = ""
    if len(bits_counts) > 1:
        bits_order = [k for k in ("64", "universal", "32", "unknown") if k in bits_counts]
        bits_chips = [
            f'<button type="button" class="chip active" data-bits="" onclick="pickBits(this)">'
            f'全部位数<b>{len(entries)}</b></button>'
        ]
        for key in bits_order:
            bits_chips.append(
                f'<button type="button" class="chip" data-bits="{key}" onclick="pickBits(this)">'
                f'{esc(BITS_LABELS.get(key, key))}<b>{bits_counts[key]}</b></button>'
            )
        bits_chips_html = '<div class="chips chips-env" id="bitchips">' + "".join(bits_chips) + "</div>"

    update_time = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")

    links_html = "".join(
        f'<a href="{esc(l.get("url", "#"))}" target="_blank">{esc(l.get("title", "链接"))}</a>'
        for l in (repo_cfg.get("links") or []) if l.get("url")
    )

    replacements = {
        "{{REPO_NAME}}": esc(repo_cfg.get("name", "Cydia Repo")),
        "{{REPO_DESC}}": esc(repo_cfg.get("description", "")),
        "{{REPO_URL}}": esc(repo_url),
        "{{ACCENT}}": accent,
        "{{PACKAGE_COUNT}}": str(len(entries)),
        "{{CATEGORY_COUNT}}": str(len(grouped)),
        "{{CHIPS}}": chips_html,
        "{{ENV_CHIPS}}": jb_chips_html,
        "{{BITS_CHIPS}}": bits_chips_html,
        "{{UPDATED}}": update_time,
        "{{CARDS}}": "".join(cards) if cards else
                     '<div class="empty">这个源里还没有插件。<br>使用本地管理面板上传第一个 .deb 吧。</div>',
        "{{CYDIA_LINK}}": "cydia://url/https://cydia.saurik.com/api/share#?source=" + encoded,
        "{{SILEO_LINK}}": "sileo://source/" + repo_url,
        "{{ZEBRA_LINK}}": "zbra://sources/add/" + repo_url,
        "{{CERT_URL}}": esc(repo_cfg.get("certUrl") or DEFAULT_CERT_URL),
        "{{ICON_URL}}": esc(url_join(base_url, repo_cfg.get("icon", ""))),
        "{{MAINTAINER}}": esc(repo_cfg.get("author") or repo_cfg.get("maintainer", "")),
        "{{LINKS}}": links_html,
        "{{YEAR}}": str(datetime.now().year),
    }
    out = template
    for key, value in replacements.items():
        out = out.replace(key, value)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Cydia / Sileo APT 仓库")
    parser.add_argument("--base-url", default="", help="仓库对外访问地址，默认自动推断")
    parser.add_argument("--out", default="public", help="输出目录")
    args = parser.parse_args()

    repo_cfg = load_json(ROOT / "config" / "repo.json", {})
    overrides = load_json(ROOT / "config" / "packages.json", {})
    template_path = ROOT / "templates" / "index.html"
    if not template_path.exists():
        print(f"!! 缺少模板 {template_path}", file=sys.stderr)
        return 1
    template = template_path.read_text(encoding="utf-8")

    raw_domain = (repo_cfg.get("customDomain") or "").strip()
    domain = normalize_domain(raw_domain)
    if raw_domain and not domain:
        print(f"!! 自定义域名 {raw_domain!r} 不是合法域名，已忽略", file=sys.stderr)

    base_url = (args.base_url or guess_base_url(repo_cfg)).rstrip("/")
    repo_cfg["baseUrl"] = base_url

    public = ROOT / args.out
    if public.exists():
        shutil.rmtree(public)
    public.mkdir(parents=True)

    entries, categories = collect_packages(repo_cfg, overrides, base_url)
    print(f"== 发现 {len(entries)} 个插件包，{len(categories)} 个分类")
    for cat in categories:
        n = sum(1 for e in entries if e["category"] == cat["slug"])
        print(f"   · {cat['name']:<18} debs/{cat['slug']}/  {n} 个")
    loose = sum(1 for e in entries if not e["category"])
    if loose:
        print(f"   · （未分类）           debs/            {loose} 个")

    jb_stat: dict[str, int] = {}
    for item in entries:
        jb_stat[item["jailbreak"]] = jb_stat.get(item["jailbreak"], 0) + 1
    if jb_stat:
        parts = [f"{JB_LABELS[k]} {v}" for k, v in jb_stat.items() if k in JB_LABELS]
        print("== 越狱环境 " + " · ".join(parts))

    bits_stat: dict[str, int] = {}
    for item in entries:
        bits_stat[item["bits"]] = bits_stat.get(item["bits"], 0) + 1
    print("== 架构 " + " · ".join(f"{BITS_LABELS.get(k, k)} {v}" for k, v in bits_stat.items()))

    # 32 位老包的处理策略（config/repo.json 的 bits32）
    b32_mode, b32_max = bits32_policy(repo_cfg)
    # 旧版面板不认识 bits32，会把 hide32 布尔值写回来。两个字段并存说明有人还在用旧面板：
    # 构建一律以 bits32 为准（不会被旧面板静默改掉），这里提醒一句去更新面板。
    if "bits32" in repo_cfg and "hide32" in repo_cfg:
        print("!! config/repo.json 同时存在 bits32 和 hide32，以 bits32 为准。"
              "说明有人还在用旧版 manager.html，旧面板上的「隐藏 32 位」开关不会生效，"
              "让他 git pull 更新面板后重新保存一次设置即可清掉 hide32",
              file=sys.stderr)
    index_entries = entries
    if b32_mode == "cap":
        changed = cap_bits32(entries, b32_max)
        if changed:
            print(f"== 给 {changed} 个纯 32 位插件补 firmware (<< {b32_max})："
                  f"老设备可装，iOS {b32_max} 以上的设备判为不兼容")
    elif b32_mode == "hide":
        index_entries = [e for e in entries if e["bits"] != "32"]
        hidden = len(entries) - len(index_entries)
        if hidden:
            print(f"== 源索引隐藏 {hidden} 个纯 32 位插件（Sileo/Cydia 不再显示）")
    else:
        print("== 纯 32 位插件原样进索引（新设备会看到并可能误装）")

    # 复制 deb
    for item in entries:
        src = ROOT / item["filename"]
        dst = public / item["filename"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # 复制图标
    icons_src = ROOT / "icons"
    if icons_src.exists():
        shutil.copytree(icons_src, public / "icons", dirs_exist_ok=True)

    # 面板也发布一份：协作者可以直接下载最新版，面板的「自动更新」也从这个地址比对版本。
    # 用自定义域名访问同一个文件，比 raw.githubusercontent.com 在国内稳得多。
    manager_src = ROOT / "manager.html"
    if manager_src.is_file():
        shutil.copy2(manager_src, public / "manager.html")
        print(f"== 面板已发布 {human_size(manager_src.stat().st_size)} → {base_url}/manager.html")

    # 源图标：Sileo / Cydia 固定读取仓库根目录的 CydiaIcon.png（不在 icons/ 里）
    icon_rel = str(repo_cfg.get("icon") or "")
    if icon_rel and "://" not in icon_rel:
        icon_src_path = ROOT / icon_rel
        if not icon_src_path.is_file():
            icon_src_path = icons_src / "repo.png"
        if icon_src_path.is_file():
            shutil.copy2(icon_src_path, public / "CydiaIcon.png")

    # Sileo 源详情页顶部的横幅：根目录 sileo-featured.json
    # Sileo 的 CategoryViewController 会读这个文件，把 FeaturedBannersView
    # 渲染成分类列表上方的头图（itemSize 是 pt，按屏宽不缩放，所以用 343 宽）
    banner_rel = str(repo_cfg.get("banner") or "").strip()
    if banner_rel and "://" not in banner_rel:
        banner_src = ROOT / banner_rel
        if not banner_src.is_file():
            banner_src = icons_src / "banner.png"
        if banner_src.is_file():
            banner_name = "banner" + (banner_src.suffix.lower() or ".png")
            shutil.copy2(banner_src, public / banner_name)
            featured = {
                "class": "FeaturedBannersView",
                "itemSize": "{343, 216}",
                "itemCornerRadius": 14,
                "banners": [{
                    "url": url_join(base_url, banner_name),
                    "title": repo_cfg.get("name") or "Repo",
                    "displayText": False,   # 不盖标题文字，纯图
                    "hideShadow": True,
                }],
            }
            (public / "sileo-featured.json").write_text(
                json.dumps(featured, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"== 源横幅 {banner_rel} → sileo-featured.json")

    # depiction 页面：优先用自定义文件，否则生成默认页
    dep_dir = public / "depictions"
    dep_dir.mkdir(parents=True, exist_ok=True)
    custom_dep = ROOT / "depictions"
    for item in entries:
        target = dep_dir / f"{item['identifier']}.html"
        source = custom_dep / f"{item['identifier']}.html"
        if source.exists():
            shutil.copy2(source, target)
        else:
            target.write_text(render_depiction(item, repo_cfg, repo_cfg.get("accent", "#4dd0e1")),
                              encoding="utf-8")

    # Packages 系列（只放要进源索引的包：默认剔除纯 32 位）
    packages_text = build_packages_file(index_entries)
    packages_path = public / "Packages"
    packages_path.write_text(packages_text, encoding="utf-8")
    (public / "Packages.gz").write_bytes(gzip.compress(packages_text.encode("utf-8"), 9))
    (public / "Packages.bz2").write_bytes(bz2.compress(packages_text.encode("utf-8"), 9))

    # Release
    release = build_release(repo_cfg, base_url,
                            [public / "Packages", public / "Packages.gz", public / "Packages.bz2"],
                            public)
    (public / "Release").write_text(release, encoding="utf-8")

    # 主页
    (public / "index.html").write_text(
        render_index(template, repo_cfg, entries, base_url, repo_cfg.get("accent", "#4dd0e1"), categories),
        encoding="utf-8")

    # 给管理面板/外部工具用的数据快照
    (public / "repo-data.json").write_text(json.dumps({
        "repo": {k: v for k, v in repo_cfg.items() if k != "baseUrl"},
        "baseUrl": base_url,
        "bits32": b32_mode,
        "bits32Max": b32_max,
        "hide32": b32_mode == "hide",
        "updated": datetime.now(timezone.utc).isoformat(),
        "categories": [
            dict(c, count=sum(1 for e in entries if e["category"] == c["slug"]))
            for c in categories
        ],
        "packages": [
            {k: v for k, v in item.items() if k != "fields"} for item in entries
        ],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # 阻止 GitHub Pages 走 Jekyll
    (public / ".nojekyll").write_text("", encoding="utf-8")

    # 自定义域名：写一份 CNAME 备用（Actions 部署模式下 GitHub 会忽略它，
    # 真正的域名绑定必须在仓库 Settings → Pages 或通过 API 设置）
    if domain:
        (public / "CNAME").write_text(domain + "\n", encoding="utf-8")

    print(f"== 输出目录 {public}")
    print(f"== 源地址   {base_url}")
    if domain:
        print(f"== 自定义域名 {domain}")
        if base_url != f"https://{domain}":
            print(f"   !! 访问地址被 --base-url 覆盖为 {base_url}，与域名不一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
