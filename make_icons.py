"""Writes simple red 'ticket' PNG icons (stdlib only). Usage: python make_icons.py OUTDIR"""
import struct, sys, zlib
from pathlib import Path

def png(n):
    rows = []
    for y in range(n):
        row = bytearray([0])
        for x in range(n):
            u, v = x / n, y / n
            c = (200, 16, 46)
            if .2 <= u <= .8 and .32 <= v <= .68:
                c = (255, 255, 255)
                if (u - .2) ** 2 + (v - .5) ** 2 < .07 ** 2 or (u - .8) ** 2 + (v - .5) ** 2 < .07 ** 2:
                    c = (200, 16, 46)
                if abs(u - .62) < .006 and int(v * 40) % 2 == 0:
                    c = (200, 16, 46)
            row += bytes(c)
        rows.append(bytes(row))
    def ch(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(b"".join(rows))) + ch(b"IEND", b"")

out = Path(sys.argv[1] if len(sys.argv) > 1 else "."); out.mkdir(exist_ok=True)
for n in (180, 192, 512):
    (out / f"icon-{n}.png").write_bytes(png(n))
