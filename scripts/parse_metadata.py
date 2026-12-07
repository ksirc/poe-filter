#!/usr/bin/env python3
"""
从 zip 包内容自动推断过滤器元数据 —— 不需要手写 meta.json。

推断来源（全部来自压缩包本身）：
1. **作者/系列名** ← 包内 .filter 的文件名
     1.S31[Poe1过滤By文子] 开荒（1-70）.filter   → 过滤By文子
     [1][S31]一乐过滤[lv1-68]弓系开荒.filter      → 一乐过滤
   NeverSink's filter - 6-UBER-STRICT.filter   → NeverSink's
2. **音效目标目录名** ← .filter 内容里的 CustomAlertSound "目录\\文件.mp3"
3. **多套音效包** ← zip 内的音频目录 + 各自文件数与大小
4. **赛季** ← 文件名里的 S31 / 资产名里的 s31 / Release tag
5. **档位名** ← 文件名去序号与系列名后的剩余部分

这套逻辑与客户端 C# 的 FilterSeriesGrouper.ParseName 保持一致，
因为同一条信息在"仓库索引"和"本地安装扫描"两处都要能得出相同结果。
"""

import os
import re
import zipfile

# 档位关键词（与 C# StageKeywords 保持一致）
STAGE_KEYWORDS = [
    ("开荒", 10), ("前期", 15), ("异界", 40), ("过渡", 50),
    ("中期", 60), ("速刷", 70), ("后期", 80), ("打宝", 90),
    ("进阶", 95), ("攻坚", 100), ("毕业", 110), ("终局", 120),
]

STAGE_WORDS = [k for k, _ in STAGE_KEYWORDS]

# 括号：半角与全角都要支持（国服文件名大量用全角）
BRACKET_RE = re.compile(r"[\[\(（【]([^\[\]\(\)（）【】]{1,200})[\]\)）】]")

# 版本/赛季标记：S31、S30
SEASON_RE = re.compile(r"\bS(\d{1,3})\b", re.IGNORECASE)

# 等级区间：lv1-68、1-70、Lv100
LEVEL_RE = re.compile(r"(?:lv|lvl|level)?\s*\d{1,3}(?:\s*-\s*\d{1,3})?", re.IGNORECASE)

AUDIO_EXT = (".mp3", ".ogg", ".wav")

# 清掉开头的平台/序号噪声
LEADING_NOISE_RE = re.compile(r"^\s*(?:\d+\s*[\.、\]]\s*)?", re.UNICODE)


def _strip_leading_noise(name):
    """去掉 `1.` `[1]` `1、` 这类前缀。"""
    s = name
    # 反复剥，直到稳定（可能叠了 `1.[1]`）
    for _ in range(4):
        before = s
        s = re.sub(r"^\s*[\[\(（]?\s*\d+\s*[\]\)）]?\s*[\.、]?\s*", "", s)
        if s == before:
            break
    return s.strip()


def _find_series_in_text(text):
    """
    从纯文本里找作者/系列名。

    优先匹配含「过滤」或「filter」的片段，因为作者名通常这么写。
    返回去掉前后噪声后的名字，找不到返回空串。
    """
    if not text:
        return ""

    t = text.strip(" -_.")

    # 剥掉平台前缀 `Poe1` / `POE1`，否则正则会把 `Poe1过滤` 整段吃掉，
    # 而作者本意是「过滤By文子」。
    t = re.sub(r"^(?:Poe|POE)\s*\d+\s*", "", t).strip()

    # 「过滤By文子」这种结构最明确，优先
    m = re.search(r"(过滤\s*[Bb][Yy]\s*[\u4e00-\u9fffA-Za-z]{1,12})", t)
    if m:
        return m.group(1)

    # 中文「xx过滤」：不能把前面的平台名带进来
    m = re.search(r"([\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9'’]{0,18}过滤)", t)
    if m:
        return m.group(1)

    # 英文 xxx filter
    m = re.search(r"([A-Za-z][\w'’\s\-]{1,30}?)\s+filter\b", t, re.IGNORECASE)
    if m:
        return m.group(1).strip()

    return ""


def friendly_display_name(series):
    """
    把系列名变成更适合当"显示名"的形式。

    作者名常见写法有三种：
      「过滤By文子」  —— 语义是"文子做的过滤"，显示成「文子过滤」更自然
      「一乐过滤」    —— 已经很自然，原样用
      「NeverSink's」 —— 英文名，补上 filter 更像产品名

    这里只做轻度整理，不改语义；玩家仍可在 assets/ 里用 meta 覆盖。
    """
    s = (series or "").strip()
    if not s:
        return ""

    # 「过滤By文子」→「文子过滤」
    m = re.match(r"^过滤\s*[Bb][Yy]\s*(.+)$", s)
    if m:
        who = m.group(1).strip()
        if who:
            return f"{who}过滤"

    return s


