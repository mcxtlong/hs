#!/usr/bin/env python3
import io
import json
import lzma
import os
import re
import struct
import sys
import tarfile
import time
import urllib.error
import urllib.request

import bnet

RIBBIT = "https://us.version.battle.net/v2/products/hsb/versions"
HOSTS = ["http://level3.blizzard.com/tpr/hs", "http://us.cdn.blizzard.com/tpr/hs"]
POLL_WINDOW = 1800
POLL_INTERVAL = 10
UNITY_RE = re.compile(rb"[0-9]{4}\.[0-9]+\.[0-9]+[a-z]\d+")
PACKAGE_NAME = "files.tar.xz"
VERSION_JSON_NAME = "version.json"


def fetch_current():
    raw = bnet.http_get(RIBBIT, timeout=30)
    txt = raw.decode("utf-8", "replace")
    for line in txt.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "!" in line:
            continue
        parts = line.split("|")
        if parts[0] != "us":
            continue
        return {
            "build_id": int(parts[4]),
            "version_name": parts[5],
            "build_config": parts[1],
            "cdn_config": parts[2],
        }
    raise RuntimeError("Ribbit 响应里没有 us 行")


def _gh_api(method, path, body=None, binary=None, content_type=None):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not repo:
        raise RuntimeError("缺少 GITHUB_REPOSITORY 环境变量")
    if method != "GET" and not token:
        raise RuntimeError("写操作缺少 GITHUB_TOKEN 环境变量")
    if path.startswith("http"):
        url = path
    else:
        url = "https://api.github.com/repos/%s/%s" % (repo, path.lstrip("/"))
    data = None
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "hsb-archiver"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if binary is not None:
        data = binary
        headers["Content-Type"] = content_type or "application/octet-stream"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            return resp.status, payload
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 404, b""
        raise RuntimeError("GitHub API %s %s -> %d %s" % (method, path, e.code, e.read()[:200].decode("utf-8", "replace")))


def bid_from_tag(tag):
    if not tag:
        return None
    p = tag.split(".")[-1]
    return int(p) if p.isdigit() else None


def latest_baseline_bid():
    try:
        status, payload = _gh_api("GET", "releases/latest")
    except Exception as e:
        print("  [基线] 读取 latest Release 失败，按无基线处理: %s" % e, flush=True)
        return None
    if status == 404 or not payload:
        return None
    try:
        tag = json.loads(payload).get("tag_name")
    except Exception:
        return None
    return bid_from_tag(tag)


def _cfg_url(host, h):
    return "%s/config/%s/%s/%s" % (host, h[:2], h[2:4], h)


def _dat_url(host, h, ext=""):
    return "%s/data/%s/%s/%s%s" % (host, h[:2], h[2:4], h, ext)


def fetch_kv(h):
    last = None
    for host in HOSTS:
        try:
            raw = bnet.http_get(_cfg_url(host, h), timeout=30)
            return bnet.parse_kv(raw.decode("utf-8", "replace"))
        except Exception as e:
            last = e
    print("  [kv] 配置 %s 双主机均失败: %s" % (h[:10], last), flush=True)
    return None


def fetch_manifest(ekey):
    last = None
    for host in HOSTS:
        try:
            raw = bnet.http_get(_dat_url(host, ekey), timeout=60)
            return bnet.blte_decode(raw)
        except Exception as e:
            last = e
    raise last


def parse_install(raw):
    nt = struct.unpack(">H", raw[4:6])[0]
    nent = struct.unpack(">I", raw[6:10])[0]
    mask = (nent + 7) // 8
    off = 10
    tags = []
    for _ in range(nt):
        e = raw.index(b"\0", off)
        name = raw[off:e].decode("latin-1")
        t = struct.unpack(">H", raw[e + 1:e + 3])[0]
        mb = raw[e + 3:e + 3 + mask]
        off = e + 3 + mask
        tags.append((name, t, mb))
    entries = []
    p = off
    while p < len(raw):
        e = raw.find(b"\0", p)
        if e < 0:
            break
        nm = raw[p:e].decode("latin-1")
        if not nm or any(ord(c) < 0x20 or ord(c) > 0x7e for c in nm):
            break
        entries.append((nm.replace("\\", "/"), raw[e + 1:e + 17].hex()))
        p = e + 1 + 16 + 4
    return tags, entries


