#!/usr/bin/env python3
"""炉石旧版客户端归档 —— 侦察对比 + 下载打包 + GitHub Release 发包。

口径（与定稿一致）：
- 侦察源只用官方 Ribbit v2 版本接口，不接第三方镜像。
- 基线读本仓库自己的 latest Release，从 tag 反解析 build_id；build_id 变了才发包。
- 轮询窗口 120 秒、间隔 10 秒；窗口内一直无变化则退出不发包。
- 二进制不进 git；归档走 GitHub Release。zip 根层平铺 Win managed dll。
- gm（globalgamemanagers）只下载解析头部 Unity 版本号写进文件名，不进压缩包。
- 不维护 files.json 台账，不做跨版本复用校验，不记 present。
- 全程串行排队，不开并发。

用法：
  python3 scout.py                  # 正常侦察 + 对比 + 发包
  python3 scout.py --dry-run        # 只侦察对比，打印计划，不下载/打包/上传
  python3 scout.py --once           # 只查一次，不进入轮询等待
  python3 scout.py --baseline-bid 256589   # 手动指定基线 build_id（测试对比用）
"""
import argparse
import io
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import bnet

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(BASE, "cache")

# 官方版本接口（Ribbit v2）
RIBBIT = "https://us.version.battle.net/v2/products/hsb/versions"
# CDN 双主机容错
HOSTS = ["http://level3.blizzard.com/tpr/hs", "http://us.cdn.blizzard.com/tpr/hs"]

# 轮询：窗口 120 秒，间隔 10 秒
POLL_WINDOW = 120
POLL_INTERVAL = 10

UNITY_RE = re.compile(rb"[0-9]{4}\.[0-9]+\.[0-9]+[a-z]\d+")
# 文件名非法字符（Windows / URL 安全）
ILLEGAL_RE = re.compile(r'[\\/:*?"<>|]+')


# ---------------- 官方版本接口侦察 ----------------

def fetch_current():
    """拉 Ribbit v2，取 us 行。返回 build_id/version_name/build_config/cdn_config。"""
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


# ---------------- GitHub Release 基线 ----------------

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
    """tag v37.0.2-256589 -> 256589；取最后一段数字。"""
    if not tag:
        return None
    for p in reversed(tag.lstrip("v").split("-")):
        if p.isdigit():
            return int(p)
    return None


def latest_baseline_bid():
    """读 latest Release 反解析基线 build_id；无 Release / 404 / 无 token 时返回 None。"""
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


# ---------------- CDN 清单 / 编码 / 索引 ----------------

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


def fetch_manifest(bid, ekey, kind):
    cdir = os.path.join(CACHE, "hsb-%d" % bid)
    os.makedirs(cdir, exist_ok=True)
    cp = os.path.join(cdir, "%s-%s.bin" % (kind, ekey[:10]))
    if os.path.exists(cp) and os.path.getsize(cp) > 0:
        raw = open(cp, "rb").read()
    else:
        raw, last = None, None
        for host in HOSTS:
            try:
                raw = bnet.http_get(_dat_url(host, ekey), timeout=60)
                break
            except Exception as e:
                last = e
        if raw is None:
            raise last
        open(cp + ".part", "wb").write(raw)
        os.replace(cp + ".part", cp)
    return bnet.blte_decode(raw)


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
        entries.append((nm.lower().replace("\\", "/"), raw[e + 1:e + 17].hex()))
        p = e + 1 + 16 + 4
    return tags, entries


def load_indexes(archives, idx_dir):
    os.makedirs(idx_dir, exist_ok=True)
    indexes, missing = {}, []
    for a in archives:
        p = os.path.join(idx_dir, a + ".index")
        if os.path.exists(p) and os.path.getsize(p) > 0:
            indexes[a] = open(p, "rb").read()
            continue
        raw, last = None, None
        for host in HOSTS:
            try:
                raw = bnet.http_get(_dat_url(host, a, ".index"), timeout=30)
                break
            except Exception as e:
                last = e
        if raw:
            open(p + ".part", "wb").write(raw)
            os.replace(p + ".part", p)
            indexes[a] = raw
        else:
            missing.append(a)
            print("  [index_miss] %s  %s" % (a[:12], last), flush=True)
    return indexes, missing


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