def _is_clean_name(s):
    """判断能否直接作为系列名（不含档位词、不是纯等级区间）。"""
    if not s or not (2 <= len(s) <= 30):
        return False
    if re.match(r"^(?:lv|lvl|level)?\s*\d", s, re.IGNORECASE):
        return False
    if re.match(r"^S\d{1,3}$", s, re.IGNORECASE):
        return False
    if re.match(r"^\d", s):
        return False
    for kw in STAGE_WORDS:
        if kw in s:
            return False
    # 纯符号
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", s):
        return False
    return True


def _strip_stage_words(text):
    """去掉档位关键词，剩下的通常是系列名主体。"""
    s = text
    for kw in STAGE_WORDS:
        s = s.replace(kw, " ")
    s = re.sub(r"\s+", " ", s).strip(" -_.,、")
    return s


def parse_filter_name(filename):
    """
    解析单个 .filter 文件名，返回 (系列名, 赛季, 档位名)。

    与 C# FilterSeriesGrouper.ParseName 同逻辑。示例：

        1.S31[Poe1过滤By文子] 开荒（1-70）.filter
          → ("过滤By文子", "S31", "开荒 1-70")

        [1][S31]一乐过滤[lv1-68]弓系开荒.filter
          → ("一乐过滤", "S31", "lv1-68 弓系开荒")

        NeverSink's filter - 6-UBER-STRICT.filter
          → ("NeverSink's", "", "filter - 6-UBER-STRICT")
    """
    name = os.path.basename(filename)
    if name.lower().endswith(".filter"):
        name = name[:-7]

    working = _strip_leading_noise(name)

    # 抽取并移除赛季标记
    season = ""
    m = SEASON_RE.search(working)
    if m:
        season = "S" + m.group(1)
        working = working[:m.start()] + " " + working[m.end():]

    # 抽取括号内容并剥离
    brackets = []
    stripped = working
    for bm in BRACKET_RE.finditer(working):
        brackets.append(bm.group(1).strip())
        stripped = stripped.replace(bm.group(0), " ")
    stripped = re.sub(r"\s+", " ", stripped).strip()

    series = ""

    # 1) 括号里含「过滤/filter」的作者名最优先
    #    （`[Poe1过滤By文子] 万粉打宝` 的裸文本只剩档位名，必须靠括号）
    for inner in brackets:
        found = _find_series_in_text(inner)
        if found:
            series = found
            break

    # 2) 裸文本里含「过滤/filter」
    if not series:
        series = _find_series_in_text(stripped)

    # 3) 裸文本去掉档位词后仍剩名字主体
    if not series:
        core = _strip_stage_words(stripped)
        if _is_clean_name(core):
            series = core

    # 4) 退回括号里第一个不像等级标记的内容
    if not series:
        for inner in brackets:
            if re.match(r"^(?:lv|lvl|level)?\s*\d", inner, re.IGNORECASE):
                continue
            if re.match(r"^S\d{1,3}$", inner, re.IGNORECASE):
                continue
            if _is_clean_name(inner):
                series = inner
                break

    # 5) 实在没有就用整个名字
    if not series:
        series = stripped.strip() or name

    # 档位名：去掉系列名、序号、赛季、平台前缀与括号符号，保留等级区间
    stage = name
    # 先剥掉所有已知噪声，避免留下 `1.S31 Poe1` 这样的前缀
    for noise in (series, season, "Poe1", "POE1", "Poe2", "POE2"):
        if noise:
            stage = stage.replace(noise, " ")
    stage = _strip_leading_noise(stage)
    stage = re.sub(r"[\[\]\(\)（）【】]", " ", stage)
    stage = re.sub(r"\s+", " ", stage).strip(" -_.,、")
    stage = re.sub(r"^(?:Poe\d?|POE\d?)\s+", "", stage, flags=re.IGNORECASE).strip()

    return series.strip(), season, stage


