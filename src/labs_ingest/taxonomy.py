"""学科门类库（v1.13.0）：加载 `zjnote/data/taxonomy.yaml` + 分类/映射/联动。

用户第 4② 条要求：把"3 个写死的领域"升级为**规范化学科门类库**，
导入时可选大门类（系统自动细化到方向），设置里能声明研究兴趣，
三者（导入 / 推荐 / 综述切片）强联动。

设计要点：
  · taxonomy 是**结构化数据**（yaml），不是代码里的 if-else —— 共享出去后用户可以自己加门类；
  · 分类是**可解释的打分**：arxiv 类目命中 + 关键词命中（标题权重更高），
    并对"门类/一级"两级汇总，输出 top1 + 置信度；
  · 置信度 < 阈值（默认 0.55）或没有任何精读信息（无 TL;DR/摘要）⇒ `unclassified`（待定），
    绝不硬分（用户明确要求）。
"""
from __future__ import annotations

import copy
import os
import re
from functools import lru_cache
from pathlib import Path

# ---------------------------------------------------------------- 数据文件定位 --
# R48-P1-0（发布阻断）：taxonomy.yaml 曾经是"仓库根相对 + 未入库 + 未进 package-data"——
#   · `.gitignore` 的非锚定 `data/` 规则把它误伤成未跟踪文件；
#   · `pyproject.toml` 的 package-data 没声明它；
# 结果：干净 clone / `pip install` 之后 `TAXO_PATH.read_text()` 直接 FileNotFoundError，
# 分类 / 推荐 / 切片 / W19 全线失效。现在改为**按安装形态解析**（见 `taxo_path()`），
# 缺件时抛带修复提示的 `TaxonomyDataMissing`，绝不再静默返回空树。
#
# ⚠️ 下一行 `TAXO_PATH` 的**字面量不能改**：`opensource/repos.yml` 的 `patches` 以它作为
# `find` 锚点，把主仓的 `parent.parent/"data"` 换成 `parent/"data"`（开源子仓 data/ 在包内）。
# 改字面量会让 `opensource/build_repos.py` 补丁失配直接报错；读取一律走 `taxo_path()`。
TAXO_PATH = Path(__file__).resolve().parent.parent / "data" / "taxonomy.yaml"

TAXO_NAME = "taxonomy.yaml"
_ENV_KEYS = ("ZJNOTE_TAXONOMY", "ZJNOTE_TAXONOMY_PATH")


class TaxonomyDataMissing(FileNotFoundError):
    """门类数据文件缺失（安装不完整）。继承 FileNotFoundError，兼容既有的 except 写法。"""


def taxo_candidates() -> list[tuple[str, Path]]:
    """按优先级列出 taxonomy.yaml 的候选位置（只列候选，不判断存在性）。

    优先级：env `ZJNOTE_TAXONOMY` → 包内 `data/` → 仓库根 `zjnote/data/`。
    包内候选同时覆盖两种发布形态：
      · 主仓：`zjnote/ingest/taxonomy.py` → `zjnote/data/taxonomy.yaml`（包的上一级）；
      · 开源子仓：`labs_taxonomy/taxonomy.py` → `labs_taxonomy/data/taxonomy.yaml`（包内）。
    """
    out: list[tuple[str, Path]] = []
    env = next((os.environ[k] for k in _ENV_KEYS if os.environ.get(k)), "")
    if env:
        out.append((f"env {_ENV_KEYS[0]}", Path(env).expanduser()))
    here = Path(__file__).resolve()
    for base in (here.parent.parent, here.parent):
        cand = base / "data" / TAXO_NAME
        if all(cand != p for _label, p in out):
            out.append((f"包内数据 {cand}", cand))
    seen = {p for _label, p in out}
    for base in (Path.cwd(), *here.parents):
        cand = base / "zjnote" / "data" / TAXO_NAME
        if cand in seen:
            continue
        seen.add(cand)
        out.append((f"仓库根 {base}", cand))
    return out


def taxo_path(*, strict: bool = True) -> Path | None:
    """解析 taxonomy.yaml 的实际路径（先命中先用）。

    `strict=False` 时找不到返回 None（用于诊断/可选功能）；默认 `strict=True`，
    找不到抛 `TaxonomyDataMissing`。env 显式指定但文件不存在时**不回退**——静默忽略
    用户的显式配置比报错更难排查，直接给出"环境变量指错"的提示。
    """
    cands = taxo_candidates()
    env_set = any(os.environ.get(k) for k in _ENV_KEYS)
    for label, path in cands:
        if path.is_file():
            return path
        if env_set and label.startswith("env "):
            if strict:
                raise TaxonomyDataMissing(_missing_msg(cands, env_bad=True))
            return None
    if not strict:
        return None
    raise TaxonomyDataMissing(_missing_msg(cands, env_bad=False))


def _missing_msg(cands: list[tuple[str, Path]], *, env_bad: bool) -> str:
    """缺件错误文案：点名"安装不完整"+ 逐条列出试过的位置 + 三条可执行修复。"""
    tried = "\n".join(f"  - [{label}] {path}" for label, path in cands)
    head = ("环境变量 ZJNOTE_TAXONOMY 指向的文件不存在（拼写/路径错？）" if env_bad
            else "所有候选位置都没有 taxonomy.yaml")
    return (
        f"门类数据文件缺失：{head}。\n"
        "这是**安装不完整**（包内数据文件没随包/没解压出来，不是空门类树）。已尝试：\n"
        f"{tried}\n"
        "修复：\n"
        "  ① 源码运行：确认仓库里 `zjnote/data/taxonomy.yaml` 存在且已被 git 跟踪"
        "（v1.46 起 `.gitignore` 用 `/data/` 根锚定，不再误伤 `zjnote/data/`）；\n"
        "  ② pip 安装：`pip install --force-reinstall --no-cache-dir zjnote`；\n"
        "  ③ 自定义门类：`export ZJNOTE_TAXONOMY=/abs/path/to/taxonomy.yaml`。"
    )


