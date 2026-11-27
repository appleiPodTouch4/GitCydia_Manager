#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成一个默认的源图标（PNG），可选工具。

用法：python3 scripts/make_icon.py [输出路径] [主色] [副色]
"""

import math
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def in_round_rect(x: float, y: float, w: int, h: int, r: float) -> bool:
    if x < 0 or y < 0 or x > w or y > h:
        return False
    cx = min(max(x, r), w - r)
    cy = min(max(y, r), h - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def make_icon(path: Path, c1: tuple, c2: tuple, size: int = 512) -> None:
    bg = (0x0e, 0x14, 0x1b)
    cx = cy = size / 2.0
    outer = size * 0.31
    inner = size * 0.19
    corner = size * 0.225
    ss = 2  # 每轴采样数

    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            r = g = b = a = 0
            covered = 0
            for sy in range(ss):
                for sx in range(ss):
                    px = x + (sx + 0.5) / ss
                    py = y + (sy + 0.5) / ss
                    if not in_round_rect(px, py, size, size, corner):
                        continue
                    covered += 1
                    d = math.hypot(px - cx, py - cy)
                    if inner <= d <= outer:
                        t = ((px - cx) + (py - cy)) / (2 * outer) * 0.5 + 0.5
                        t = min(1.0, max(0.0, t))
                        col = tuple(c1[i] + (c2[i] - c1[i]) * t for i in range(3))
                    else:
                        col = bg
                    r += col[0]
                    g += col[1]
                    b += col[2]
            total = ss * ss
            alpha = int(255 * covered / total)
            if covered:
                row += bytes((int(r / covered), int(g / covered), int(b / covered), alpha))
            else:
                row += b"\x00\x00\x00\x00"
        rows.append(bytes(row))

    raw = b"".join(b"\x00" + row for row in rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    print(f"已生成 {path} ({len(png)} 字节)")


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "icons" / "repo.png"
    primary = hex_rgb(sys.argv[2]) if len(sys.argv) > 2 else (0x4D, 0xD0, 0xE1)
    secondary = hex_rgb(sys.argv[3]) if len(sys.argv) > 3 else (0x7C, 0x5C, 0xFF)
    make_icon(out, primary, secondary)