# ---------------- 打包命名 ----------------

def ver3_of(version_name):
    parts = version_name.split(".")
    return ILLEGAL_RE.sub("-", ".".join(parts[:3]))


def safe_name(s):
    return ILLEGAL_RE.sub("-", s)


def archive_name(version_name, bid, unity):
    segs = [ver3_of(version_name), str(bid)]
    if unity:
        segs.append(safe_name(unity))
    return "-".join(segs) + ".zip"


def release_tag(version_name, bid):
    return "%s-%d" % (ver3_of(version_name), bid)


# ---------------- 下载 + 打包 ----------------

def collect_assets(current):
    """下载 Win managed dll 与 gm。返回 (files[(basename, blob)], unity, stats)。"""
    bid = current["build_id"]
    bkv = fetch_kv(current["build_config"]) or {}
    ckv = fetch_kv(current["cdn_config"]) or {}

    install_ek = (bkv.get("install") or [None])[-1]
    encoding_ek = (bkv.get("encoding") or [None])[-1]
    archives = ckv.get("archives", [])
    if not install_ek or not encoding_ek:
        raise RuntimeError("BuildConfig 缺 install/encoding，无法列清单")

    install_raw = fetch_manifest(bid, install_ek, "install")
    enc_raw = fetch_manifest(bid, encoding_ek, "encoding")
    enc = bnet.Encoding(enc_raw)
    tags, entries = parse_install(install_raw)

    win_mb = next((mb for n, t, mb in tags if t == 1 and n == "Windows"), None)
    if win_mb is None:
        raise RuntimeError("清单里没有 Windows 标签位图")

    def is_win(i):
        return bool((win_mb[i >> 3] >> (7 - (i & 7))) & 1)

    managed = [(p, c) for i, (p, c) in enumerate(entries)
               if is_win(i) and p.startswith("hearthstone_data/managed/")]
    gm = [(p, c) for i, (p, c) in enumerate(entries)
          if is_win(i) and p == "hearthstone_data/globalgamemanagers"]

    idx_dir = os.path.join(CACHE, "hsb-%d" % bid, "idx")
    indexes, _missing = load_indexes(archives, idx_dir)

    files, stats = [], {"managed_target": len(managed), "gm_target": len(gm),
                        "managed_ok": 0, "managed_fail": 0,
                        "gm_ok": 0, "gm_fail": 0, "bytes": 0}

    def download(path, ckey, kind):
        ekey = enc.ckey_to_ekey(ckey)
        if not ekey:
            stats[kind + "_fail"] += 1
            print("  [conv_fail] %s" % path, flush=True)
            return None
        try:
            blob = _fetch_blob(ekey, indexes)
            stats[kind + "_ok"] += 1
            stats["bytes"] += len(blob)
            print("  [ok] %s  %dB" % (os.path.basename(path), len(blob)), flush=True)
            return blob
        except Exception as e:
            stats[kind + "_fail"] += 1
            print("  [fail] %s  %s: %s" % (path, type(e).__name__, str(e)[:80]), flush=True)
            return None

    # 串行：managed 逐个
    for path, ckey in managed:
        blob = download(path, ckey, "managed")
        if blob is not None:
            files.append((path.rsplit("/", 1)[-1], blob))

    # gm 仅解析 Unity 版本，不进包
    unity = ""
    if gm:
        _p, ck = gm[0]
        gm_blob = download(_p, ck, "gm")
        if gm_blob is not None:
            m = UNITY_RE.findall(gm_blob[:160])
            unity = m[0].decode() if m else ""
    else:
        print("  [gm] 清单无 Win gm 条目，Unity 版本留空", flush=True)

    return files, unity, stats