@lru_cache(maxsize=1)
def load() -> dict:
    """加载并规范化门类树（缺 pyyaml 时退化为最小实现，只解析 slug/name/keywords 行）。

    数据文件缺失时抛 `TaxonomyDataMissing`（带修复提示）——**不返回空树**：
    空树会让分类/推荐/切片静默降级，只有 W19 会喊一声（R48-P1-0）。
    """
    path = taxo_path()
    text = path.read_text(encoding="utf-8")
    try:
        import yaml
        data = yaml.safe_load(text)
    except Exception:
        data = _mini_parse(text)
    return data or {"disciplines": [], "legacy_domains": {}, "default_topic": "unclassified",
                    "low_confidence_threshold": 0.55}






def _yaml_strip_comment(line: str) -> str:
    """去掉行尾注释（引号内的 # 不算）。"""
    out, quote = [], ""
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            continue
        if ch == "#":
            break
        out.append(ch)
    return "".join(out).rstrip()


def _yaml_unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


def _yaml_scalar(raw: str):
    """标量：去引号 + 尝试 int/float（与 yaml 的标量类型保持一致）。"""
    s = _yaml_unquote(raw.strip())
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _flow_skip(s: str, i: int) -> int:
    while i < len(s) and s[i].isspace():
        i += 1
    return i


