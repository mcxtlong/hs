#!/usr/bin/env python3
"""战网 TACT/CASC CDN 直连底层库：HTTP、BLTE 解码、Encoding 索引、KV/表解析。

仅保留 scout.py 需要的无状态工具；不含任何仓库/仓库清单依赖。
"""
import os
import re
import struct
import subprocess
import zlib

UA = "Blizzard Game Agent/1.0 (tact-analysis)"
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")


def http_get(url, rng=None, retries=3, timeout=60):
    last = None
    for _ in range(retries):
        try:
            cmd = ["curl", "-sS", "-f", "--connect-timeout", "10",
                   "--max-time", str(timeout), "-A", UA]
            if rng:
                cmd += ["-H", "Range: bytes=%d-%d" % rng]
            cmd.append(url)
            out = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
            data = out.stdout
            if out.returncode != 0 or not data:
                raise RuntimeError("curl rc=%d %s" % (out.returncode, out.stderr[:120].decode("utf-8", "replace")))
            if data.lstrip().startswith(b"<?xml"):
                raise RuntimeError("403/404 %s" % url)
            return data
        except Exception as e:
            last = e
            # 403/404 是确定性回收，重试无意义，直接抛出
            if "403" in str(e) or "404" in str(e):
                break
    raise last


def cached(path, fetch):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return open(path, "rb").read()
    data = fetch()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path + ".part", "wb").write(data)
    os.replace(path + ".part", path)
    return data


def blte_decode(data):
    if data[:4] != b"BLTE":
        return data
    if struct.unpack(">I", data[4:8])[0] == 0:
        body = data[8:]
        csize = struct.unpack(">I", body[0:4])[0]
        return _dechunk(body[4:5], body[5:4 + csize])
    frames = int.from_bytes(data[9:12], "big")
    off, table = 12, []
    for _ in range(frames):
        csize, _dsize = struct.unpack(">II", data[off:off + 8])
        table.append(csize)
        off += 24
    out = bytearray()
    for csize in table:
        out += _dechunk(data[off:off + 1], data[off + 1:off + csize])
        off += csize
    return bytes(out)


def _dechunk(mode, payload):
    if mode == b"N":
        return payload
    if mode == b"Z":
        return zlib.decompress(payload)
    if mode == b"F":
        return blte_decode(payload)
    if mode == b"E":
        raise RuntimeError("BLTE 加密帧：需要 TACT key（Salsa20）")
    raise RuntimeError("未知 BLTE 帧 %r" % mode)


class Encoding:
    def __init__(self, raw):
        b = memoryview(raw)
        self.buf = b
        self.ckey_size, self.ekey_size = b[3], b[4]
        self.ckey_page_size = struct.unpack(">H", b[5:7])[0] << 10
        self.ekey_page_size = struct.unpack(">H", b[7:9])[0] << 10
        self.ckey_page_count = struct.unpack(">I", b[9:13])[0]
        self.ekey_page_count = struct.unpack(">I", b[13:17])[0]
        self.espec_block_size = struct.unpack(">I", b[18:22])[0]
        p = 0x16
        self.espec = p
        p += self.espec_block_size
        self.ckey_idx = p
        self.ckey_idx_entry = self.ckey_size + 16
        p += self.ckey_page_count * self.ckey_idx_entry
        self.ckey_pages = p
        p += self.ckey_page_count * self.ckey_page_size
        self.ekey_idx = p
        self.ekey_idx_entry = self.ekey_size + 16
        p += self.ekey_page_count * self.ekey_idx_entry
        self.ekey_pages = p

    def ckey_to_ekey(self, ckey_hex):
        ckey = bytes.fromhex(ckey_hex)
        lo, hi = 0, self.ckey_page_count - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            o = self.ckey_idx + mid * self.ckey_idx_entry
            if bytes(self.buf[o:o + self.ckey_size]) <= ckey:
                lo = mid
            else:
                hi = mid - 1
        pos = self.ckey_pages + lo * self.ckey_page_size
        end = pos + self.ckey_page_size
        while pos + 6 + self.ckey_size <= end:
            cnt = self.buf[pos]
            if cnt == 0:
                break
            c = bytes(self.buf[pos + 6:pos + 6 + self.ckey_size])
            eoff = pos + 6 + self.ckey_size
            if c == ckey:
                return bytes(self.buf[eoff:eoff + self.ekey_size]).hex()
            pos = eoff + cnt * self.ekey_size
        return None

    def ekey_to_espec(self, ekey_hex):
        ekey = bytes.fromhex(ekey_hex)
        lo, hi = 0, self.ekey_page_count - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            o = self.ekey_idx + mid * self.ekey_idx_entry
            if bytes(self.buf[o:o + self.ekey_size]) <= ekey:
                lo = mid
            else:
                hi = mid - 1
        base = self.ekey_pages + lo * self.ekey_page_size
        rec = self.ekey_size + 9
        for i in range(self.ekey_page_size // rec):
            o = base + i * rec
            if bytes(self.buf[o:o + self.ekey_size]) == ekey:
                idx = struct.unpack(">I", self.buf[o + self.ekey_size:o + self.ekey_size + 4])[0]
                block = bytes(self.buf[self.espec:self.espec + self.espec_block_size])
                parts = block.split(b"\0")
                return parts[idx].decode(errors="replace") if idx < len(parts) else None
        return None


def parse_table(txt):
    rows = [l for l in txt.splitlines() if l.strip() and not l.startswith("#")]
    keys = [h.split("!")[0] for h in rows[0].split("|")]
    return {l.split("|")[0]: dict(zip(keys, l.split("|"))) for l in rows[1:]}


def parse_kv(txt):
    d = {}
    for line in txt.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or " = " not in line:
            continue
        k, v = line.split(" = ", 1)
        d[k.strip()] = v.strip().split()
    return d