def read_sound_refs(filter_bytes):
    """
    从 .filter 内容读出它引用的音效目录名。

    写法：CustomAlertSound "音效\\高级纪念币.mp3" 300
    返回有序去重列表（保持首次出现顺序，便于稳定输出）。
    """
    text = None
    for enc in ("utf-8", "gbk"):
        try:
            text = filter_bytes.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        text = filter_bytes.decode("utf-8", errors="ignore")

    dirs = []
    seen = set()
    for m in re.finditer(r'CustomAlertSound\s+"([^"]+)"', text, re.IGNORECASE):
        path = m.group(1).replace("/", "\\")
        if "\\" not in path:
            continue
        d = path.rsplit("\\", 1)[0].strip()
        if d and d.lower() not in seen:
            seen.add(d.lower())
            dirs.append(d)
    return dirs


def analyze_zip(zpath_or_bytes, max_filter_read=200_000):
    """
    分析 zip 内容，返回自动推断的完整元数据。

    返回 dict：
      series          作者/系列名（如「过滤By文子」）
      season          赛季（如 S31，可能为空）
      stages          档位名列表
      soundTarget     音效目标目录名（游戏唯一认的名字）
      soundRefs       过滤器引用的音效目录（可能多个）
      soundPacks      可选音效套装列表
      filterCount     .filter 文件数
      hasSound        是否含音效
      filterNames     包内 filter 文件名（便于排查）
    """
    if isinstance(zpath_or_bytes, (bytes, bytearray)):
        import io
        zf = zipfile.ZipFile(io.BytesIO(zpath_or_bytes))
        close = True
    else:
        zf = zipfile.ZipFile(zpath_or_bytes)
        close = True

    try:
        infos = zf.infolist()

        filter_names = []
        filter_blobs = []
        sound_refs = []
        seen_refs = set()
        pack_stats = {}     # 目录名 -> [文件数, 字节数]

        for info in infos:
            name = info.filename.replace("\\", "/")
            if name.endswith("/"):
                continue
            lower = name.lower()

            if lower.endswith(".filter"):
                base = os.path.basename(name)
                filter_names.append(base)
                try:
                    with zf.open(info) as fh:
                        blob = fh.read(max_filter_read)
                    filter_blobs.append(blob)
                    for d in read_sound_refs(blob):
                        if d.lower() not in seen_refs:
                            seen_refs.add(d.lower())
                            sound_refs.append(d)
                except Exception:
                    pass
            elif lower.endswith(AUDIO_EXT):
                parent = os.path.dirname(name)
                if not parent:
                    continue
                d = os.path.basename(parent)
                st = pack_stats.setdefault(d, [0, 0])
                st[0] += 1
                st[1] += info.file_size

        # ---- 从 filter 文件名解析系列/赛季/档位 ----
        parsed = [parse_filter_name(n) for n in filter_names]
        series_votes = {}
        season_votes = {}
        stages = []
        for (sr, seas, stg) in parsed:
            if sr:
                series_votes[sr] = series_votes.get(sr, 0) + 1
            if seas:
                season_votes[seas] = season_votes.get(seas, 0) + 1
            if stg:
                stages.append(stg)

        # 取出现次数最多的（多个档位通常一致）
        series = max(series_votes.items(), key=lambda kv: kv[1])[0] if series_votes else ""
        season = max(season_votes.items(), key=lambda kv: kv[1])[0] if season_votes else ""

        # ---- 音效目标目录 ----
        # 优先用 filter 内容里引用的第一个；没有则退回落到的音效目录
        if sound_refs:
            sound_target = sound_refs[0]
        elif pack_stats:
            sound_target = sorted(pack_stats)[0]
        else:
            sound_target = ""

        # ---- 音效套装 ----
        packs = []
        for d, (cnt, size) in pack_stats.items():
            looks_like = ("音效" in d) or (sound_target and d.lower() == sound_target.lower())
            if not looks_like or cnt < 5:
                continue
            is_default = bool(sound_target) and d.lower() == sound_target.lower()
            if is_default:
                display = "默认（作者原版）"
            elif d.endswith("音效"):
                display = d[:-2].strip(" -_") or d
            else:
                display = d
            packs.append({
                "sourceDirectory": d,
                "displayName": display,
                "fileCount": cnt,
                "sizeBytes": size,
                "isDefault": is_default,
            })
        packs.sort(key=lambda p: (not p["isDefault"], -p["fileCount"]))

        return {
            "series": series,
            "season": season,
            "stages": stages,
            "soundTarget": sound_target,
            "soundRefs": sound_refs,
            "soundPacks": packs,
            "filterCount": len(filter_names),
            "hasSound": bool(pack_stats),
            "filterNames": sorted(filter_names),
        }
    finally:
        if close:
            zf.close()
