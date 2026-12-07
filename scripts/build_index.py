#!/usr/bin/env python3
"""
扫描 GitHub Release，自动生成过滤器索引 index.json。

设计目标：**你只需上传 Release 资产，索引全自动**。

用法：
    GITHUB_TOKEN=xxx python scripts/build_index.py <owner> <repo>
    # 本地预览（不带 token，走匿名 API，有速率限制）
    python scripts/build_index.py ksirc poe-filter --dry-run

索引结构（schema 2，Release 模式）：
    {
      "schema": 2,
      "releases": [
        { "tag": "s31", "packages": [ {...作者A...}, {...作者B...} ] }
      ]
    }

自动推断规则（重要）：
· Release tag → 赛季（s31 → S31）
· 资产文件名 → id / 作者 / 版本
  例：wenzi-s31-3.30.4.zip  →  id=wenzi  season=S31  version=3.30.4
      yile-s31-1.2.0.zip    →  id=yile   season=S31  version=1.2.0
· 作者中文名、说明、许可 → 从 assets/*.meta.json 覆盖（可选，见下）

为什么需要 meta 覆盖：
文件名只能给出拼音 id，无法给出「文子」这样的中文名和版权声明。
因此支持在仓库 assets/ 目录放同名 meta.json 补充人工信息；
没有 meta 时用文件名推断的 id 作为显示名，功能仍可用。
"""

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
import zipfile
import io
from datetime import datetime, timezone

MAX_TOTAL_BYTES = 300 * 1024 * 1024
MAX_ENTRIES = 5000
AUDIO_EXT = (".mp3", ".ogg", ".wav")

# 资产名解析：<id>-<season>-<version>.zip 或 <id>-<version>.zip
# id: 字母数字连字符；season 可选（s31 / S31）；version 数字开头
ASSET_RE = re.compile(
    r"^(?P<id>[A-Za-z0-9][A-Za-z0-9_\-.]*?)-"
    r"(?:(?P<season>[sS]\d{1,3})-)?"
    r"(?P<ver>\d[0-9A-Za-z.\-]*)\.zip$",
    re.IGNORECASE,
)

SEASON_RE = re.compile(r"^(?:s|season)?(\d{1,3})$", re.IGNORECASE)


def log(msg):
    print(msg, flush=True)


def warn(list_, msg):
    list_.append(msg)


def api_get(url, token=None):
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "PoEB-index-builder")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_get_bytes(url, token=None, retries=3):
    """
    下载资产，带重试。

    实测大资产（30MB+）偶发 `Remote end closed connection without response`。
    单次失败若直接放弃，整份索引都不生成，代价太大，因此重试并逐次延长等待。
    """
    last = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url)
            req.add_header("User-Agent", "PoEB-index-builder")
            req.add_header("Accept", "application/octet-stream")
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = resp.read()
            if not data:
                raise IOError("收到空响应")
            return data
        except Exception as e:
            last = e
            if attempt < retries:
                wait = attempt * 3
                log(f"    第 {attempt} 次失败（{e}），{wait}s 后重试…")
                time.sleep(wait)
    raise last


def parse_version(v):
    parts = re.split(r"[.\-+]", v)
    out = []
    for p in parts:
        m = re.match(r"^(\d+)", p)
        out.append(int(m.group(1)) if m else 0)
    return tuple(out)


def season_from_tag(tag):
    """s31 → S31；v3.30.4 之类返回空。"""
    t = tag.strip()
    m = re.match(r"^[sS](\d{1,3})$", t)
    if m:
        return "S" + m.group(1)
    return ""


def inspect_zip_bytes(data):
    """校验并分析 zip，返回 (fileCount, hasSound, soundDirs)。"""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ValueError(f"条目过多（{len(infos)} > {MAX_ENTRIES}）")

        total = 0
        filters = 0
        has_sound = False
        sound_dirs = set()

        for info in infos:
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/") or re.match(r"^[A-Za-z]:", name):
                raise ValueError(f"含可疑路径：{info.filename}")
            if name.endswith("/"):
                continue

            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                raise ValueError(f"解压后超过 {MAX_TOTAL_BYTES // 1024 // 1024} MB")

            lower = name.lower()
            if lower.endswith(".filter"):
                filters += 1
            elif lower.endswith(AUDIO_EXT):
                has_sound = True
                parent = os.path.dirname(name)
                if parent:
                    sound_dirs.add(os.path.basename(parent))

        if filters == 0:
            raise ValueError("压缩包里没有 .filter 文件")

        return filters, has_sound, sorted(sound_dirs)