def load_indexes(archives):
    indexes = {}
    for a in archives:
        raw, last = None, None
        for host in HOSTS:
            try:
                raw = bnet.http_get(_dat_url(host, a, ".index"), timeout=30)
                break
            except Exception as e:
                last = e
        if raw:
            indexes[a] = raw
        else:
            print("  [index_miss] %s  %s" % (a[:12], last), flush=True)
    return indexes


def locate(indexes, ekey):
    for a, data in indexes.items():
        if len(data) < 40:
            continue
        tail = data[-28:]
        keyb, _h, offb, szb = tail[14], tail[15], tail[12], tail[13]
        bsz = tail[11] << 10
        num = struct.unpack("<I", tail[16:20])[0]
        ent = keyb + offb + szb
        per = bsz // ent
        for blk in range((num + per - 1) // per):
            base = blk * bsz
            for i in range(per):
                o = base + i * ent
                kh = data[o:o + keyb].hex()
                if kh == "00" * keyb:
                    break
                if kh == ekey:
                    size = int.from_bytes(data[o + keyb:o + keyb + szb], "big")
                    ofs = int.from_bytes(data[o + keyb + szb:o + keyb + szb + offb], "big")
                    return a, ofs, size
    return None


def _fetch_blob(ekey, indexes):
    loc = locate(indexes, ekey)
    last = None
    for host in HOSTS:
        try:
            if loc:
                arch, ofs, size = loc
                return bnet.blte_decode(bnet.http_get(_dat_url(host, arch), rng=(ofs, ofs + size - 1), timeout=60))
            return bnet.blte_decode(bnet.http_get(_dat_url(host, ekey), timeout=60))
        except Exception as e:
            last = e
    raise last


VER_RE = re.compile(r"^[0-9.]+$")


def parse_version(version_name):
    if not version_name or not VER_RE.match(version_name):
        raise RuntimeError("版本号含非法字符: %r" % version_name)
    parts = version_name.split(".")
    if len(parts) < 3 or any(not p.isdigit() for p in parts[:3]):
        raise RuntimeError("版本号格式异常: %r" % version_name)
    return ".".join(parts[:3])


def collect_assets(current):
    bkv = fetch_kv(current["build_config"]) or {}
    ckv = fetch_kv(current["cdn_config"]) or {}

    install_ek = (bkv.get("install") or [None])[-1]
    encoding_ek = (bkv.get("encoding") or [None])[-1]
    archives = ckv.get("archives", [])
    if not install_ek or not encoding_ek:
        raise RuntimeError("BuildConfig 缺 install/encoding，无法列清单")

    install_raw = fetch_manifest(install_ek)
    enc_raw = fetch_manifest(encoding_ek)
    enc = bnet.Encoding(enc_raw)
    tags, entries = parse_install(install_raw)

    win_mb = next((mb for n, t, mb in tags if t == 1 and n == "Windows"), None)
    if win_mb is None:
        raise RuntimeError("清单里没有 Windows 标签位图")

    def is_win(i):
        return bool((win_mb[i >> 3] >> (7 - (i & 7))) & 1)

    managed = [(p, c) for i, (p, c) in enumerate(entries)
               if is_win(i) and p.lower().startswith("hearthstone_data/managed/")]
    gm = [(p, c) for i, (p, c) in enumerate(entries)
          if is_win(i) and p.lower() == "hearthstone_data/globalgamemanagers"]

    indexes = load_indexes(archives)

    files, stats = [], {"target": len(managed), "ok": 0, "fail": 0, "bytes": 0}

    def download(path, ckey):
        ekey = enc.ckey_to_ekey(ckey)
        if not ekey:
            stats["fail"] += 1
            print("  [conv_fail] %s" % path, flush=True)
            return None
        try:
            blob = _fetch_blob(ekey, indexes)
            stats["ok"] += 1
            stats["bytes"] += len(blob)
            print("  [ok] %s  %dB" % (os.path.basename(path), len(blob)), flush=True)
            return blob
        except Exception as e:
            stats["fail"] += 1
            print("  [fail] %s  %s: %s" % (path, type(e).__name__, str(e)[:80]), flush=True)
            return None

    for path, ckey in managed:
        blob = download(path, ckey)
        if blob is not None:
            files.append((path.rsplit("/", 1)[-1], blob))

    unity = ""
    if gm:
        _p, ck = gm[0]
        ekey = enc.ckey_to_ekey(ck)
        if ekey:
            try:
                gm_blob = _fetch_blob(ekey, indexes)
                m = UNITY_RE.findall(gm_blob[:160])
                unity = m[0].decode() if m else ""
            except Exception as e:
                print("  [gm_fail] %s: %s" % (type(e).__name__, str(e)[:80]), flush=True)
    else:
        print("  [gm] 清单无 Win gm 条目，Unity 版本留空", flush=True)

    return files, unity, stats


def build_tar_xz(files):
    buf = io.BytesIO()
    with lzma.open(buf, "wb", preset=6, format=lzma.FORMAT_XZ) as comp:
        with tarfile.open(fileobj=comp, mode="w") as tf:
            for name, blob in files:
                ti = tarfile.TarInfo(name)
                ti.size = len(blob)
                tf.addfile(ti, io.BytesIO(blob))
    return buf.getvalue()


def build_version_json(meta):
    return json.dumps(meta, ensure_ascii=False, indent=1).encode("utf-8")


def publish_release(meta, xz_bytes, vjson_bytes):
    tag = "%s.%d" % (meta["version"], meta["build_id"])
    status, payload = _gh_api("POST", "releases", body={
        "tag_name": tag, "name": tag, "make_latest": "true",
    })
    if status not in (200, 201):
        raise RuntimeError("创建 Release 失败: %d %s" % (status, payload[:200]))
    rel = json.loads(payload)
    base = rel["upload_url"].split("{?")[0]

    def upload(fname, blob, ctype):
        url = base + "?name=" + fname
        st, up = _gh_api("POST", url, binary=blob, content_type=ctype)
        if st not in (200, 201):
            raise RuntimeError("上传附件 %s 失败: %d %s" % (fname, st, up[:200]))

    upload(PACKAGE_NAME, xz_bytes, "application/x-xz")
    upload(VERSION_JSON_NAME, vjson_bytes, "application/json")
    print("  -> Release 已发布: %s  %s %.2f MB + %s" %
          (tag, PACKAGE_NAME, len(xz_bytes) / 1024 / 1024, VERSION_JSON_NAME), flush=True)
    return tag


def main():
    print("repo=%s token_present=%s" % (os.environ.get("GITHUB_REPOSITORY", ""),
                                       bool(os.environ.get("GITHUB_TOKEN"))), flush=True)
    baseline = latest_baseline_bid()
    print("基线 build_id: %s" % (baseline if baseline is not None else "无（首次运行）"), flush=True)

    current = fetch_current()
    print("当前: build_id=%s version=%s" % (current["build_id"], current["version_name"]), flush=True)

    if baseline is not None and current["build_id"] == baseline:
        print("窗口 %d 秒内每 %d 秒复查一次…" % (POLL_WINDOW, POLL_INTERVAL), flush=True)
        deadline = time.time() + POLL_WINDOW
        changed = False
        while time.time() < deadline:
            time.sleep(POLL_INTERVAL)
            current = fetch_current()
            print("  复查: build_id=%s" % current["build_id"], flush=True)
            if current["build_id"] != baseline:
                changed = True
                break
        if not changed:
            print("窗口内无更新，退出。", flush=True)
            return

    version3 = parse_version(current["version_name"])

    files, unity, stats = collect_assets(current)
    print("  -> managed 目标 %d，成功 %d，失败 %d，合计 %.2f MB；Unity=%s" %
          (stats["target"], stats["ok"], stats["fail"], stats["bytes"] / 1024 / 1024, unity or "?"), flush=True)
    if not files:
        print("  没有可打包的 dll，放弃发包。", flush=True)
        sys.exit(1)

    meta = {
        "version": version3,
        "build_id": current["build_id"],
        "unity": unity or None,
    }
    tag = "%s.%d" % (meta["version"], meta["build_id"])
    print("需要归档: tag=%s  包名固定 %s + %s" % (tag, PACKAGE_NAME, VERSION_JSON_NAME), flush=True)

    xz_bytes = build_tar_xz(files)
    vjson_bytes = build_version_json(meta)
    publish_release(meta, xz_bytes, vjson_bytes)


if __name__ == "__main__":
    main()