def build_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, blob in files:
            z.writestr(name, blob)
    return buf.getvalue()


# ---------------- 发 Release ----------------

def publish_release(current, zip_bytes, unity):
    tag = release_tag(current["version_name"], current["build_id"])
    fname = archive_name(current["version_name"], current["build_id"], unity)
    status, payload = _gh_api("POST", "releases", body={
        "tag_name": tag, "name": tag, "make_latest": "true",
    })
    if status not in (200, 201):
        raise RuntimeError("创建 Release 失败: %d %s" % (status, payload[:200]))
    rel = json.loads(payload)
    rel_id = rel["id"]
    base = rel["upload_url"].split("{?")[0]
    asset_url = base + "?name=" + urllib.parse.quote(fname)
    status, up = _gh_api(
        "POST", asset_url,
        binary=zip_bytes, content_type="application/zip")
    if status not in (200, 201):
        raise RuntimeError("上传附件失败: %d %s" % (status, up[:200]))
    print("  -> Release 已发布: %s  附件 %s  %.2f MB" %
          (tag, fname, len(zip_bytes) / 1024 / 1024), flush=True)
    return tag, fname


# ---------------- 保活（API 重新启用 workflow，不产生 commit / tag） ----------------

def keepalive_api():
    """调 enable workflow API 刷新 60 天活动计时；不推提交、不留 tag。无 token 则跳过。"""
    if not os.environ.get("GITHUB_TOKEN"):
        print("  [保活] 无 GITHUB_TOKEN，跳过", flush=True)
        return
    try:
        status, _ = _gh_api("PUT", "actions/workflows/scout.yml/enable")
        if status in (200, 204):
            print("  [保活] 已重新启用 workflow 刷新活动计时", flush=True)
        else:
            print("  [保活] enable 返回 %d（不影响主流程）" % status, flush=True)
    except Exception as e:
        print("  [保活] 失败（不影响主流程）: %s" % e, flush=True)


# ---------------- 主流程 ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只侦察对比，不下载/打包/上传")
    ap.add_argument("--once", action="store_true", help="只查一次，不轮询等待")
    ap.add_argument("--baseline-bid", type=int, default=0, help="手动指定基线 build_id")
    args = ap.parse_args()

    print("repo=%s token_present=%s" % (os.environ.get("GITHUB_REPOSITORY", ""),
                                       bool(os.environ.get("GITHUB_TOKEN"))), flush=True)
    baseline = args.baseline_bid or latest_baseline_bid()
    print("基线 build_id: %s" % (baseline if baseline is not None else "无（首次运行）"), flush=True)

    current = fetch_current()
    print("当前: build_id=%s version=%s" % (current["build_id"], current["version_name"]), flush=True)

    if baseline is not None and current["build_id"] == baseline:
        if args.once or args.dry_run:
            if not args.dry_run:
                keepalive_api()
            print("无更新，退出。", flush=True)
            return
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
            keepalive_api()
            print("窗口内无更新，退出。", flush=True)
            return

    # 变更（或首次运行）
    tag = release_tag(current["version_name"], current["build_id"])
    planned = archive_name(current["version_name"], current["build_id"], "")
    print("需要归档: tag=%s  计划包名=%s（Unity 段以实际解析为准）" % (tag, planned), flush=True)

    if args.dry_run:
        print("[dry-run] 不下载、不打包、不上传。", flush=True)
        return

    files, unity, stats = collect_assets(current)
    print("  -> managed 目标 %d，成功 %d，失败 %d，合计 %.2f MB；Unity=%s" %
          (stats["managed_target"], stats["managed_ok"], stats["managed_fail"],
           stats["bytes"] / 1024 / 1024, unity or "?"), flush=True)
    if not files:
        print("  没有可打包的 dll，放弃发包。", flush=True)
        sys.exit(1)

    zip_bytes = build_zip(files)
    publish_release(current, zip_bytes, unity)
    keepalive_api()


if __name__ == "__main__":
    main()