def load_local_meta(assets_dir, asset_name):
    """读取仓库 assets/<asset文件名去掉.zip>.meta.json，作为人工元数据覆盖。"""
    if not assets_dir or not os.path.isdir(assets_dir):
        return {}
    meta_path = os.path.join(assets_dir, asset_name[:-4] + ".meta.json")
    if not os.path.isfile(meta_path):
        return {}
    try:
        with open(meta_path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as e:
        log(f"    警告：{meta_path} 解析失败（{e}）")
        return {}


def main(argv):
    if len(argv) < 3:
        log("用法：python scripts/build_index.py <owner> <repo> [--dry-run] [--token=xxx]")
        return 2

    owner, repo = argv[1], argv[2]
    dry_run = "--dry-run" in argv
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    for a in argv[3:]:
        if a.startswith("--token="):
            token = a.split("=", 1)[1]

    root = os.getcwd()
    assets_dir = os.path.join(root, "assets")

    errors, warnings = [], []

    log(f"读取 {owner}/{repo} 的 Release 列表…")
    try:
        releases = api_get(f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=100", token)
    except urllib.error.HTTPError as e:
        log(f"获取 Release 失败：HTTP {e.code} {e.reason}")
        if e.code == 403:
            log("提示：匿名 API 有速率限制，请在 CI 中自动带上 GITHUB_TOKEN。")
        return 1

    if not isinstance(releases, list):
        log(f"返回格式异常：{releases}")
        return 1

    log(f"共 {len(releases)} 个 Release\n")

    out_releases = []
    seen_ids = set()

    for rel in releases:
        if rel.get("draft"):
            log(f"跳过 draft：{rel.get('tag_name')}")
            continue

        tag = rel.get("tag_name", "")
        zips = [a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")]
        if not zips:
            log(f"[{tag}] 无 zip 资产，跳过")
            continue

        log(f"[{tag}] {len(zips)} 个资产")
        tag_season = season_from_tag(tag)

        packages = []
        for asset in sorted(zips, key=lambda a: a["name"]):
            name = asset["name"]
            m = ASSET_RE.match(name)
            if not m:
                msg = f"{tag}/{name}：文件名不符合 <id>-<赛季>-<版本>.zip，已跳过"
                warn(warnings, msg)
                log("  ✗ " + msg)
                continue

            pid = m.group("id").lower()
            season_raw = m.group("season")
            season = ("S" + re.sub(r"^[sS]", "", season_raw)) if season_raw else tag_season
            version = m.group("ver")

            # 唯一性：同 tag 下 id 不能重复
            uniq = f"{tag}/{pid}"
            if uniq in seen_ids:
                warn(warnings, f"{tag}：id「{pid}」重复，后一个被忽略")
            seen_ids.add(uniq)

            # 下载校验
            url = asset["browser_download_url"]
            try:
                log(f"  ↓ {name}（{asset['size'] / 1024 / 1024:.2f} MB）")
                data = api_get_bytes(url, token)
            except Exception as e:
                msg = f"{tag}/{name}：下载失败（{e}）"
                errors.append(msg)
                log("  ✗ " + msg)
                continue

            sha = hashlib.sha256(data).hexdigest()

            try:
                file_count, has_sound, sound_dirs = inspect_zip_bytes(data)
            except zipfile.BadZipFile:
                msg = f"{tag}/{name}：不是有效 zip"
                errors.append(msg)
                log("  ✗ " + msg)
                continue
            except ValueError as e:
                msg = f"{tag}/{name}：{e}"
                errors.append(msg)
                log("  ✗ " + msg)
                continue

            meta = load_local_meta(assets_dir, name)

            display = (meta.get("name") or "").strip() or pid
            author = (meta.get("author") or "").strip() or pid
            license_text = (meta.get("license") or "").strip()
            if not license_text:
                warn(warnings, f"{tag}/{name}：没有 license，建议在 assets/ 补 meta 说明授权")

            entry = {
                "id": pid,
                "name": display,
                "author": author,
                "season": (meta.get("season") or season or "").strip(),
                "game": (meta.get("game") or "poe1").strip(),
                "description": (meta.get("description") or "").strip(),
                "version": version,
                "fileCount": file_count,
                "packageSize": len(data),
                "hasSound": has_sound,
                "soundDirectories": sound_dirs,
                "assetUrl": url,
                "assetName": name,
                "sha256": sha,
                "releaseTag": tag,
                "homepage": (meta.get("homepage") or "").strip(),
                "license": license_text,
            }
            packages.append(entry)

            log(f"      {display} · {author} · v{version} · "
                f"{file_count} 个过滤器 · {'含音效' if has_sound else '无音效'}")

        if not packages:
            log(f"[{tag}] 没有可用的包，整版跳过")
            continue

        # 版本内按作者名排序，界面上更整齐
        packages.sort(key=lambda p: (p["author"], p["id"]))

        out_releases.append({
            "tag": tag,
            "name": rel.get("name") or tag,
            "body": (rel.get("body") or "")[:4000],
            "publishedAt": rel.get("published_at") or "",
            "prerelease": bool(rel.get("prerelease")),
            "htmlUrl": rel.get("html_url") or "",
            "packages": packages,
        })
        log("")

    # 版本从新到旧
    out_releases.sort(key=lambda r: (r["publishedAt"] or ""), reverse=True)

    index = {
        "schema": 2,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notice": "本索引由仓库 CI 自动生成。收录过滤器的版权归原作者，转载须获授权。",
        "releases": out_releases,
    }

    log("=" * 56)
    for w in warnings:
        log(f"警告：{w}")
    for e in errors:
        log(f"错误：{e}")

    if errors:
        log(f"\n有 {len(errors)} 个资产处理失败，未生成索引（避免索引与实际不一致）。")
        return 1

    if not out_releases:
        log("\n没有任何可用 Release，未生成索引。")
        return 1

    total_pkgs = sum(len(r["packages"]) for r in out_releases)

    if dry_run:
        log(f"\n[dry-run] 将生成 {len(out_releases)} 个版本 / {total_pkgs} 个包，未写文件。")
        log(json.dumps(index, ensure_ascii=False, indent=2)[:1200] + "\n…")
        return 0

    out_path = os.path.join(root, "index.json")
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(index, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    log(f"\n已生成 index.json：{len(out_releases)} 个版本 / {total_pkgs} 个包")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