def _flow_quoted(s: str, i: int) -> tuple[str, int]:
    """解析 flow 字符串（单/双引号；支持 \\ 转义与 YAML 单引号 ''）。"""
    q = s[i]
    i += 1
    out: list[str] = []
    while i < len(s):
        ch = s[i]
        if q == '"' and ch == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            out.append({"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}.get(nxt, nxt))
            i += 2
            continue
        if ch == q:
            if q == "'" and i + 1 < len(s) and s[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return "".join(out), i


def _flow_value(s: str, i: int):
    """递归解析 flow 值：`[...]` / `{...}` / 引号串 / 裸标量（v1.53.8 标准映射用）。"""
    i = _flow_skip(s, i)
    if i >= len(s):
        return None, i
    ch = s[i]
    if ch in "\"'":
        return _flow_quoted(s, i)
    if ch == "[":
        i += 1
        arr: list = []
        i = _flow_skip(s, i)
        if i < len(s) and s[i] == "]":
            return arr, i + 1
        while i < len(s):
            val, i = _flow_value(s, i)
            arr.append(val)
            i = _flow_skip(s, i)
            if i < len(s) and s[i] == ",":
                i += 1
                continue
            if i < len(s) and s[i] == "]":
                return arr, i + 1
            break
        return arr, i
    if ch == "{":
        i += 1
        obj: dict = {}
        i = _flow_skip(s, i)
        if i < len(s) and s[i] == "}":
            return obj, i + 1
        while i < len(s):
            i = _flow_skip(s, i)
            if i < len(s) and s[i] in "\"'":
                key, i = _flow_quoted(s, i)
            else:
                start = i
                while i < len(s) and s[i] not in ":,}":
                    i += 1
                key = s[start:i].strip()
            i = _flow_skip(s, i)
            if i < len(s) and s[i] == ":":
                i += 1
            val, i = _flow_value(s, i)
            obj[str(key)] = val
            i = _flow_skip(s, i)
            if i < len(s) and s[i] == ",":
                i += 1
                continue
            if i < len(s) and s[i] == "}":
                return obj, i + 1
            break
        return obj, i
    start = i
    while i < len(s) and s[i] not in ",]}":
        i += 1
    tok = s[start:i].strip()
    if tok in ("", "~", "null", "Null", "NULL"):
        return None, i
    if tok in ("true", "True", "TRUE"):
        return True, i
    if tok in ("false", "False", "FALSE"):
        return False, i
    return _yaml_scalar(tok), i


def _yaml_flow_list(raw: str) -> list:
    """解析 `[a, b, c]` 形式（兼容旧调用；内部走 `_flow_value` 递归解析）。"""
    s = raw.strip()
    if not (s.startswith("[") and s.endswith("]")):
        return []
    val, _ = _flow_value(s, 0)
    return val if isinstance(val, list) else []


def _yaml_value(raw: str):
    """标量 / flow 列表 / flow 映射（v1.53.8 起支持 standards/mapping/standard_codes）。"""
    s = raw.strip()
    if s.startswith("[") and s.endswith("]"):
        val, _ = _flow_value(s, 0)
        return val if isinstance(val, list) else []
    if s.startswith("{") and s.endswith("}"):
        val, _ = _flow_value(s, 0)
        return val if isinstance(val, dict) else {}
    if s in ("", "[]"):
        return [] if s == "[]" else ""
    return _yaml_scalar(s)


def _yaml_key(raw: str) -> str:
    return _yaml_unquote(raw.strip())


def _yaml_logical_lines(text: str):
    """把"跨行的 flow 列表"合并成逻辑行（taxonomy.yaml 里有 2 行才写完的 keywords）。"""
    buf, depth, quote = "", 0, ""
    for raw in text.splitlines():
        line = _yaml_strip_comment(raw)
        if not buf and not line.strip():
            continue
        if not buf:
            buf = line
        else:
            buf = buf.rstrip() + " " + line.strip()
        for ch in line:
            if quote:
                if ch == quote:
                    quote = ""
                continue
            if ch in "\"'":
                quote = ch
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
        if depth == 0 and not quote:
            yield buf
            buf, depth = "", 0
    if buf.strip():
        yield buf


def _mini_parse(text: str) -> dict:
    """没有 pyyaml 时的兜底：解析 taxonomy.yaml 用到的 YAML 子集。

    第四十七轮 F-01 重写：旧实现按固定缩进硬猜，正则写成 `^slug:` 而数据行是 `- slug:`，
    取到 None 再 `.strip()` 直接 AttributeError；即便不崩也丢光 keywords/arxiv_cats，
    让 `classify()` 静默恒返 unclassified。现在与 `yaml.safe_load` 做逐字段等价测试。

    v1.53.8：新增解析顶层 `standards:`（列表）/`mapping_policy:`（映射）以及节点级
    `mapping:`/`standard_codes:`（单行 flow 映射）——否则 `test_round47_fixes` 的
    "兜底 == yaml" 等价断言会在真实 taxonomy.yaml 上失败。
    """
    root: dict = {"disciplines": [], "legacy_domains": {},
                  "default_topic": "unclassified", "low_confidence_threshold": 0.55}
    cur_d: dict | None = None
    cur_f: dict | None = None
    cur_t: dict | None = None
    in_legacy = False
    mode: str | None = None
    cur_item: dict | None = None

    for line in _yaml_logical_lines(text):
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()

        # ---- 顶层分派（v1.53.8：standards / mapping_policy；既有 legacy_domains）----
        if indent == 0:
            if body.startswith("standards:"):
                root["standards"] = []
                mode, cur_item, in_legacy = "standards", None, False
                continue
            if body.startswith("mapping_policy:"):
                v = body.split(":", 1)[1].strip()
                root["mapping_policy"] = _yaml_value(v) if v else {}
                mode, in_legacy = "policy", False
                continue
            if body.startswith("legacy_domains:"):
                in_legacy, mode = True, None
                continue
            mode, in_legacy = None, False
            if ":" in body:
                k, v = body.split(":", 1)
                k = _yaml_key(k)
                if k in ("disciplines", "fields", "topics"):
                    continue
                if v.strip():
                    root[k] = _yaml_value(v)
                continue

        # ---- standards 列表 ----
        if mode == "standards":
            if indent == 2 and body.startswith("- "):
                val = _yaml_value(body[2:])
                item = val if isinstance(val, dict) else {}
                root.setdefault("standards", []).append(item)
                cur_item = item
                continue
            if indent == 4 and ":" in body and cur_item is not None:
                k, v = body.split(":", 1)
                cur_item[_yaml_key(k)] = _yaml_value(v)
                continue
            mode = None

        # ---- mapping_policy 映射（块风格兜底；当前数据是单行 flow）----
        if mode == "policy":
            if indent == 2 and ":" in body:
                k, v = body.split(":", 1)
                root.setdefault("mapping_policy", {})[_yaml_key(k)] = _yaml_value(v)
                continue
            mode = None

        # ---- legacy_domains（缩进 2 的 key: value）----
        if in_legacy:
            if indent == 2 and ":" in body:
                k, v = body.split(":", 1)
                root["legacy_domains"][_yaml_key(k)] = str(_yaml_value(v))
                continue
            in_legacy = False

        # ---- 列表项 ----
        if body.startswith("- "):
            item = body[2:]
            if ":" not in item:
                continue
            k, v = item.split(":", 1)
            k, v = _yaml_key(k), _yaml_value(v)
            node = {k: v}
            if indent == 2:                       # discipline
                root["disciplines"].append(node)
                cur_d, cur_f, cur_t = node, None, None
            elif indent == 6:                     # field
                if cur_d is not None:
                    cur_d.setdefault("fields", []).append(node)
                    cur_f, cur_t = node, None
            elif indent == 10:                    # topic
                if cur_f is not None:
                    cur_f.setdefault("topics", []).append(node)
                    cur_t = node
            continue

        # ---- 节点属性（`key: value`；mapping/standard_codes 是单行 flow 映射）----
        if ":" in body:
            k, v = body.split(":", 1)
            k, v = _yaml_key(k), _yaml_value(v)
            if k in ("fields", "topics") and not str(v).strip():
                continue
            if indent == 4 and cur_d is not None:
                _yaml_assign(cur_d, k, v)
            elif indent == 8 and cur_f is not None:
                _yaml_assign(cur_f, k, v)
            elif indent == 12 and cur_t is not None:
                _yaml_assign(cur_t, k, v)
            elif indent <= 2 and k in root:
                root[k] = v
    return root


def _yaml_assign(node: dict, key: str, val) -> None:
    node[key] = val


def _all_topics() -> list[dict]:
    out = []
    for d in load().get("disciplines") or []:
        for f in d.get("fields") or []:
            for t in f.get("topics") or []:
                out.append({**t, "discipline": d["slug"], "discipline_name": d.get("name"),
                            "field": f["slug"], "field_name": f.get("name")})
    return out


def topics() -> list[dict]:
    return _all_topics()


def disciplines() -> list[dict]:
    """给前端的门类树（只含 slug/name/一级/方向数），用于导入弹窗与设置页。"""
    out = []
    for d in load().get("disciplines") or []:
        fields = []
        for f in d.get("fields") or []:
            fields.append({"slug": f["slug"], "name": f.get("name"),
                           "topics": [{"slug": t["slug"], "name": t.get("name")}
                                      for t in (f.get("topics") or [])]})
        out.append({"slug": d["slug"], "name": d.get("name"), "fields": fields,
                    "topic_count": sum(len(f["topics"]) for f in fields)})
    return out


def path_of(topic_slug: str) -> dict | None:
    """topic slug → 完整路径（评审批/切片 key 用）。"""
    for t in _all_topics():
        if t["slug"] == topic_slug:
            return {"discipline": t["discipline"], "field": t["field"], "topic": t["slug"],
                    "field_path": f"{t['discipline']}/{t['field']}",
                    "discipline_name": t.get("discipline_name"),
                    "field_name": t.get("field_name"), "topic_name": t.get("name"),
                    "path": f"{t['discipline']}/{t['field']}/{t['slug']}"}
    return None


def map_legacy(domain: str) -> str:
    """老 `documents.domain` → topic slug（迁移用；未知落 unclassified）。"""
    return (load().get("legacy_domains") or {}).get(domain or "", "unclassified")


def _norm(t: str) -> str:
    """归一化：小写 + **去掉所有空白**。

    为什么去空白：本库有不少 PDF 抽出来的标题是粘连的
    （`ScalingPerformanceofLargeLanguageModel`），带空格的 keyword 永远匹配不上；
    去空白后 `large language model` 也能命中 `LargeLanguageModel`。
    """
    return re.sub(r"\s+", "", (t or "").lower())


def _hits(text_ns: str, keywords: list[str]) -> int:
    """命中个数（**绝对值**，不按词表长度归一）。

    为什么不归一：一归一分，长词表（一级学科有 10+ 个词）就把单命中稀释到 0.1，
    于是"photodetector 明确属于光电子"也判不出来（实测全落"待定"）。
    """
    if not keywords or not text_ns:
        return 0
    return sum(1 for k in keywords if k and _norm(k) in text_ns)


@lru_cache(maxsize=1)
def kw_df() -> dict[str, int]:
    """每个关键词出现在**几个方向**的关键词表里（用于降权泛词）。

    v1.18.0（R17-③）：为什么需要——旧打分是"数命中个数"，而 `training` / `inference` /
    `performance` / `channel` 这类词同时挂在 3–4 个方向上，于是两三个方向分数咬得很近，
    置信度全被压到阈值以下（实测 1405 篇里 470 篇落"方向待定"）。泛词必须降权，
    专指词（多词短语、只挂在 1–2 个方向）必须加权，方向才分得开。
    """
    df: dict[str, int] = {}
    for tp in _all_topics():
        if tp["slug"] == "unclassified":
            continue
        for k in tp.get("keywords") or []:
            key = _norm(str(k))
            if key:
                df[key] = df.get(key, 0) + 1
    return df


def _kw_weight(kw: str) -> float:
    """关键词权重 = 短语专指度 × 稀有度。泛词（挂在 >4 个方向）几乎不参与打分。"""
    key = _norm(kw)
    df = kw_df().get(key, 1)
    words = max(1, len(str(kw).split()))
    spec = 1.0 + 0.6 * (words - 1)          # 多词短语更专指（llm serving ≫ serving）
    rare = 1.0 if df <= 2 else (0.45 if df <= 4 else 0.2)
    return spec * rare


_SHORT_ASCII_LEN = 3          # ≤3 字符的 ASCII 短词才会"跨词误命中"（如 sei ⊂ databaseindexing）
_ASCII_RE = re.compile(r"[a-z0-9]")


def _strict_on() -> bool:
    """严格匹配开关（F-08，**默认关**）：短 ASCII 关键词必须整词命中。

    默认关的理由（实测，不是保守）：本库 1460 篇标题大量是 `CAPACITY-AWAREINFERENCE`
    这种粘连体，而 `meta.json` 里**没有任何 abstract** —— 分类实际靠标题，旧版"去空白后子串"
    恰恰是这些文档唯一的分类依据。开严格模式会让 139 篇（9.5%）改分类，属于**用户选择**，
    不该由一次 bug 修复偷偷改变。
    """
    import os as _os
    return str(_os.environ.get("ZJNOTE_CLASSIFY_STRICT", "0")).strip().lower() \
        in ("1", "true", "yes", "on")


def _crossed_word(kw_ns: str, text_low: str) -> bool:
    """**短**词是否被夹在更长的 ASCII 词里（F-08 的误判形态：`sei` ⊂ `databaseindexing`）。

    只对 ≤3 字符的 ASCII 词报警：长词（`database`/`optical interconnect`）在粘连标题里
    贴着别的字母是**正常**的（那正是本库标题的常态），把它们也报成误判等于制造噪声。
    """
    if not kw_ns or not text_low or not _ASCII_RE.search(kw_ns) \
            or len(kw_ns) > _SHORT_ASCII_LEN:
        return False
    spaced = re.sub(r"\s+", " ", text_low.lower())
    if re.search(rf"(?<![a-z0-9]){re.escape(kw_ns)}(?![a-z0-9])", spaced):
        return False      # 原文里本来就整词出现过 ⇒ 不是"跨词误命中"
    squeeze = re.sub(r"\s+", "", spaced)
    return re.search(rf"[a-z0-9]{re.escape(kw_ns)}|{re.escape(kw_ns)}[a-z0-9]", squeeze) is not None


def _hits_weighted(text_ns: str, keywords: list[str], *, cap: int = 6,
                   explain: list | None = None, text_low: str = "", where: str = "",
                   strict: bool | None = None) -> float:
    """命中得分（加权，非计数）：只取**权重最高**的 cap 个命中，避免长词表堆分。

    `explain`（F-08）：传入一个 list 时，把命中明细（关键词 / 层 / 是否跨词）追加进去，
    供 `classify(explain=True)` 与入库诊断使用；**不传则行为与旧实现逐字相同**。
    """
    if not keywords or not text_ns:
        return 0.0
    if strict is None:                 # 允许调用方（classify）算一次传进来，避免每词读一次 env
        strict = _strict_on()
    got: list[float] = []
    detail: list[dict] = []
    for k in keywords:
        if not k:
            continue
        kn = _norm(k)
        if not kn or kn not in text_ns:
            continue
        if strict and _ASCII_RE.search(kn) and len(kn) <= _SHORT_ASCII_LEN:
            spaced = re.sub(r"\s+", " ", text_low.lower())
            if not re.search(rf"(?<![a-z0-9]){re.escape(kn)}(?![a-z0-9])", spaced):
                continue
        got.append(_kw_weight(str(k)))
        if explain is not None:
            detail.append({"kw": str(k), "layer": where,
                           "crossed": (not strict) and _crossed_word(kn, text_low)})
    got.sort(reverse=True)
    if explain is not None and detail:
        detail.sort(key=lambda x: -_kw_weight(x["kw"]))
        explain.extend(detail[:cap])
    return float(sum(got[:cap]))


def _gap_abstain_on() -> bool:
    import os as _os
    return str(_os.environ.get("ZJNOTE_CLASSIFY_GAP", "0")).strip().lower() \
        in ("1", "true", "yes", "on")


def classify(title: str = "", abstract: str = "", *, cats: list[str] | None = None,
             tldr: str = "", has_notes: bool = True, explain: bool = False) -> dict:
    """把一篇文献分到 topic（方向）。`explain=True` 时额外返回命中明细与疑似误判 warnings。

    第四十七轮 F-08：默认参数下返回值与旧版**逐字相同**（S2 快照 1460 篇零差异）；
    `explain`/`warnings` 只在显式要求时计算，不改变任何打分与判定。
    """
    _expl: list[dict] = []
    res = _classify_core(title, abstract, cats=cats, tldr=tldr, has_notes=has_notes,
                         _expl=_expl)
    if not explain:
        return res
    out = dict(res)
    out["explain"] = _expl
    out["strict"] = _strict_on()
    seen: list[str] = []
    for e in _expl:
        if e.get("crossed") and e["kw"] not in seen:
            seen.append(e["kw"])
    out["warnings"] = [f"关键词 {w!r} 疑似跨词误命中（可设 ZJNOTE_CLASSIFY_STRICT=1 启用严格匹配）"
                       for w in seen]
    return out


def _classify_core(title: str = "", abstract: str = "", *, cats: list[str] | None = None,
                   tldr: str = "", has_notes: bool = True,
                   _expl: list | None = None) -> dict:
    """把一篇文献分到 topic（方向），返回 {topic, confidence, candidates, reason}。

    打分：标题关键词命中权 2.0、摘要 1.0、tldr 0.5；arxiv 类目命中 +0.35。
    置信度 = top1 得分 / (top1 + top2 + 0.5) —— 两个方向都像时自然偏低，落"待定"。
    """
    title_low, abstract_low, tldr_low = title or "", abstract or "", tldr or ""
    _strict = _strict_on()
    t = _norm(title)
    a = _norm(abstract)
    tl = _norm(tldr)
    cat_set = {c.lower() for c in (cats or [])}
    # 三级关键词都要参与：方向词最重、一级词次之、门类词兜底。
    # 只打方向词时，"photodetector / VCSEL" 这类**一级学科级**词会全军覆没 → 全落待定。
    field_kw: dict[str, list[str]] = {}
    disc_kw: dict[str, list[str]] = {}
    for d in load().get("disciplines") or []:
        disc_kw[d["slug"]] = [str(k) for k in (d.get("keywords") or [])]
        for f in d.get("fields") or []:
            field_kw[f"{d['slug']}/{f['slug']}"] = [str(k) for k in (f.get("keywords") or [])]
    scored = []
    for tp in _all_topics():
        if tp["slug"] == "unclassified":
            continue
        kws = [str(k) for k in (tp.get("keywords") or [])]
        fkw = field_kw.get(f"{tp['discipline']}/{tp['field']}", [])
        dkw = disc_kw.get(tp["discipline"], [])
        # v1.18.0（R17-③）：**加权命中**替代"数个数"。
        # 计数口径下泛词（training/inference/serving/performance）会让 3–4 个方向分数咬死，
        # 置信度全被压到阈值以下（实测 470/1405 篇因此落"方向待定"）。
        # 加权口径：多词短语 ×(1+0.6(n-1))、泛词（挂在 >4 个方向）×0.2，只取前 6 个命中。
        s = (2.0 * _hits_weighted(t, kws, explain=_expl, text_low=title_low, where="title", strict=_strict)
             + 1.0 * _hits_weighted(a, kws, explain=_expl, text_low=abstract_low, where="abstract", strict=_strict)
             + 0.5 * _hits_weighted(tl, kws, cap=3, explain=_expl, text_low=tldr_low, where="tldr", strict=_strict)
             + 0.8 * _hits_weighted(t, fkw, cap=3, explain=_expl, text_low=title_low, where="title.field", strict=_strict)
             + 0.4 * _hits_weighted(a, fkw, cap=3, explain=_expl, text_low=abstract_low, where="abstract.field", strict=_strict)
             + 0.3 * _hits_weighted(t, dkw, cap=2, explain=_expl, text_low=title_low, where="title.disc", strict=_strict)
             + 0.15 * _hits_weighted(a, dkw, cap=2, explain=_expl, text_low=abstract_low, where="abstract.disc", strict=_strict))
        cats_t = {str(c).lower() for c in (tp.get("arxiv_cats") or [])}
        if cats_t & cat_set:
            s += 0.35
        if s > 0:
            scored.append((s, tp))
    scored.sort(key=lambda x: -x[0])
    threshold = float(load().get("low_confidence_threshold") or 0.55)
    if not scored:
        # 注意必须带 status：下游（导入流水线 / W19 门禁）按 status 判断，缺了就当成"已分类"
        return {"topic": None, "discipline": None, "field": None,
                "status": "unclassified", "confidence": 0.0, "candidates": [],
                "reason": "标题/摘要里没有任何门类关键词"}
    top = scored[0][0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    # 置信度：分母 0.3（而不是 0.5）——只有"独一份命中"时不该被压到 0.5 以下；
    # 两个方向都像（second 接近 top）时自然掉到 0.4 以下 → 落"待定"，这才是要拦的情况。
    conf = round(top / (top + second + 0.3), 3)
    cands = [{"topic": tp["slug"], "name": tp.get("name"), "score": round(s, 3)}
             for s, tp in scored[:3]]
    # v1.18.0（R17-③）：**并列方向**（multi-label）。
    # 为什么需要：本库大量系统类论文天然横跨 2 个方向（MoE × 集合通信 × 内核），
    # 实测"次名/首名"比分的中位数是 **0.89**——强行单选等于编造一个"唯一答案"。
    # 规则：与首名相差 ≤15% 的方向一并记录（最多 3 个），首位仍是主方向。
    # 这样"是否已被归入某个方向"可以诚实统计，同时不假装方向唯一。
    near = [tp for sc, tp in scored if sc >= 0.85 * top][:3]
    topics = [tp["slug"] for tp in near]
    # v1.41.0（第三十九轮 B27）：**分类只该看"有没有可判别的文本"，不该看"有没有笔记"**。
    # 旧条件里 `not has_notes` 会把 `note="none"` 的导入**一律**打成 unclassified，
    # 哪怕标题 + 摘要完全够分（实测导入 4 篇里有 1 篇仅因默认 `note=none` 先落 unclassified、
    # 再被 `relocate` 搬一次目录 —— 这正是 v1.25 那个"造出第二份"的成因链）。
    # `has_notes` 参数保留（签名兼容），但只作为"信息量"的一个补充来源，不再是硬门槛。
    _has_text = bool(a.strip() or tl.strip() or t.strip())
    if not _has_text:
        # 用户第 4① 条：**真的没有任何可判别文本** → 待定
        return {"topic": None, "topics": [], "discipline": None, "field": None,
                "status": "unclassified", "confidence": conf, "candidates": cands,
                "reason": "缺少标题/摘要/TL;DR，先落待定"}
    # 第四十五轮 P2（D-2）：**绝对分差过小也弃权**（开关默认关）。
    # 只是"相对并列"（≤15%）在 0.5 分对 0.47 分时会把一篇很含糊的论文硬塞给首名；
    # 用户要的是"不确定就别硬分"。绝对分差 <0.05 且两边都有分量 ⇒ pending_topic。
    if _gap_abstain_on() and (top - second) < 0.05 and top >= 1.5 and len(topics) >= 2:
        return {"topic": None, "topics": topics, "discipline": scored[0][1].get("discipline"),
                "field": scored[0][1].get("field"), "status": "pending_topic", "confidence": conf,
                "candidates": cands,
                "reason": f"分差过小（top1-top2={top - second:.3f} < 0.05），不硬分方向"}
    best = scored[0][1]
    if conf < threshold and len(topics) >= 2 and top >= 1.5:
        # v1.18.0（R17-③）：**并列**（multi）——两个以上方向分数咬在一起（差 ≤15%）。
        # 这不是"硬分"：把并列关系如实记下来（topics），主方向取首名，UI 显示"方向 A（并列 B）"。
        # 依据：本库跨系统类论文（MoE×通信×内核）次名/首名比分中位数 0.89，单选必然编造。
        return {"topic": topics[0], "topics": topics, "discipline": best["discipline"],
                "field": best["field"], "status": "multi", "confidence": conf,
                "candidates": cands,
                "reason": f"并列方向 {len(topics)} 个（置信度 {conf:.2f} 但分差 ≤15%）"}
    if conf < threshold:
        # 方向不确定，但**门类/一级**可能已经很清楚 → 给"半分类"（研究方向待定），
        # 既不让用户觉得系统什么都没做，也不硬塞一个方向（用户第 4① 条的原意）。
        if top >= 1.5:
            return {"topic": None, "topics": topics, "discipline": best["discipline"],
                    "field": best["field"], "status": "pending_topic", "confidence": conf,
                    "candidates": cands,
                    "reason": f"方向不确定（{conf:.2f} < {threshold}），先挂到"
                              f"{best.get('field_name') or best['field']}"}
        return {"topic": None, "topics": [], "discipline": None, "field": None,
                "status": "unclassified", "confidence": conf, "candidates": cands,
                "reason": f"置信度 {conf:.2f} < {threshold}，先落待定"}
    return {"topic": best["slug"], "topics": topics, "discipline": best["discipline"],
            "field": best["field"], "status": "classified", "confidence": conf,
            "candidates": cands, "reason": "关键词/类目加权打分" + ("（并列方向另记）" if len(topics) > 1 else "")}


def load_topic_cats(topic_slug: str) -> list[str]:
    """方向 → arxiv 类目（推荐查询式用；无则回退一级/门类）。"""
    for t in _all_topics():
        if t["slug"] == topic_slug:
            cats = list(t.get("arxiv_cats") or [])
            if cats:
                return cats
            node = path_of(topic_slug) or {}
            return load_field_cats(f"{node.get('discipline')}/{node.get('field')}")
    return []


def load_field_cats(field_key: str) -> list[str]:
    """一级（`discipline/field`）→ arxiv 类目（汇总其下方向）。"""
    disc, _, field = (field_key or "").partition("/")
    out: list[str] = []
    for d in load().get("disciplines") or []:
        if d["slug"] != disc:
            continue
        for f in d.get("fields") or []:
            if f["slug"] != field:
                continue
            out += list(f.get("arxiv_cats") or [])
            for t in f.get("topics") or []:
                out += list(t.get("arxiv_cats") or [])
    return sorted(set(out))


def load_discipline_cats(discipline_slug: str) -> list[str]:
    """门类 → arxiv 类目（汇总其下所有一级/方向）。"""
    out: list[str] = []
    for d in load().get("disciplines") or []:
        if d["slug"] != discipline_slug:
            continue
        for f in d.get("fields") or []:
            out += list(f.get("arxiv_cats") or [])
            for t in f.get("topics") or []:
                out += list(t.get("arxiv_cats") or [])
    return sorted(set(out))


# ── v1.53.8：标准映射只读 helper（只读 taxonomy.yaml；不参与/不改变 classify）────

STANDARD_DISCLAIMER = "近似映射、非官方认定（approximate mapping, not an official attribution）"


def standards() -> list[dict]:
    """顶层 `standards` 声明（GB/T 13745-2009、教育部 2022、arXiv、ACM CCS 2012、ISCED-F、Frascati 2015）。"""
    return [dict(x) for x in (load().get("standards") or [])]


def standard(standard_id: str) -> dict | None:
    """按 id 取一条标准声明；不存在返回 None。"""
    for s in standards():
        if s.get("id") == standard_id:
            return s
    return None


def mapping_policy() -> dict:
    """顶层 `mapping_policy`（disclaimer/source/mapping_kind/topic_inherit/strengths）。"""
    return dict(load().get("mapping_policy") or {})


def _resolve_node(slug: str):
    """slug → (level, node, discipline, field)。支持 discipline / field / `disc/field` / topic。"""
    d = load()
    for dc in d.get("disciplines") or []:
        if dc.get("slug") == slug:
            return "discipline", dc, None, None
    if "/" in slug:
        ds, _, fs = slug.partition("/")
        for dc in d.get("disciplines") or []:
            if dc.get("slug") != ds:
                continue
            for f in dc.get("fields") or []:
                if f.get("slug") == fs:
                    return "field", f, dc, None
    for dc in d.get("disciplines") or []:
        for f in dc.get("fields") or []:
            if f.get("slug") == slug:
                return "field", f, dc, None
            for t in f.get("topics") or []:
                if t.get("slug") == slug:
                    return "topic", t, dc, f
    return None


def standard_codes(slug: str) -> dict | None:
    """按 slug 取标准映射（只读；不改变分类）。

    支持：discipline slug、field slug、`discipline/field`、topic slug。
    - topic 不单独写 `standard_codes`，继承所属 field（`mapping_policy.topic_inherit=field`）；
    - 返回 `{level, slug, path, standard_codes, mapping, inherited_from, disclaimer[, topic_arxiv]}`；
    - `unclassified` / `general/pending` 等的 `standard_codes` 为空、`mapping.strength=none`；
    - 未知 slug → None。
    """
    got = _resolve_node(slug)
    if got is None:
        return None
    level, node, dc, f = got
    pol = mapping_policy()
    if level == "discipline":
        path = str(node.get("slug"))
        codes = copy.deepcopy(node.get("standard_codes") or {})
        mapping = copy.deepcopy(node.get("mapping") or {})
        inherited = None
    elif level == "field":
        path = f"{dc.get('slug')}/{node.get('slug')}"
        codes = copy.deepcopy(node.get("standard_codes") or {})
        mapping = copy.deepcopy(node.get("mapping") or {})
        inherited = None
    else:
        path = f"{dc.get('slug')}/{f.get('slug')}/{node.get('slug')}"
        codes = copy.deepcopy(f.get("standard_codes") or {})
        mapping = copy.deepcopy(f.get("mapping") or {})
        inherited = f"{dc.get('slug')}/{f.get('slug')}"
        mapping["inherited_from"] = inherited
        mapping["topic_inherit"] = True
    out = {"level": level, "slug": node.get("slug"), "path": path,
           "standard_codes": codes, "mapping": mapping,
           "inherited_from": inherited,
           "disclaimer": pol.get("disclaimer") or STANDARD_DISCLAIMER}
    if level == "topic":
        out["topic_arxiv"] = list(node.get("arxiv_cats") or [])
    return out


def mapping_report() -> dict:
    """映射覆盖报告（只读；供 audit / 文档 / 测试使用）。

    返回 disciplines/fields/topics 的覆盖计数、strength 分布、缺失项、标准清单；
    不判定对错（合法性校验在 `scripts/taxonomy_audit.py`）。
    """
    d = load()
    stds = standards()
    pol = mapping_policy()
    strengths: dict[str, int] = {}
    disc_total = disc_mapped = 0
    disc_missing: list[str] = []
    field_total = field_mapped = 0
    field_missing: list[str] = []
    acm_covered = 0
    topic_total = topic_inherited = topic_exempt = 0
    for dc in d.get("disciplines") or []:
        disc_total += 1
        st = str((dc.get("mapping") or {}).get("strength") or "none")
        strengths[st] = strengths.get(st, 0) + 1
        codes = dc.get("standard_codes") or {}
        if st == "none" or not (codes.get("gbt13745") or []):
            if st != "none":
                disc_missing.append(str(dc.get("slug")))
            else:
                disc_exempt = True
        else:
            disc_mapped += 1
        for f in dc.get("fields") or []:
            field_total += 1
            fst = str((f.get("mapping") or {}).get("strength") or "none")
            strengths[fst] = strengths.get(fst, 0) + 1
            fcodes = f.get("standard_codes") or {}
            if fst == "none":
                pass
            elif not (fcodes.get("gbt13745") or []) or not (fcodes.get("moe2022") or []) \
                    or not ((fcodes.get("arxiv") or {}).get("primary") or []):
                field_missing.append(f"{dc.get('slug')}/{f.get('slug')}")
            else:
                field_mapped += 1
            if fcodes.get("acm_ccs2012"):
                acm_covered += 1
            for t in f.get("topics") or []:
                topic_total += 1
                if str(t.get("slug")) == "unclassified" or fst == "none":
                    topic_exempt += 1
                else:
                    topic_inherited += 1
    return {
        "standards": [str(x.get("id")) for x in stds],
        "standard_count": len(stds),
        "disclaimer": pol.get("disclaimer") or STANDARD_DISCLAIMER,
        "policy": {k: v for k, v in pol.items() if k != "disclaimer"},
        "disciplines": {"total": disc_total, "mapped": disc_mapped,
                        "exempt": disc_total - disc_mapped, "missing": disc_missing},
        "fields": {"total": field_total, "mapped": field_mapped,
                   "exempt": field_total - field_mapped, "missing": field_missing,
                   "acm_covered": acm_covered, "acm_na": field_total - acm_covered},
        "topics": {"total": topic_total, "inherited": topic_inherited,
                   "exempt": topic_exempt},
        "strengths": strengths,
    }


def pending_report(conn, *, limit: int = 40) -> dict:
    """**待定方向的论文按"已挂门类/一级"汇总**（第四十五轮 P2 · 新方向提案的前置）。

    用户报告里最刺眼的一句是"自动分类（被系统内已有领域桎梏）"。弃权（`pending_topic`）
    解决了"不硬塞"，但弃权本身不告诉人**该补哪个方向**。这个函数把待定论文按
    `doc_tax` 里已经挂上的 field 分组，并把标题片段一起列出来 —— 人一眼就能看出
    "这 18 篇都挂在 electrical/machines 且都讲 XX，该加一个 XX 方向"。

    不做自动写树的"魔法"：**提案交给人确认**（写 YAML 是不可逆动作，必须有确认）。
    返回 `{total_pending, groups: [{field, n, topics, samples}]}`。
    """
    rows = []
    try:
        rows = conn.execute(
            "SELECT d.doc_id, d.title, t.field, t.topic, t.status"
            " FROM doc_tax t JOIN documents d ON d.doc_id = t.doc_id"
            " WHERE t.topic IS NULL OR t.status IN ('pending_topic','unclassified')"
        ).fetchall()
    except Exception:
        return {"total_pending": 0, "groups": []}
    groups: dict[str, dict] = {}
    for r in rows:
        field = str((r["field"] if hasattr(r, "keys") else r[2]) or "")
        title = str((r["title"] if hasattr(r, "keys") else r[1]) or "")
        g = groups.setdefault(field or "(未挂门类)", {"field": field or "", "n": 0,
                                                     "topics": [], "samples": []})
        g["n"] += 1
        tk = str((r["topic"] if hasattr(r, "keys") else r[3]) or "")
        if tk and tk not in g["topics"]:
            g["topics"].append(tk)
        if len(g["samples"]) < 5 and title:
            g["samples"].append(title[:90])
    out = sorted(groups.values(), key=lambda x: -x["n"])
    for g in out:
        g["topics"] = g["topics"][:3]
    return {"total_pending": len(rows), "groups": out[:limit]}


def propose_topics(conn, *, min_group: int = 8, limit: int = 10) -> list[dict]:
    """**新方向提案**：待定论文里"同一 field 下 ≥min_group 篇"的组，建议补方向。

    只提案、不写树（写 YAML 必须由人确认）。返回
    `[{field, n, samples, suggestion}]`，`suggestion` 是给人看的短句。
    """
    rep = pending_report(conn)
    out = []
    for g in rep["groups"]:
        if g["n"] < max(2, int(min_group)):
            continue
        out.append({
            "field": g["field"],
            "n": g["n"],
            "samples": g["samples"][:3],
            "suggestion": (f"{g['field'] or '(未挂门类)'} 下有 {g['n']} 篇方向待定，"
                           f"看看是否需要补一个新方向（示例：{g['samples'][0][:40] if g['samples'] else '—'}）"),
        })
        if len(out) >= limit:
            break
    return out
