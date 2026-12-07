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

try:
    from parse_metadata import analyze_zip, friendly_display_name
except ImportError:  # 兼容被当模块导入的情况
    from scripts.parse_metadata import analyze_zip, friendly_display_name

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


def load_previous_index(root):
    """
    读取已有的 index.json，用于增量构建。

    为什么需要增量：CI 可能每 15 分钟跑一次兜底，若每次都把几十 MB 的 zip 全下回来，
    既慢又浪费 Actions 额度。已解析过的资产按「文件名 + 大小 + 上传时间」判重，
    命中就复用旧结果，只下载真正新增或替换过的资产。
    """
    path = os.path.join(root, "index.json")
    if not os.path.isfile(path):
        return {}

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}

    cache = {}
    for rel in data.get("releases", []):
        for p in rel.get("packages", []):
            key = (p.get("assetName", ""), p.get("packageSize", 0), p.get("assetUpdatedAt", ""))
            if key[0]:
                cache[key] = p
    return cache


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
    """
    校验并分析 zip，返回 (fileCount, hasSound, soundDirs, soundPacks)。

    soundPacks 列出包内的音效套装：
    一个包常带多套音效（如 默认/可爱妹妹/温柔姐姐/抖音小结巴），
    文件名对齐、内容不同，玩家可任选。客户端据此让用户选择并支持事后切换。
    """
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ValueError(f"条目过多（{len(infos)} > {MAX_ENTRIES}）")

        total = 0
        filters = 0
        filters_data = []      # 保存 filter 内容片段，用于提取真正引用的音效目录
        has_sound = False
        sound_dirs = set()
        # 目录名 -> [文件数, 总字节]
        pack_stats = {}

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
                # 只读前 200KB 就够（CustomAlertSound 都在文件前部）
                try:
                    with z.open(info) as fh:
                        filters_data.append(fh.read(200_000))
                except Exception:
                    pass
            elif lower.endswith(AUDIO_EXT):
                has_sound = True
                parent = os.path.dirname(name)
                if parent:
                    dir_name = os.path.basename(parent)
                    sound_dirs.add(dir_name)
                    st = pack_stats.setdefault(dir_name, [0, 0])
                    st[0] += 1
                    st[1] += info.file_size

        if filters == 0:
            raise ValueError("压缩包里没有 .filter 文件")

        # 目标目录名必须从过滤器内容里读 —— 这才是游戏真正会去找的目录名。
        # 不能按字母序猜：一乐的包里有 4 个音效目录，字母序第一个是「可爱妹妹版音效」，
        # 但过滤器实际写死的是「音效」。
        referenced = set()
        for raw in filters_data:
            text = None
            for enc in ("utf-8", "gbk"):
                try:
                    text = raw.decode(enc)
                    break
                except Exception:
                    continue
            if text is None:
                text = raw.decode("utf-8", errors="ignore")

            for m in re.finditer(r'CustomAlertSound\s+"([^"]+)"', text, re.IGNORECASE):
                p = m.group(1).replace("/", "\\")
                if "\\" in p:
                    referenced.add(p.rsplit("\\", 1)[0])

        if referenced:
            target = sorted(referenced)[0]
        else:
            target = sorted(sound_dirs)[0] if sound_dirs else "音效"

        packs = []
        for dir_name, (cnt, size) in pack_stats.items():
            looks_like = ("音效" in dir_name) or (dir_name.lower() == target.lower())
            if not looks_like or cnt < 5:
                continue
            is_default = dir_name.lower() == target.lower()
            if is_default:
                display = "默认（作者原版）"
            elif dir_name.endswith("音效"):
                display = dir_name[:-2].strip(" -_") or dir_name
            else:
                display = dir_name
            packs.append({
                "sourceDirectory": dir_name,
                "displayName": display,
                "fileCount": cnt,
                "sizeBytes": size,
                "isDefault": is_default,
            })

        # 默认优先，其余按完整度
        packs.sort(key=lambda p: (not p["isDefault"], -p["fileCount"]))

        return filters, has_sound, sorted(sound_dirs), packs, target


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

    # 增量缓存：上次已解析过的资产，命中则不重复下载
    prev_cache = load_previous_index(root)
    if prev_cache:
        log(f"发现上次索引，{len(prev_cache)} 个资产可复用（未变化的不会重复下载）")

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
            asset_updated = asset.get("updated_at") or asset.get("created_at") or ""

            # 增量：同名 + 同大小 + 同上传时间 → 复用上次解析结果，跳过下载
            cache_key = (name, asset["size"], asset_updated)
            if cache_key in prev_cache:
                cached = dict(prev_cache[cache_key])
                cached["assetUrl"] = url          # 地址可能随 tag 变化，总是刷新
                cached["releaseTag"] = tag
                # meta 可能被改过（换中文名/授权），重新读取覆盖
                meta = load_local_meta(assets_dir, name)
                for k_src, k_dst in (("name", "name"), ("author", "author"),
                                     ("description", "description"), ("license", "license"),
                                     ("homepage", "homepage"), ("season", "season"),
                                     ("game", "game")):
                    if meta.get(k_src):
                        cached[k_dst] = str(meta[k_src]).strip()
                packages.append(cached)
                log(f"  = {name}（未变化，复用上次结果）")
                continue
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
                file_count, has_sound, sound_dirs, sound_packs, sound_target = inspect_zip_bytes(data)

                # 从压缩包内容自动推断元数据（作者名、档位、音效目标等）
                # 这样绝大多数包**不需要手写 meta.json**
                auto = analyze_zip(data)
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

            # 优先级：meta 手填 > 自动推断 > 文件名 id
            # 自动推断来自包内 .filter 的文件名与内容，所以通常无需手写 meta
            auto_author = (auto.get("series") or "").strip()
            auto_display = friendly_display_name(auto_author)

            display = (meta.get("name") or "").strip() or auto_display or pid
            author = (meta.get("author") or "").strip() or auto_author or pid
            license_text = (meta.get("license") or "").strip()
            if not license_text:
                warn(warnings, f"{tag}/{name}：没有 license，建议在 assets/ 补 meta 说明授权")

            # 赛季：meta > 包内文件名 > 资产名 > Release tag
            final_season = ((meta.get("season") or "").strip()
                            or (auto.get("season") or "").strip()
                            or season or "")

            # 描述：meta > 用档位列表自动生成
            desc = (meta.get("description") or "").strip()
            if not desc and auto.get("stages"):
                desc = "档位：" + "、".join(auto["stages"][:8])
                if len(auto["stages"]) > 8:
                    desc += f" 等 {len(auto['stages'])} 个"

            entry = {
                "id": pid,
                "name": display,
                "author": author,
                "season": final_season,
                "game": (meta.get("game") or "poe1").strip(),
                "description": desc,
                "version": version,
                "fileCount": file_count,
                "packageSize": len(data),
                "hasSound": has_sound,
                "soundDirectories": sound_dirs,
                "soundTargetDirectory": (auto.get("soundTarget") or sound_target),
                "soundPacks": (auto.get("soundPacks") or sound_packs),
                "stages": auto.get("stages") or [],
                "autoParsed": {
                    "series": auto_author,
                    "season": auto.get("season") or "",
                    "soundTarget": auto.get("soundTarget") or "",
                },
                "assetUrl": url,
                "assetName": name,
                "sha256": sha,
                "releaseTag": tag,
                "assetUpdatedAt": asset_updated,
                "homepage": (meta.get("homepage") or "").strip(),
                "license": license_text,
            }
            packages.append(entry)

            src = "meta" if meta.get("name") else "自动推断"
            log(f"      {display} · {author} · v{version} · "
                f"{file_count} 个过滤器 · {'含音效' if has_sound else '无音效'}（来源：{src}）")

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
