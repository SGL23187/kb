#!/usr/bin/env python3
"""kb —— 知识沉淀系统（原子笔记 + 自动聚合树 + 有界热点 + 衰减）

## 为什么不采用"四层文档逐级上浮"

线性分层（写记录 → 服务文档 → 系统文档 → 根文档）有三个硬伤：
1. **层是死的**：一个新事实属于哪一层，靠人判断，判断错就永久错位；
2. **上浮靠人**：没人主动 promote，记录就烂在最底层，等于没沉淀；
3. **没有容量概念**：根文档会无限膨胀，"上浮"变成"抄一遍"。

## 现在的模型（M 树式聚合）

    leaves/     原子笔记：一条一件事，只追加，不修改（真相层）
    index.json  确定性索引：全量元数据，供检索用（不供人读）
    tree/       聚合节点：按标签分桶、扇形 ≤5、深度 ≤3，**每次重建，禁止手改**
    HOT.md      有界热点榜：最多 12 条，按分数排序（注意力层）
    cold/       衰减归档：低影响 + 长期未被引用 → 移出视野但仍可检索
    promoted/   已经写进人工文档的原件（保留溯源）

要点：
- **组织是算出来的，不是写出来的**（tree/HOT/index 都由 `build` 重建，可随时丢弃）；
- **人只读两处**：根文档（规则）和 `HOT.md`（当前最该注意的）；
- **写进根文档仍需显式 promote**，但候选来自 HOT，不是靠人记得。

## 命令

    kb.py new   --title ... --key ... --scope ... --impact ... --tags ...   # 新增原子笔记
    kb.py build                                                          # 重建 index/tree/HOT/cold
    kb.py query "挂载" --tag storage                                      # 检索
    kb.py context [--service music]                                       # 给 AI 的上下文包
    kb.py promote --key <键> --to /data/DOC/xxx.md                         # 写进人工文档（唯一改文档的路径）
    kb.py check                                                          # CI：格式/密钥/悬挂引用
    kb.py status                                                         # 概览
"""

import argparse
import datetime as dt
import glob
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys

KB = os.environ.get("KB_ROOT", "/data/Knowledge")
LEAVES = os.path.join(KB, "leaves")
TREE = os.path.join(KB, "tree")
COLD = os.path.join(KB, "cold")
PROMOTED = os.path.join(KB, "promoted")
INDEX = os.path.join(KB, "index.json")
HOT = os.path.join(KB, "HOT.md")
LEDGER = os.path.join(KB, "ledger.json")

SCOPES = ("service", "system", "global")
IMPACTS = ("low", "med", "high")
IMPACT_W = {"low": 1, "med": 2, "high": 3}
FANOUT = 5            # 每个聚合节点最多挂 5 个子项（M/B 树的"页大小"）
MAX_DEPTH = 3
HOT_SIZE = 12
DECAY_DAYS = 120

FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.S)


def now():
    return dt.datetime.now().astimezone()


def ensure():
    for d in (KB, LEAVES, TREE, COLD, PROMOTED):
        os.makedirs(d, exist_ok=True)


def parse(path):
    """解析一条原子笔记。返回 (meta, body, err)"""
    text = open(path, encoding="utf-8").read()
    m = FM.match(text)
    if not m:
        return None, "", "缺少 --- 前置元数据块"
    meta = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip().strip("'\"")
    body = m.group(2).strip()
    for k in ("id", "title", "date", "scope", "impact", "key", "tags"):
        if not meta.get(k):
            return None, body, "缺 %s" % k
    if meta["scope"] not in SCOPES:
        return None, body, "scope 非法"
    if meta["impact"] not in IMPACTS:
        return None, body, "impact 非法"
    try:
        dt.datetime.fromisoformat(meta["date"])
    except ValueError:
        return None, body, "date 非 ISO"
    if len(body) < 30:
        return None, body, "正文太短"
    meta["tag_list"] = [t.strip() for t in meta["tags"].strip("[]").split(",") if t.strip()]
    meta.setdefault("artifact", "")
    meta.setdefault("fingerprint", "")
    return meta, body, None


def load_leaves():
    out = []
    for p in sorted(glob.glob(os.path.join(LEAVES, "*.md"))):
        meta, body, err = parse(p)
        if meta:
            out.append({"path": p, "file": os.path.basename(p), "meta": meta, "body": body})
    return out


def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)



# ── 工件指纹（对应 AOCI 的"条目绑定对象 + 变化检测"）─────────────────────
REPO_ROOT = os.environ.get("KB_REPO", "")


def fingerprint_of(path):
    """返回文件 sha1 前 16 位；读不到返回 'unknown'。

    注意：仓库相对路径的工件在 NAS 上没有对应文件，resolve_artifact 会返回 None，
    这里必须先判空——否则 open(None) 抛 TypeError（不是 OSError），stamp 直接崩
    （2026-11-30 实际踩到）。
    """
    if not path:
        return "unknown"
    try:
        h = hashlib.sha1()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return "unknown"


def resolve_artifact(rel):
    """工件路径：绝对路径直接看；相对路径拼 KB_REPO（仓库根）。

    相对路径 + 没有 KB_REPO（例如在 NAS 上跑）→ 返回 None，
    表示"这台机器看不到工件"，判定为 unverifiable，而不是 missing。
    否则 NAS 上会把自己验证不了的仓库文件误报成"工件缺失"。
    """
    if not rel:
        return None
    if os.path.isabs(rel):
        return rel
    if REPO_ROOT:
        return os.path.join(REPO_ROOT, rel)
    return None


def stale_state(meta):
    """返回 (state, detail)：ok / stale / missing / unverifiable / unbound"""
    art = meta.get("artifact", "").strip()
    if not art:
        return "unbound", ""
    path = resolve_artifact(art)
    if path is None:
        return "unverifiable", "(本机看不到仓库文件)"
    if not os.path.exists(path):
        return "missing", path
    want = meta.get("fingerprint", "").strip()
    if not want or want == "unknown":
        return "unverifiable", path
    cur = fingerprint_of(path)
    if cur == "unknown":
        return "unverifiable", path
    return ("ok" if cur == want else "stale"), ("%s → %s" % (want, cur) if cur != want else "")

# ── new ─────────────────────────────────────────────────────────────────
def cmd_new(a):
    ensure()
    ts = now()
    lid = a.id or ("k-" + hashlib.sha1(
        (a.title + ts.isoformat()).encode()).hexdigest()[:8])
    # slug 保留 CJK：旧版先 encode("ascii","ignore") 把非 ASCII 全丢掉，
    # 全中文 title 的 slug 一律为空 → 文件名退化成 YYYYmmddTHHMMSS-note.md
    slug = re.sub(r"[^\w]+", "-", a.title, flags=re.UNICODE)[:40].strip("-") or "note"
    path = os.path.join(LEAVES, "%s-%s.md" % (ts.strftime("%Y%m%dT%H%M%S"), slug))
    if os.path.exists(path):
        sys.exit("已存在：%s" % path)
    art = a.artifact or ""
    fp = fingerprint_of(resolve_artifact(art)) if art else ""
    meta = ["---",
            "id: %s" % lid,
            "title: %s" % a.title,
            "date: %s" % ts.isoformat(timespec="seconds"),
            "scope: %s" % (a.scope or "service"),
            "impact: %s" % (a.impact or "med"),
            "key: %s" % (a.key or "one-off"),
            "tags: [%s]" % (a.tags or ""),
            "artifact: %s" % art,
            "fingerprint: %s" % fp,
            "---", ""]
    # 正文来源：None=默认模板；"-"=stdin；"@path"=读文件；其它=字面值
    if a.body == "-":
        a.body = sys.stdin.read()
    elif isinstance(a.body, str) and a.body.startswith("@"):
        try:
            a.body = io.open(a.body[1:], encoding="utf-8").read()
        except OSError as e:
            sys.stderr.write("kb: 读不到正文文件: %s\n" % e)
            return 2
    if a.body is not None and len(a.body.strip()) < 30:
        sys.stderr.write(
            "kb: 正文太短（%d 字符，< 30）——这样的笔记会被 parse 丢弃，故不写入。\n"
            % len(a.body.strip()))
        sys.stderr.write("    用 --body 给一段真正的结论，或不传 --body 用默认模板。\n")
        return 2
    body = a.body or (
        "## 动机与适用\n\n（为什么要记；原来会重复什么问题/代价；什么情况下应该查或复用。）\n\n"
        "## 如何读懂与动手\n\n（从哪些入口、源码或观测查清；实际改了什么、验证了什么；日期、环境、输入与结果。）\n\n"
        "## 机制与边界\n\n（Why → Need → Mechanism：为什么需要、要守住什么、现在怎样工作；哪些尚未验证。）\n\n"
        "## 取舍与未采用方案\n\n（比较过什么、为何不用；未试过的候选与真实验证失败分开写。）\n")
    with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(meta) + body + "\n")
    print(path)
    return 0


# ── build：索引 + 聚合树 + 热点 + 衰减 ──────────────────────────────────
def score_leaf(leaf, key_counts, cites, hits=None):
    m = leaf["meta"]
    s = IMPACT_W[m["impact"]] * 3
    if m["scope"] == "global":
        s += 3
    elif m["scope"] == "system":
        s += 2
    s += 2 * min(key_counts.get(m["key"], 1) - 1, 3)      # 复发加成，封顶
    s += min(cites.get(m["id"], 0), 3)                     # 被文档引用
    s += min((hits or {}).get(m["key"], 0), 3)             # 检索命中加成（usage 表为空时恒 0）
    try:
        age = (now() - dt.datetime.fromisoformat(m["date"])).days
        s += max(0, 3 - age // 30)                          # 新鲜度（最多 +3）
    except Exception:                                      # noqa: BLE001
        pass
    return s


def cmd_build(a):
    ensure()
    leaves = load_leaves()
    key_counts, cites = {}, {}
    led = load_json(LEDGER, {})
    for lf in leaves:
        key_counts[lf["meta"]["key"]] = key_counts.get(lf["meta"]["key"], 0) + 1
    for k, v in led.items():
        for item in v if isinstance(v, list) else []:
            if isinstance(item, dict):
                cites[item.get("id", "")] = cites.get(item.get("id", ""), 0) + 1
    hits = usage_hits_map()

    for lf in leaves:
        lf["score"] = score_leaf(lf, key_counts, cites, hits)
        st, detail = stale_state(lf["meta"])
        lf["stale"] = st
        lf["stale_detail"] = detail

    # 索引
    idx = {"built": now().isoformat(timespec="seconds"),
           "leaves": [{"file": l["file"], "score": l["score"], "stale": l["stale"],
                       **l["meta"]} for l in leaves]}
    save_json(INDEX, idx)

    # 聚合树（自适应深度：域 → 簇 → 键 → 月 → 影响，直到节点 ≤ page_capacity）
    cfg_ctx = load_context_cfg()
    for lf in leaves:
        lf["recur"] = key_counts.get(lf["meta"]["key"], 1)

    # 压深重构：只在某层读取预算被撑满时才发生——把大节点继续往下拆
    packed = prepare_leaves()
    restructured = []
    thresh = float(cfg_ctx.get("restructure_at") or 0.95)
    # 淘汰优先于拆页：预算满时先摘掉「引用次数最少」的索引行，
    # 页容量保持不动（拆页会让索引越来越碎）。叶子文件不受影响。
    protect = int(cfg_ctx.get("index_evict_protect_builds") or 3)
    for _attempt in range(8):
        _t, _stats, _roots = render_pack_v2(packed, cfg_ctx)
        full = [(n, u, c) for n, u, c in _stats if c and u >= c * thresh]
        if not full:
            break
        if os.environ.get("KB_DEBUG_EVICT"):
            print("[evict] attempt=%d leaves=%d state_builds=%s" % (_attempt, len(leaves), _EVICT_STATE.get("builds")))
        killed = evict_least_used_leaves(leaves, protect_builds=protect)
        if os.environ.get("KB_DEBUG_EVICT"):
            print("[evict] killed=%d state=%s" % (killed, {k: (len(v) if isinstance(v, (dict, list)) else v) for k, v in _EVICT_STATE.items()}))
        if killed > 0:
            restructured.append("预算满 → 摘掉 %d 条低引用索引行（叶子保留）" % killed)
            continue
        pc = int(cfg_ctx.get("page_capacity") or 12)
        if pc <= 4:
            break
        name, used, cap = full[0]
        cfg_ctx["page_capacity"] = max(4, pc // 2)
        cfg_ctx["max_depth"] = max(int(cfg_ctx.get("max_depth") or 8), 9)
        restructured.append("页容量 %d→%d（%s 用量 %d/%d tok，淘汰到底仍满 → 往深里拆）"
                            % (pc, cfg_ctx["page_capacity"], name, used, cap))
    for item in restructured:
        print("restructure: " + item)
    save_json(os.path.join(KB, ".tree-state.json"), {
        "page_capacity": int(cfg_ctx.get("page_capacity") or 12),
        "max_depth": int(cfg_ctx.get("max_depth") or 8),
        "restructured": restructured,
        "leaves": len(leaves),
        "index_born": _EVICT_STATE.get("born") or {},
        "index_evicted": _EVICT_STATE.get("evicted") or [],
        "index_builds": int(_EVICT_STATE.get("build") or _EVICT_STATE.get("builds") or 0),
        "built": now().isoformat(timespec="seconds")})

    forest = build_trees(leaves, cfg_ctx)
    nodes = build_tree_v3(forest)

    # 衰减：低影响 + 老 + 没被引用
    decayed = 0
    for lf in list(leaves):
        m = lf["meta"]
        if m["impact"] != "low":
            continue
        try:
            age = (now() - dt.datetime.fromisoformat(m["date"])).days
        except Exception:                                   # noqa: BLE001
            continue
        if age > DECAY_DAYS and not cites.get(m["id"]):
            shutil.move(lf["path"], os.path.join(COLD, lf["file"]))
            leaves.remove(lf)
            decayed += 1

    # 热点榜（有界）
    hot = sorted(leaves, key=lambda x: -x["score"])[:HOT_SIZE]
    lines = ["# HOT —— 当前最该注意的 %d 条" % len(hot), "",
             "> 自动生成（`kb.py build`），按分数排序；分数 = 影响×3 + 范围 + 复发 + 被引用 + 新鲜度。",
             "> 只读这里就够；要细节用 `kb.py query <词>`。", "",
             "| # | 分 | 状态 | 影响 | 范围 | 标题 | 键 | 复发 | 文件 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for n, lf in enumerate(hot, 1):
        m = lf["meta"]
        badge = {"ok": "✓", "stale": "⚠ 待复核", "missing": "✗ 工件缺失",
                 "unverifiable": "? 未校验", "unbound": "—"}[lf["stale"]]
        lines.append("| %d | %d | %s | %s | %s | %s | %s | %d | `%s` |" % (
            n, lf["score"], badge, m["impact"], m["scope"], m["title"], m["key"],
            key_counts.get(m["key"], 1), lf["file"]))
    lines += ["", "## 聚合树（%d 个节点，扇形 %d）" % (len(nodes), FANOUT), ""]
    for nd in sorted(nodes, key=lambda x: -x["count"])[:20]:
        rel = os.path.relpath(nd["path"], KB)
        lines.append("- `%s`（%d 条，深度 %d）" % (rel, nd["count"], nd["depth"]))
    lines += ["", "## 已被写进文档的键（不再重复提醒）", ""]
    if led:
        for k, v in sorted(led.items()):
            lines.append("- `%s` → %s" % (k, v if isinstance(v, str) else ", ".join(
                d.get("doc", str(d)) if isinstance(d, dict) else str(d) for d in v)))
    else:
        lines.append("- （无）")
    open(HOT, "w", encoding="utf-8").write("\n".join(lines) + "\n")

    print("leaves=%d  节点=%d  热点=%d  衰减=%d  → %s"
          % (len(leaves), len(nodes), len(hot), decayed, HOT))

    # 上下文包（按配置的读取层数，逐层加深）随 build 一起刷新
    if cfg_ctx.get("enabled") and cfg_ctx.get("autobuild"):
        pack_text, stats, _roots = render_pack_v2(prepare_leaves(index_visible_only=True), cfg_ctx)
        out = cfg_ctx.get("output") or "CONTEXT.md"
        out_path = out if os.path.isabs(out) else os.path.join(KB, out)
        if not os.path.isdir(os.path.dirname(out_path) or "."):
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with io.open(out_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(pack_text + "\n")
        print("context  : %s（%s）" % (out_path, " · ".join(
            "%s %d/%d" % (n, u, c) for n, u, c in stats)))

    # 自动注入切片（DSH agent-instructions）：独立于 CONTEXT.md，体积双重硬顶
    got = cmd_build_autoload(prepare_leaves(index_visible_only=True), cfg_ctx)
    if got:
        path, text, acfg = got
        print("autoload : %s（R1..R%d · %d tok / 上限 %d · %d 字节 / 上限 %d · 末行: %s）" % (
            path, acfg["layers"], est_tokens(text), acfg["max_tokens"],
            len(text.encode("utf-8")), acfg["max_bytes"],
            (text.rstrip("\n").split("\n")[-1])[:36]))
    return 0


# ── 混合检索后端（SQLite 倒排 + BM25 + 向量位 + pageRank + RRF）──────────
# 约定：Markdown 是真相，kb.sqlite 是可丢弃索引；删了 `kb reindex --full` 重建。
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    import kb_index
except Exception as _e:                               # 见 kb_cluster 同款注释：可选层一律兜住
    kb_index = None
    _kb_index_err = repr(_e)
else:
    _kb_index_err = ""
try:
    import kb_cluster                                 # 可选语义聚类层（域内 embedding 分簇）
except Exception as _e:          # 不能只 catch ImportError：模块级 NameError/SyntaxError 都会漏
    kb_cluster = None
    _kb_cluster_err = repr(_e)
else:
    _kb_cluster_err = ""
INDEX_DIR = os.path.join(KB, ".index")
SQLITE = kb_index.db_path(KB) if kb_index else os.path.join(INDEX_DIR, "kb.sqlite")

# 引用抽取：正文里出现的 key 字符串（rule-xxx / kb-xxx）或 [[key]]
KEY_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+")
WIKI_REF = re.compile(r"\[\[([^\]\n]+)\]\]")


def leaf_body_sha(body):
    return hashlib.sha1(body.encode("utf-8")).hexdigest()


def extract_refs(body, known, self_key=""):
    """从正文抽被引用的 key：[[key]] 优先，其次是形如 rule-xxx 的裸字符串。"""
    out = []
    for m in WIKI_REF.finditer(body or ""):
        k = m.group(1).strip()
        if k and k != self_key:
            out.append(k)
    for m in KEY_TOKEN.finditer(body or ""):
        k = m.group(0)
        if k in known and k != self_key:
            out.append(k)
    seen, uniq = set(), []
    for k in out:
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    return uniq


def index_notes(leaves, cfg, full=False, dry_run=False):
    """全量/增量写 sqlite。返回统计 dict；dry_run 只算不写。

    增量判据是 document_id（key@文件名）+ body_sha：同一 key 可能有多条叶子
    （复发性笔记），只按 key 比对会让它们互相覆盖，每次 reindex 都报 changed=1。
    """
    if kb_index is None:
        return {"notes": 0, "changed": 0, "deleted": 0, "edges": 0, "error": "kb_index 缺失"}
    con = kb_index.connect(KB, create=not dry_run)
    existing = kb_index.existing_docs(con) if con is not None else {}
    cur = {}
    for lf in leaves:
        cur[kb_index.doc_id(lf["meta"]["key"], lf["path"])] = leaf_body_sha(lf["body"])
    if dry_run:
        if con is not None:
            con.close()
        changed = [d for d, v in cur.items() if full or existing.get(d) != v]
        deleted = [d for d in existing if d not in cur]
        known = {lf["meta"]["key"] for lf in leaves}
        cur_edges = sum(1 + len(extract_refs(lf["body"], known, lf["meta"]["key"]))
                        for lf in leaves)
        return {"notes": len(cur), "changed": len(changed), "deleted": len(deleted),
                "edges": cur_edges, "dry_run": True}

    fts_ok = kb_index.ensure_schema(con)
    fts_mode = "fts5" if fts_ok else "python"
    if not fts_ok:
        kb_index.ensure_py_error(con)
        sys.stderr.write("kb: 本机 sqlite 未编译 FTS5 → 退化为纯 Python 倒排 + BM25\n")
    if full:
        # 全量重建：先清空，避免历史孤儿行（写入/删除口径不一致留下的）被继承下来
        kb_index.purge_fts(con, fts_mode)
    known = {lf["meta"]["key"] for lf in leaves}
    changed = 0
    tree_of = {}
    for lf in leaves:
        m = lf["meta"]
        key = m["key"]
        did = kb_index.doc_id(key, lf["path"])
        sha = cur[did]
        tree_of[key] = classify_leaf(lf, cfg)
        if not full and existing.get(did) == sha:
            continue
        rec = {"key": key, "title": m["title"], "path": lf["path"],
               "tags": m["tags"], "scope": m["scope"], "impact": m["impact"],
               "note_date": m["date"], "tree": tree_of[key],
               "body_sha": sha, "body": lf["body"], "tree_path": "",
               "document_id": did}
        kb_index.upsert_note(con, rec, fts_mode)
        changed += 1
    kb_index.set_notes_tree(con, tree_of)
    deleted = 0
    for did in list(existing):
        if did not in cur:
            key, _, base = did.partition("@")
            kb_index.delete_note(con, key, fts_mode, path=base)
            deleted += 1
    # 兜底清扫：notes 里已经没有的 document_id，FTS/倒排里也不许留
    kb_index.sweep_orphans(con, fts_mode)

    # 引用边：文档级（给 kb check 用）+ 键级（给 pageRank 用）
    edges = []
    for lf in leaves:
        self_key = lf["meta"]["key"]
        edges.append((self_key, lf["file"], "leaf"))
        for dst in extract_refs(lf["body"], known, self_key):
            edges.append((self_key, dst, "key"))
    kb_index.replace_edges(con, edges)

    # 树结构快照（只读旁路数据，不参与任何计算）
    try:
        packed = prepare_leaves()
        rows = []

        def walk(node, kind):
            rows.append((node["path"], node["path"].rsplit("/", 1)[-1], kind, node["count"]))
            for kid in node["children"]:
                walk(kid, kind)
        for tname, roots in build_trees(packed, cfg).items():
            for r in roots:
                walk(r, tname)
        kb_index.replace_tree(con, rows)
    except Exception:                                  # noqa: BLE001
        pass
    con.commit()
    con.close()
    return {"notes": len(cur), "changed": changed, "deleted": deleted,
            "edges": len(edges), "fts": fts_mode}


def cmd_reindex(a):
    cfg = load_context_cfg()
    leaves = load_leaves()
    st = index_notes(leaves, cfg, full=bool(getattr(a, "full", False)),
                     dry_run=bool(getattr(a, "dry_run", False)))
    if st.get("error"):
        sys.stderr.write("kb: %s\n" % st["error"])
        return 2
    tag = "（dry-run，未写盘）" if st.get("dry_run") else ""
    print("notes=%d changed=%d deleted=%d edges=%d%s"
          % (st["notes"], st["changed"], st["deleted"], st["edges"], tag))
    if not st.get("dry_run"):
        print("index=%s  fts=%s" % (SQLITE, st.get("fts")))
    return 0


_EVICT_STATE = {}


def evict_least_used_leaves(leaves, protect_builds=3, ratio=0.15):
    """预算满时的索引裁剪：按 usage.hits 升序摘掉索引行，叶子文件原地保留。

    返回被摘掉的条数（0 表示无可摘）。规则：
      1. 只摘 hits=0 且已存活 >= protect_builds 次构建的（新知识有保护期）；
      2. 单轮最多摘 ceil(ratio * N) 条，避免一次塌掉；
      3. 被摘的叶子打上 _index_evicted，下次 kb query 命中即复位（见 query 路径）。
    """
    if not leaves:
        return 0
    hits = usage_hits_map() or {}
    import math as _m
    st = _EVICT_STATE
    if not st.get("_loaded"):
        _s = load_json(os.path.join(KB, ".tree-state.json"), {}) or {}
        st["born"] = dict(_s.get("index_born") or {})
        st["evicted"] = list(_s.get("index_evicted") or [])
        st["builds"] = int(_s.get("index_builds") or 0)
        st["_loaded"] = True
        st["build"] = int(st["builds"]) + 1      # 本次构建的编号，整轮不变
    born = st["born"]
    evicted = set(st["evicted"])
    built = int(st["build"])

    live = []
    for lf in leaves:
        k = (lf.get("meta") or {}).get("key") or lf.get("key") or ""
        if not k:
            continue
        born.setdefault(k, built)
        if k in evicted:
            continue
        live.append((k, int(hits.get(k, 0)), built - int(born[k])))

    if len(live) <= 1:
        return 0
    cand = sorted(live, key=lambda x: (x[1], -x[2]))
    quota = max(1, int(_m.ceil(len(live) * ratio)))
    killed = 0
    for k, h, age in cand:
        if killed >= quota:
            break
        if h > 0:
            break
        if age < protect_builds:
            continue
        evicted.add(k)
        killed += 1
    st["evicted"] = sorted(evicted)
    return killed


def usage_hits_map():
    """usage 表命中数；表不存在或为空时返回 {}（打分项恒 0，向后兼容）。"""
    if kb_index is None or not os.path.exists(SQLITE):
        return {}
    try:
        con = kb_index.connect(KB)
        hits = kb_index.usage_hits(con)
        con.close()
        return hits
    except sqlite3.Error:
        return {}


def score_leaf_v2(leaf, key_counts, cites, hits):
    """score_leaf + 一项 min(hits,3)；hits 为空时与原公式逐值相同。"""
    return score_leaf(leaf, key_counts, cites) + min(hits.get(leaf["meta"]["key"], 0), 3)


# ── query / context ─────────────────────────────────────────────────────
def query_lexical(a):
    """旧路径（--lexical 降级路径）：窗格字符串包含匹配，输出格式与改动前逐字节一致。"""
    leaves = load_leaves()
    # 多词自动合并；全都没命中时退化成"任一词命中"，免得一个错词就查不到
    if isinstance(getattr(a, "text", None), list):
        a.text = " ".join(a.text)
    q = (a.text or "").strip().lower()
    hits = []
    for lf in leaves:
        hay = " ".join([lf["meta"]["title"], lf["body"], lf["meta"]["tags"], lf["meta"]["key"]]).lower()
        if q and q not in hay:
            continue
        if getattr(a, "tag", None) and a.tag not in lf["meta"]["tag_list"]:
            continue
        hits.append(lf)
    hits.sort(key=lambda x: -IMPACT_W[x["meta"]["impact"]])
    for lf in hits[:a.limit]:
        m = lf["meta"]
        print("[%s/%s] %s\n    %s\n    → %s" % (
            m["impact"], m["scope"], m["title"],
            " ".join(lf["body"].splitlines()[:2])[:160], lf["file"]))
    if not hits:
        print("（没有匹配；试试更短的关键词，或 kb.py build 后看 HOT.md）")
    return 0


def _meta_by_key():
    return {lf["meta"]["key"]: lf for lf in load_leaves()}


def _qtext(a):
    """text 是 nargs='*'，可能是 list；统一成单串（混合路径与旧路径口径一致）。"""
    t = getattr(a, "text", None)
    if isinstance(t, list):
        return " ".join(t)
    return t or ""


def query_hybrid(a):
    """默认路径：BM25(FTS5) + 向量 + pageRank 三路各 top 50 → RRF(k=60)。"""
    if kb_index is None:
        sys.stderr.write("kb: kb_index 后端缺失 → 退回 --lexical 行为\n")
        return query_lexical(a)
    con = kb_index.connect(KB)
    if con is None:
        sys.stderr.write("kb: 索引不存在（%s）→ 先跑 kb reindex\n" % SQLITE)
        return query_lexical(a)
    q = _qtext(a)
    try:
        fts_mode = kb_index.get_meta(con, "fts", "fts5") or "fts5"
        res = kb_index.hybrid_search(con, q, top=max(1, a.limit),
                                     tree=getattr(a, "tree", None) or "all",
                                     fts_mode=fts_mode)
        rows = res["rows"]
        by_key = _meta_by_key()
        if not rows:
            print("（没有匹配；试试更短的关键词，或 kb.py reindex 后重试）")
            return 0
        printed = []
        for r in rows:
            lf = by_key.get(r["key"])
            note = r.get("note")
            title = lf["meta"]["title"] if lf else (note["title"] if note else r["key"])
            impact = lf["meta"]["impact"] if lf else (note["impact"] if note else "?")
            scope = lf["meta"]["scope"] if lf else (note["scope"] if note else "?")
            body = lf["body"] if lf else ""
            path = lf["file"] if lf else (note["path"] if note else "")
            snippet = " ".join(body.splitlines()[:2])[:160]
            print("[%s/%s] %s\n    %s\n    → %s\n    key=%s"
                  % (impact, scope, title, snippet, path, r["key"]))
            if getattr(a, "explain", False):
                def _fmt(v):
                    return "-" if v is None else str(v)
                print("    explain: bm25_rank=%s vec_rank=%s pr_rank=%s rrf_score=%.6f"
                      % (_fmt(r["bm25_rank"]), _fmt(r["vec_rank"]),
                         _fmt(r["pr_rank"]), r["rrf"]))
            printed.append(r["key"])
        if not res["vec_ok"]:
            print("向量未建：跑 kb embed")
        if not res["pr_ok"]:
            print("引用图为空：pageRank 未参与（页面互相引用后自然生效）")
        try:
            kb_index.record_usage(con, printed, kind="query")
        except sqlite3.Error:
            pass
        # 命中即复活：被摘出索引的 key 一旦被 query 取到，从淘汰集合里移除，
        # 下次 kb build 会重新出现在索引里。
        try:
            _revive_hits(printed)
        except Exception:
            pass
        return 0
    finally:
        con.close()


def cmd_query(a):
    if getattr(a, "lexical", False):
        return query_lexical(a)
    return query_hybrid(a)


def cmd_context(a):
    """给 AI 的上下文包：根规则 + HOT 摘要 +（可选）某服务的笔记。"""
    leaves = load_leaves()
    if getattr(a, "whole", False):
        print("# 整份索引（%d 条，按影响与新鲜度排序）" % len(leaves))
        for lf in sorted(leaves, key=lambda x: (-IMPACT_W[x["meta"]["impact"]],
                                                x["meta"]["scope"] != "global",
                                                x["meta"]["date"])):
            m = lf["meta"]
            st, _ = stale_state(m)
            print("\n## [%s/%s]%s %s" % (m["impact"], m["scope"],
                                        " ⚠待复核" if st == "stale" else "", m["title"]))
            if m.get("artifact"):
                print("工件: `%s`" % m["artifact"])
            print(lf["body"][:600])
        return 0
    print("# 根规则（必须先读）")
    _docs = os.environ.get(
        "KB_ROOT_DOCS",
        "/data/README.md（四条铁律）;/data/Agent.md（六条硬约束）")
    for _d in [x.strip() for x in _docs.split(";") if x.strip()]:
        print("- " + _d)
    _extra = os.environ.get("KB_EXTRA_ROOT", "").strip()
    if _extra:
        for _line in [x.strip() for x in _extra.replace(";", "\n").splitlines() if x.strip()]:
            print("- " + _line + "（仓库根规则）")
    print()
    if os.path.exists(HOT):
        print(open(HOT, encoding="utf-8").read().split("## 聚合树")[0].strip())
    if a.service:
        print("\n# %s 相关笔记" % a.service)
        for lf in leaves:
            if lf["meta"].get("scope") == "service" and a.service in lf["meta"]["tags"]:
                print("- %s（%s）→ %s" % (lf["meta"]["title"], lf["meta"]["impact"], lf["file"]))
    return 0


# ── promote（唯一能改人工文档的路径）────────────────────────────────────
# 两种模式：
#   1. 旧路径  --key K --to DOC                   —— 追加一行 bullet 到文末的"沉淀"段
#   2. 区渲染  --block NAME --keys k1,k2 --to DOC —— 把成对标记之间的内容整体替换成 md 段
# 两者默认都不归档 leaves（leaf 留在 leaves/ 继续进树）；只有显式 --archive 才移进 promoted/。
STATUS_MARKER = "## 沉淀（kb.py promote 追加）"


def block_bounds(text, name):
    """返回成对区标记的位置 (begin_start, body_start, body_end, end_end)。

    标记必须成对，且 begin 在 end 之前；缺任一个都返回 None。
    body_start..body_end 是两标记之间的内容区（不含标记本身），
    所以替换后标记原样保留。
    """
    b = "<!-- kb:begin %s -->" % name
    e = "<!-- kb:end %s -->" % name
    i = text.find(b)
    if i < 0:
        return None
    j = text.find(e, i + len(b))
    if j < 0:
        return None
    return i, i + len(b), j, j + len(e)


# 正文标题行：0~3 空格缩进（4+ 空格是代码块缩进，留给 fence/缩进规则），1~6 个 #，后接空格或行尾
HEADING_RE = re.compile(r"^( {0,3})(#{1,6})(?:[ \t]+(.*)|[ \t]*)$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _strip_closing_hashes(text):
    """ATX 标题的收尾 #（`## 事实 ##`）按 CommonMark 去掉。"""
    t = (text or "").strip()
    while t.endswith("#"):
        t = t[:-1]
    return t.strip()


def downgrade_headings(body):
    """把正文里的 markdown 标题行降级成加粗独立行，返回规范化后的正文。

    - fenced block（``` / ~~~）内部一律不动：那是注释、shebang、shell 片段的 # 行。
    - 标题上下各一个空行，保证空行节奏稳定，也就保证了二次 promote 的字节幂等
      （标题行必然被替换成 `**文字**`，第二次进来已不是标题，输出不再变化）。
    - `####` 及更深的标题同样只降成 `**文字**`，不保留层级。
    """
    out = []
    fence = None  # 当前打开的 fence 标记（如 "```" 或 "~~~~"）
    for line in body.splitlines():
        fm = FENCE_RE.match(line)
        if fence is None:
            if fm:
                fence = fm.group(1)
                out.append(line)
                continue
            hm = HEADING_RE.match(line)
            if hm:
                text = _strip_closing_hashes(hm.group(3))
                if text:
                    if out and out[-1].strip():
                        out.append("")
                    out.append("**%s**" % text)
                    out.append("")
                    continue
                # 空标题（只有 #）——原样保留，不留悬挂加粗
            out.append(line)
            continue
        out.append(line)
        if fm:
            mark = fm.group(1)
            # 收尾 fence：同字符、长度不短于开启者、且后面不再有别的内容
            if mark[0] == fence[0] and len(mark) >= len(fence) and \
                    line.strip()[len(mark):].strip() == "":
                fence = None
    while out and not out[-1].strip():   # 去尾部空行，由调用方统一补空行节奏
        out.pop()
    return "\n".join(out)


def collapse_blank_lines(body):
    """连续空行合并成一个；首尾空行去掉。

    幂等的关键：downgrade_headings 给标题补的上下空行会与原有空行叠成 2 连空行，
    原样写进文档后，第二遍 promote 读到的是"加粗行 + 双空行"，输出就变了。
    合并到单空行后，输出到达不动点，连续两次 promote 逐字节相同。
    """
    out = []
    for line in body.splitlines():
        if not line.strip():
            if not out or out[-1] == "":
                continue
            out.append("")
        else:
            out.append(line.rstrip())
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def render_block(leaf, recur):
    """单个 key 的渲染结果；末尾保留一个换行，供段间空行拼接。

    日期取 leaf 的 date，不取当前时间 —— 这是幂等的基础。
    正文里的标题降级成加粗行，避免插进宿主文档的标题树里。
    降级后再合并连续空行：标题检测会带出多余空行，不合并就到不了不动点。
    """
    m = leaf["meta"]
    return "\n".join([
        "#### %s" % m["title"],
        "`%s` · impact=%s · recurrence=%d · %s" % (m["key"], m["impact"], recur, m["date"]),
        "",
        collapse_blank_lines(downgrade_headings(leaf["body"])),
        "",
    ])


def promote_groups(leaves):
    """按 key 分组，并取每组最新一条（date 升序取尾），沿用旧路径的取法。"""
    groups, latest = {}, {}
    for lf in leaves:
        groups.setdefault(lf["meta"]["key"], []).append(lf)
    for k, lst in groups.items():
        lst.sort(key=lambda x: x["meta"]["date"])
        latest[k] = lst[-1]
    return groups, latest


def cmd_promote(a):
    if a.block and a.key:
        sys.stderr.write("kb: --block 与 --key 互斥\n")
        return 2
    if a.block and not a.keys:
        sys.stderr.write("kb: --block 必须同时给 --keys（逗号分隔）\n")
        return 2
    if a.keys and not a.block:
        sys.stderr.write("kb: --keys 只允许配 --block 使用\n")
        return 2
    if a.block:
        return cmd_promote_block(a)
    return cmd_promote_bullet(a)


def cmd_promote_block(a):
    """区标记渲染：替换 begin/end 之间的全部内容，标记自身保留。"""
    doc = a.to
    keys = []
    for raw in (a.keys or "").split(","):
        k = raw.strip()
        if k and k not in keys:
            keys.append(k)

    # 复发次数沿用现有口径：同键 leaf 条数（与 prepare_leaves 的 key_counts 一致）
    leaves = load_leaves()
    groups, latest = promote_groups(leaves)
    counts = {k: len(v) for k, v in groups.items()}
    missing = [k for k in keys if k not in latest]

    parts = []
    for k in keys:
        if k in missing:
            parts.append("> 缺笔记：%s\n" % k)
        else:
            parts.append(render_block(latest[k], counts.get(k, 1)))
    section = "\n".join(parts)

    exists = os.path.exists(doc)
    text = open(doc, encoding="utf-8").read() if exists else ""
    bounds = block_bounds(text, a.block) if exists else None
    if bounds is None:
        sys.stderr.write("未找到区标记，请在目标文档合适位置粘贴：\n")
        sys.stderr.write("<!-- kb:begin %s -->\n<!-- kb:end %s -->\n" % (a.block, a.block))
        return 2

    bs, be, es, ee = bounds
    new_text = text[:be] + section + text[es:]
    if a.dry_run:
        sys.stdout.write(section)
        return 0

    with io.open(doc, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(new_text)

    led = load_json(LEDGER, {})
    for k in keys:
        if k in missing:
            continue
        entry = led.setdefault(k, [])
        if isinstance(entry, str):
            entry = led[k] = [entry]
        entry.append({"doc": doc, "id": latest[k]["meta"]["id"],
                      "at": now().isoformat(timespec="seconds")})
    save_json(LEDGER, led)

    moved = 0
    if a.archive:
        for k in keys:
            if k in missing:
                continue
            for lf in groups.get(k, []):
                shutil.move(lf["path"], os.path.join(PROMOTED, lf["file"]))
                moved += 1

    print("已把 %d 个 key（区=%s）渲染进 %s；%s" % (
        len(keys) - len(missing), a.block, doc,
        ("归档 %d 条" % moved) if a.archive else "未归档"))
    if missing:
        print("缺笔记：%s" % ", ".join(missing))
    return 0


def cmd_promote_bullet(a):
    """旧路径：单 key 追加一行 bullet；输出文字与改造前一致。"""
    leaves = [l for l in load_leaves() if l["meta"]["key"] == a.key]
    if not leaves:
        sys.exit("没有 key=%s 的笔记" % a.key)
    leaves.sort(key=lambda x: x["meta"]["date"])
    latest = leaves[-1]
    plain = [ln.strip() for ln in latest["body"].splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    summary = (plain[0] if plain else latest["meta"]["title"])[:140]
    bullet = "- **%s** —— %s（`%s`；同键 %d 条）" % (
        latest["meta"]["title"], summary, os.path.relpath(latest["path"], KB), len(leaves))
    doc = a.to
    text = open(doc, encoding="utf-8").read() if os.path.exists(doc) else ""
    if STATUS_MARKER not in text:
        text = text.rstrip() + "\n\n" + STATUS_MARKER + "\n\n"
    if bullet in text:
        print("已在文档中，跳过")
        return 0
    open(doc, "w", encoding="utf-8").write(text.rstrip() + "\n" + bullet + "\n")
    led = load_json(LEDGER, {})
    entry = led.setdefault(a.key, [])
    if isinstance(entry, str):
        entry = led[a.key] = [entry]
    entry.append({"doc": doc, "id": latest["meta"]["id"], "at": now().isoformat(timespec="seconds")})
    save_json(LEDGER, led)
    if a.archive:
        for lf in leaves:
            shutil.move(lf["path"], os.path.join(PROMOTED, lf["file"]))
        print("已把 %d 条（key=%s）写进 %s，并归档" % (len(leaves), a.key, doc))
    else:
        print("已把 %d 条（key=%s）写进 %s，未归档" % (len(leaves), a.key, doc))
    return 0


# ── check / status ──────────────────────────────────────────────────────
# 检测模式分两类：
#   UNAVOIDABLE —— 有语义前缀的真密钥形状，**任何上下文都不豁免**
#   HEX_ONLY    —— 纯 hex，只可能在"校验值上下文"里被豁免
SECRET_PATTERNS = (r"\b[0-9a-f]{32,}\b", r"token=[A-Za-z0-9]{16,}", r"uin=o\d{6,}",
                   r"cookie:[^\n]{40,}")
# 带前缀的真密钥：sk- / ghp_ / gho_ / AKIA / xoxb- / AIza / Bearer …… 一律不被 hash 上下文放过
PREFIXED_SECRETS = (
    r"\bsk-[A-Za-z0-9_\-]{16,}",          # OpenAI / Anthropic 风格
    r"\bghp_[A-Za-z0-9]{16,}",            # GitHub PAT
    r"\bgho_[A-Za-z0-9]{16,}",            # GitHub OAuth
    r"\bgithub_pat_[A-Za-z0-9_]{16,}",
    r"\bAKIA[0-9A-Z]{16}\b",              # AWS Access Key ID
    r"\bxox[baprs]-[A-Za-z0-9\-]{10,}",   # Slack
    r"\bAIza[0-9A-Za-z_\-]{30,}",         # Google API key
    r"\bglpat-[A-Za-z0-9_\-]{16,}",       # GitLab PAT
)

# 纯 hex 串（32 位以上）：只有这个形状会被上下文豁免；
# sk- / ghp_ / AKIA / token= 这类带前缀的真密钥模式**永不豁免**。
PURE_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")
# 完整性校验的上下文标记：同一行出现任一，就认为该行的 hex 是校验值而不是密钥
HASH_CONTEXT = re.compile(
    r"\b(?:SHA-?256|SHA-?1|SHA-?512|MD5|CRC32|checksum|fingerprint|digest|hash)\b"
    r"|校验值|校验和|安装包校验|完整性校验", re.I)


def _line_has_hash_context(line):
    return bool(HASH_CONTEXT.search(line))


def secret_hit(text):
    """返回命中的原因（None = 干净）。

    规则：
    1. 带前缀的真密钥模式（sk- / ghp_ / AKIA / …）先查，**任何上下文都不豁免**；
    2. 纯 hex 串先看所在行有没有 SHA-256/MD5/checksum/fingerprint 这类标记，
       有就豁免（公开的完整性校验值不该被当成密钥）；
    3. token= / uin= / cookie: 这些有语义前缀的也不豁免。
    """
    for pat in PREFIXED_SECRETS:
        if re.search(pat, text or ""):
            return "疑似密钥（带前缀）→ 放 console/secrets.json"
    stripped = []
    for line in (text or "").splitlines():
        if _line_has_hash_context(line):
            line = PURE_HEX.sub("", line)
        stripped.append(line)
    scan = "\n".join(stripped)
    for pat in SECRET_PATTERNS:
        if re.search(pat, scan, re.I):
            return "疑似密钥 → 放 console/secrets.json"
    return None


def cmd_check(a):
    ensure()
    bad = warn = 0
    for p in sorted(glob.glob(os.path.join(LEAVES, "*.md"))):
        meta, body, err = parse(p)
        name = os.path.basename(p)
        if err:
            print("  ✗ %s：%s" % (name, err))
            bad += 1
            continue
        text = open(p, encoding="utf-8").read()
        hit = secret_hit(text)
        if hit:
            print("  ⚠ %s：%s" % (name, hit))
            warn += 1
    if os.path.exists(INDEX):
        idx = load_json(INDEX, {})
        ids = {l["id"] for l in idx.get("leaves", [])}
        for node in glob.glob(os.path.join(TREE, "**", "*.md"), recursive=True):
            for ref in re.findall(r"`([^`]+\.md)`", open(node, encoding="utf-8").read()):
                if ref not in {os.path.basename(l["file"]) for l in idx.get("leaves", [])}:
                    print("  ⚠ %s 引用了不存在的笔记 %s" % (os.path.relpath(node, KB), ref))
                    warn += 1
        del ids
    stale = 0
    for p in sorted(glob.glob(os.path.join(LEAVES, "*.md"))):
        meta, _body, err = parse(p)
        if err or not meta:
            continue
        st, detail = stale_state(meta)
        if st == "stale":
            print("  ⚠ %s：工件已变，需复核（%s）" % (os.path.basename(p), detail))
            stale += 1
        elif st == "missing":
            print("  ✗ %s：绑定的工件不存在（%s）" % (os.path.basename(p), detail))
            stale += 1
    cfg_ctx = load_context_cfg()
    if cfg_ctx.get("enabled"):
        out = cfg_ctx.get("output") or "CONTEXT.md"
        out_path = out if os.path.isabs(out) else os.path.join(KB, out)
        cap = sum(cfg_ctx["budgets"])
        if not os.path.exists(out_path):
            print("  ⚠ 缺少常驻上下文包 %s（跑 kb build）" % os.path.basename(out_path))
            warn += 1
        else:
            n = est_tokens(open(out_path, encoding="utf-8").read())
            if n > cap:
                print("  ⚠ %s 超出常驻预算：%d > %d tok" % (os.path.basename(out_path), n, cap))
                warn += 1
    print("check: 错误 %d，警告 %d，待复核 %d" % (bad, warn, stale))
    return 1 if bad else 0


def cmd_status(a):
    ensure()
    print("leaves    : %d 条" % len(glob.glob(os.path.join(LEAVES, "*.md"))))
    print("tree      : %d 个节点" % len(glob.glob(os.path.join(TREE, "**", "*.md"), recursive=True)))
    print("cold      : %d 条" % len(glob.glob(os.path.join(COLD, "*.md"))))
    print("promoted  : %d 条" % len(glob.glob(os.path.join(PROMOTED, "*.md"))))
    print("HOT       : %s" % ("存在" if os.path.exists(HOT) else "未生成（跑 kb.py build）"))
    if os.path.exists(INDEX):
        print("index     : 构建于 %s" % load_json(INDEX, {}).get("built", "?"))
    print(optional_layer_status())
    return 0


def optional_layer_status():
    """可选层的降级状态：**不许静默降级** —— 坏了必须在 status/doctor 里看得见。"""
    lines = []
    if kb_index is None:
        lines.append("index     : 已禁用（kb_index 加载失败：%s）→ 跑 kb reindex 之前 query 退回 --lexical"
                     % (_kb_index_err or "未知"))
    elif os.path.exists(SQLITE):
        try:
            con = kb_index.connect(KB)
            n = con.execute("SELECT COUNT(*) AS n FROM notes").fetchone()["n"] if con else 0
            mode = kb_index.get_meta(con, "fts", "fts5") if con else "?"
            con.close()
            lines.append("sqlite    : %d 条 · fts=%s · %s" % (n, mode, SQLITE))
        except Exception as _e:                        # noqa: BLE001
            lines.append("sqlite    : 读不了（%r）→ 跑 kb reindex --full" % _e)
    else:
        lines.append("sqlite    : 未建（跑 kb reindex --full）")
    if kb_cluster is None:
        lines.append("cluster   : 已禁用（kb_cluster 加载失败：%s）→ 树退回启发式分桶"
                     % (_kb_cluster_err or "未安装"))
    else:
        lines.append("cluster   : 已加载")
    return "\n".join(lines)



def cmd_stamp(a):
    """重算并写回指纹（在工件所在机器上跑）。"""
    changed = 0
    for p in sorted(glob.glob(os.path.join(LEAVES, "*.md"))):
        meta, body, err = parse(p)
        if err or not meta:
            continue
        art = meta.get("artifact", "").strip()
        if not art:
            continue
        fp = fingerprint_of(resolve_artifact(art))
        if fp == "unknown":
            print("  ? %s：读不到 %s" % (os.path.basename(p), art))
            continue
        if fp == meta.get("fingerprint", "").strip():
            continue
        text = open(p, encoding="utf-8").read()
        text = re.sub(r"^fingerprint: .*$", "fingerprint: %s" % fp, text, count=1, flags=re.M)
        if "fingerprint:" not in text:
            text = text.replace("\n---\n", "\nfingerprint: %s\n---\n" % fp, 1)
        open(p, "w", encoding="utf-8").write(text)
        print("  ✓ %s → %s" % (os.path.basename(p), fp))
        changed += 1
    print("stamp: 更新 %d 条" % changed)
    return 0


# ── 上下文分层预算：层数可配置、每层 token 上限可配置 ────────────────────
# 读取规则：预算没满就继续往下铺结构（结构深度不设限），满了才停在入口，
# 并在 build 时触发"压深重构"（把大节点拆成更深的小节点）。
PRESETS = {                          # 每层预算，按 R1..Rn 顺序；最后一层给最大
    "lean":     [2000, 8000, 30000],
    "balanced": [3000, 16000, 90000],
    "full":     [4000, 32000, 264000],
}
CONTEXT_DEFAULTS = {
    "enabled": True,
    "preset": "balanced",
    "read_layers": 3,            # 读取层数（可配置；与树的深度无关）
    "max_tokens": 300000,        # 所有读取层之和的硬上限
    "autobuild": True,           # build 时顺带重写 CONTEXT.md
    "output": "CONTEXT.md",      # 常驻上下文包
    "domains": {},               # 可选分类：{"tv": ["tv", "tvos", "android"]}
    "fanout": FANOUT,
    "page_capacity": 12,         # 节点内条目 ≤ 此值即不再往下分（叶子页容量）
    "max_depth": 8,              # 结构深度安全上限（读取不靠它，靠预算）
    "restructure_at": 0.95,      # 某层用量 ≥ 该比例才触发"压深重构"
    "hot_rows": HOT_SIZE,
    "snippet_chars": 48,
    # 两棵树：概念/认知在上，代码/实现垫底
    "split_trees": True,
    "concept_tags": ["概念", "原理", "机制", "认知", "理论", "直觉", "推导", "concept", "theory"],
    "impl_tags": ["实现", "代码", "code", "impl", "api", "patch", "kernel", "cuda", "torch",
                  "脚本", "调试", "debug", "调参", "工程"],
    "default_tree": "concept",   # 没打标签的一律算概念（认知优先于代码）
    "layer_budgets": {},         # 覆盖某层：{"R2": 24000} / {"L2": 24000} / {2: 24000}
    # 自动注入切片：给 DSH agent-instructions 用的体积硬受限小文件（0 = 沿用上面全量预算）
    # path 相对 **项目根**（KB_REPO）解析：DSH 的候选文件只认项目根下的文件名
    # （`join(root, name)`），落到 docs/kb/ 子目录就命中不了注入通道。
    "autoload": {
        "enabled": True,
        "path": "docs/kb/AUTOLOAD.md",
        "layers": 2,
        "max_tokens": 8000,
        "max_bytes": 60000,
    },
}


def est_tokens(text):
    """保守 token 估算：CJK/全角字符≈1 token，其余每 3 字符≈1 token（偏差 ~±15%）。"""
    cjk = other = 0
    for ch in text:
        o = ord(ch)
        if (0x2E80 <= o <= 0x9FFF) or (0xF900 <= o <= 0xFAFF) or \
           (0x3000 <= o <= 0x303F) or (0xFF00 <= o <= 0xFFEF):
            cjk += 1
        else:
            other += 1
    return int(cjk + (other + 2) // 3)


def short(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: max(1, n - 1)] + "…"


def find_repo_root():
    """KB_REPO 没设时，从知识库目录往上找 .kb/config.json。"""
    if REPO_ROOT:
        return REPO_ROOT
    d = os.path.abspath(KB)
    while True:
        if os.path.exists(os.path.join(d, ".kb", "config.json")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return ""
        d = parent


def _layer_index(key):
    """'R2' / 'L2' / '2' / 2 → 1（0-based 层下标）；无法解析返回 None。"""
    s = str(key).strip().upper()
    if s[:1] in ("R", "L"):
        s = s[1:]
    try:
        return max(0, int(s) - 1)
    except (TypeError, ValueError):
        return None


def load_context_cfg():
    """预设梯子 + 配置覆盖 → 解析后的分层预算（层数、每层上限、总量都可配置）。"""
    cfg = dict(CONTEXT_DEFAULTS)
    root = find_repo_root()
    explicit_pc = explicit_md = False
    if root:
        repo_cfg = load_json(os.path.join(root, ".kb", "config.json"), {})
        ctx = ((repo_cfg.get("kb") or {}).get("context") or {}) if isinstance(repo_cfg, dict) else {}
        if isinstance(ctx, dict):
            explicit_pc = "page_capacity" in ctx
            explicit_md = "max_depth" in ctx
            cfg.update(ctx)
    state = load_json(os.path.join(KB, ".tree-state.json"), {})
    if isinstance(state, dict) and state:            # 压深重构的结果要能被 pack 继承
        if not explicit_pc and state.get("page_capacity"):
            cfg["page_capacity"] = int(state["page_capacity"])
        if not explicit_md and state.get("max_depth"):
            cfg["max_depth"] = int(state["max_depth"])

    preset = cfg.get("preset") or "balanced"
    ladder = list(PRESETS.get(preset, PRESETS["balanced"]))
    try:
        n_layers = int(cfg.get("read_layers") or len(ladder))
    except (TypeError, ValueError):
        n_layers = len(ladder)
    n_layers = max(1, min(12, n_layers))
    while len(ladder) < n_layers:                    # 层数多于预设：按上一层的 2 倍续
        ladder.append(max(500, ladder[-1] * 2))
    budgets = ladder[:n_layers]

    lb = cfg.get("layer_budgets")
    if isinstance(lb, dict):
        for k, v in lb.items():
            idx = _layer_index(k)
            if idx is not None and idx < len(budgets):
                try:
                    budgets[idx] = int(v)
                except (TypeError, ValueError):
                    pass
    elif isinstance(lb, list) and lb:
        budgets = [int(v) for v in lb[:n_layers]]

    ceiling = int(cfg.get("max_tokens") or 300000)
    total = sum(budgets)
    if total > ceiling:                              # 总量越界：等比缩到硬上限
        ratio = ceiling / float(total)
        budgets = [max(200, int(v * ratio)) for v in budgets]
        ceiling = max(ceiling, sum(budgets))         # 层有最小预算，缩不动时如实抬高上限
    cfg["budgets"] = budgets                         # 列表，下标 = 层号 - 1
    cfg["layer_names"] = ["R%d" % (i + 1) for i in range(len(budgets))]
    cfg["ceiling"] = ceiling
    cfg["root"] = root
    return cfg


def layer_budget(cfg, i):
    budgets = cfg["budgets"]
    return budgets[max(0, min(int(i), len(budgets) - 1))]


def _revive_hits(printed):
    """query 命中的 key 若在淘汰集合里，移出并立刻落盘。"""
    keys = set()
    for item in (printed or []):
        if isinstance(item, dict):
            k = item.get("key")
        else:
            k = item
        if isinstance(k, str) and k:
            keys.add(k)
    if not keys:
        return 0
    path = os.path.join(KB, ".tree-state.json")
    st = load_json(path, {}) or {}
    ev = list(st.get("index_evicted") or [])
    keep = [k for k in ev if k not in keys]
    if len(keep) == len(ev):
        return 0
    st["index_evicted"] = keep
    save_json(path, st)
    return len(ev) - len(keep)


def _evicted_keys():
    """从 .tree-state.json 读被摘出索引的 key 集合（叶子文件仍在盘上）。"""
    try:
        st = load_json(os.path.join(KB, ".tree-state.json"), {}) or {}
        return set(st.get("index_evicted") or [])
    except Exception:
        return set()


def prepare_leaves(index_visible_only=False):
    """算好分数/状态/复发数，按分数降序返回（不写盘）。

    index_visible_only=True 时剔除被淘汰的 key —— 只影响「进索引」，
    kb query / kb pack --key 仍然能直接取到被摘掉的叶子。
    """
    leaves = load_leaves()
    if index_visible_only:
        dead = _evicted_keys()
        if dead:
            leaves = [lf for lf in leaves if lf["meta"]["key"] not in dead]
    key_counts, cites = {}, {}
    led = load_json(LEDGER, {})
    for lf in leaves:
        k = lf["meta"]["key"]
        key_counts[k] = key_counts.get(k, 0) + 1
    for _k, v in led.items():
        for item in (v if isinstance(v, list) else []):
            if isinstance(item, dict):
                i = item.get("id", "")
                cites[i] = cites.get(i, 0) + 1
    hits = usage_hits_map()
    for lf in leaves:
        lf["score"] = score_leaf(lf, key_counts, cites, hits)
        lf["recur"] = key_counts.get(lf["meta"]["key"], 1)
        lf["stale"] = stale_state(lf["meta"])[0]
    leaves.sort(key=lambda x: (-x["score"], x["file"]))
    return leaves


BADGE = {"ok": "✓", "stale": "⚠", "missing": "✗", "unverifiable": "?", "unbound": "—"}


def facet_of(leaf, domains):
    """第一层：显式分类表优先，否则退回主标签。"""
    tags = [str(t).lower() for t in leaf["meta"]["tag_list"]]
    for dom, aliases in (domains or {}).items():
        pool = [str(dom).lower()] + [str(a).lower() for a in (aliases or [])]
        if any(t in pool for t in tags):
            return str(dom)
    return leaf["meta"]["tag_list"][0] if leaf["meta"]["tag_list"] else "misc"


def cluster_of(leaf):
    """第二层：键的家族前缀（同类问题聚在一起），否则第二标签。"""
    fam = (leaf["meta"]["key"] or "").split("-")[0]
    if len(fam) >= 3 and fam.lower() not in ("one", "misc", "tmp", "none"):
        return fam
    tags = leaf["meta"]["tag_list"]
    if len(tags) > 1:
        return tags[1]
    return tags[0] if tags else "misc"


class Budget:
    """行级预算：超了就丢，并记账（保证输出永不越界）。"""

    def __init__(self, limit):
        self.limit = max(50, int(limit))
        self.lines = []
        self.used = 0
        self.dropped = 0

    def add(self, line):
        cost = est_tokens(line) + 1
        if self.used + cost > self.limit:
            self.dropped += 1
            return False
        self.lines.append(line)
        self.used += cost
        return True

    @property
    def text(self):
        return "\n".join(self.lines)


def leaf_line(lf, cfg):
    m = lf["meta"]
    plain = [x.strip() for x in lf["body"].splitlines()
             if x.strip() and not x.strip().startswith("#")]
    snip = (" — " + short(plain[0], int(cfg.get("snippet_chars") or 48))) if plain else ""
    return "- [%s/%s %s] %s%s · key=%s · %s" % (
        m["impact"], m["scope"], BADGE[lf["stale"]], short(m["title"], 40), snip, m["key"], lf["file"])


# ── 自适应深度的分桶森林 ─────────────────────────────────────────────────
# 结构深度 = 树能长多深（域 → 簇 → 键 → 月 → 影响，直到节点 ≤ page_capacity）
# 读取层数 = 每轮读几个预算切片（read_layers，可配置，与树的深度无关）
FACETS = [
    ("域",   lambda lf, cfg: facet_of(lf, cfg.get("domains") or {})),
    ("簇",   lambda lf, cfg: cluster_of(lf)),
    ("键",   lambda lf, cfg: lf["meta"]["key"] or "one-off"),
    ("月",   lambda lf, cfg: str(lf["meta"].get("date") or "unknown")[:7]),
    ("影响", lambda lf, cfg: lf["meta"]["impact"]),
]


def group_by_facet(items, fn, cfg):
    out = {}
    for lf in items:
        out.setdefault(str(fn(lf, cfg)), []).append(lf)
    return out


def pick_split(items, level, cfg):
    """从第 level 个维度往后试，找到能把 items 拆开且不是"一堆单例"的维度。"""
    for i in range(level, len(FACETS)):
        _name, fn = FACETS[i]
        groups = group_by_facet(items, fn, cfg)
        if len(groups) <= 1:
            continue
        singletons = sum(1 for v in groups.values() if len(v) == 1)
        if singletons > len(items) * 0.6:          # 拆成单例没有信息量，换下一个维度
            continue
        return FACETS[i][0], groups
    return None, None


def walk_leaves(node):
    if not node["children"]:
        return list(node["leaves"])
    out = list(node["leaves"])
    for k in node["children"]:
        out.extend(walk_leaves(k))
    return out


def build_forest(leaves, cfg):
    page = max(3, int(cfg.get("page_capacity") or 12))
    maxd = max(2, int(cfg.get("max_depth") or 5))
    fanout = max(2, int(cfg.get("fanout") or FANOUT))

    def build(items, level, path):
        items = sorted(items, key=lambda x: (-x["score"], x["file"]))
        node = {"path": path, "level": level, "count": len(items),
                "mass": sum(lf["score"] for lf in items),
                "children": [], "leaves": [], "split": None}
        if len(items) <= page or level >= maxd:
            node["leaves"] = items
            return node
        name, groups = pick_split(items, level, cfg)
        if not groups:
            node["leaves"] = items
            return node
        node["split"] = name
        kids = [build(v, level + 1, (path + "/" + k) if path else k)
                for k, v in groups.items()]
        kids.sort(key=lambda n: (-n["mass"], n["path"]))
        if len(kids) > fanout:                     # 溢出 → 压深：合成一个还能继续往下分的节点
            tail = kids[fanout - 1:]
            tail_items = [lf for k in tail for lf in walk_leaves(k)]
            kids = kids[: fanout - 1] + [build(tail_items, level + 1,
                                               (path + "/其他") if path else "其他")]
            kids.sort(key=lambda n: (-n["mass"], n["path"]))
        node["children"] = kids
        return node

    if not leaves:
        return []
    roots = [build(v, 1, k) for k, v in group_by_facet(leaves, FACETS[0][1], cfg).items()]
    roots.sort(key=lambda n: (-n["mass"], n["path"]))
    max_dom = int(cfg.get("max_domains") or 16)
    if len(roots) > max_dom:                   # 根太多：尾部合成"其它"，它还能继续往下拆
        tail = roots[max_dom - 1:]
        items = [lf for r in tail for lf in walk_leaves(r)]
        roots = roots[: max_dom - 1] + [build(items, 1, "其它")]
        roots.sort(key=lambda n: (-n["mass"], n["path"]))
    return roots


def count_nodes(roots):
    return sum(1 + count_nodes(n["children"]) for n in roots)


def forest_depth(roots):
    best = 0
    stack = [(n, 1) for n in roots]
    while stack:
        n, d = stack.pop()
        best = max(best, d)
        for k in n["children"]:
            stack.append((k, d + 1))
    return best


def find_node(roots, path):
    target = str(path).strip("/")
    stack = list(roots)
    while stack:
        n = stack.pop()
        if n["path"] == target:
            return n
        stack.extend(n["children"])
    return None


def node_row(node, cfg):
    if node["children"]:
        kind = "%d 子（拆自%s）" % (len(node["children"]), node["split"])
        hot = [lf["meta"]["title"] for k in node["children"][:2] for lf in walk_leaves(k)[:1]]
    else:
        kind = "叶子层"
        hot = [lf["meta"]["title"] for lf in node["leaves"][:2]]
    hottxt = (" 《" + "》《".join(short(t, 14) for t in hot[:2]) + "》") if hot else ""
    return "- %-24s %4d 条 · 分 %-4d · %-12s%s → kb pack --node %s" % (
        short(node["path"], 24), node["count"], node["mass"], kind, hottxt, node["path"])


def dump_leaf(b, lf, cfg):
    m = lf["meta"]
    if not b.add(""):
        return
    if not b.add("## %s [%s/%s %s] %s" % (lf["file"], m["impact"], m["scope"],
                                          BADGE.get(lf["stale"], "—"), m["title"])):
        return
    b.add("key=%s · tags=%s · 复发=%d · 分=%d" % (m["key"], m["tags"], lf["recur"], lf["score"]))
    for line in lf["body"].splitlines():
        if not b.add(line):
            return


def fit(text, note, cap):
    """把"正文 + 截断说明"硬压进 cap：宁可少几行，也要保证不越界且留下下一步提示。"""
    if not note:
        return text
    if est_tokens(text + note) <= cap:
        return text + note
    lines = text.splitlines()
    while lines and est_tokens("\n".join(lines) + note) > cap:
        lines.pop()
    out = "\n".join(lines) + note
    return out if est_tokens(out) <= cap else note.strip()


def finish(b, hint, cap=None):
    text = b.text
    if b.dropped:
        note = "\n> 预算截断：还有约 %d 行未展示。%s" % (b.dropped, hint)
        return fit(text, note, cap if cap else b.limit)
    return text


def classify_leaf(lf, cfg):
    """概念树 / 实现树：概念标签优先；都没打就往 default_tree（默认概念）。"""
    tags = [str(t).lower() for t in lf["meta"]["tag_list"]]
    concept = [str(t).lower() for t in (cfg.get("concept_tags") or [])]
    impl = [str(t).lower() for t in (cfg.get("impl_tags") or [])]
    if any(t in concept for t in tags):
        return "concept"
    if any(t in impl for t in tags):
        return "impl"
    return "concept" if (cfg.get("default_tree") or "concept") == "concept" else "impl"


def _cluster_gate(cfg):
    """语义聚类的总开关（只在 build / pack 里问一次，别处不碰）。"""
    if kb_cluster is None:
        return None
    try:
        ccfg = kb_cluster.cluster_cfg(cfg)
    except Exception:                                   # noqa: BLE001
        return None
    return ccfg if ccfg.get("enabled") else None


# 语义聚类层：只替换「簇」这一层，域/键/月/影响四层原样不动。
# 任何失败返回与 FACETS 等长的 (None, None)，pick_split 于是继续走原启发式。

def build_forest_sem(leaves, cfg, tree):
    """域内语义簇版本的 build_forest；语义层拿不到簇时与 build_forest 逐字节一致。"""
    ccfg = _cluster_gate(cfg)
    if not ccfg:
        return build_forest(leaves, cfg)
    page = max(3, int(cfg.get("page_capacity") or 12))
    maxd = max(2, int(cfg.get("max_depth") or 5))
    fanout = max(2, int(cfg.get("fanout") or FANOUT))
    dom_fn = FACETS[0][1]
    label_cache = {}

    def labels_for(domain, items):
        ck = (tree, domain)
        if ck in label_cache:
            return label_cache[ck]
        got = None
        try:
            got = kb_cluster.semantic_labels(items, cfg, scope="%s/%s" % (tree, domain),
                                             kb_root=KB)
        except Exception as e:                          # noqa: BLE001
            sys.stderr.write("kb: 语义聚类降级（%s/%s: %s: %s）→ 退回启发式簇\n"
                             % (tree, domain, type(e).__name__, e))
            got = None
        if got:
            LAST_SEM["domains"] += 1
            LAST_SEM["clusters"] += len(set(got.values()))
            if kb_cluster.LAST_STATS.get("reused"):
                LAST_SEM["reused"] += 1
            else:
                LAST_SEM["recomputed"] += 1
        label_cache[ck] = got
        return got

    def sem_split(items, level):
        if level != 1 or len(items) <= 1:               # 簇层 = FACETS[1]
            return None, None
        dom = facet_of(items[0], cfg.get("domains") or {})
        groups = {}
        got = labels_for(dom, items)
        if not got:
            return None, None
        for lf in items:
            nm = got.get(lf["meta"]["key"])
            if nm is None:
                return None, None                       # 有一条没分到就不敢用
            groups.setdefault(str(nm), []).append(lf)
        if len(groups) <= 1:
            return None, None
        return "簇(语义)", groups

    def build(items, level, path):
        items = sorted(items, key=lambda x: (-x["score"], x["file"]))
        node = {"path": path, "level": level, "count": len(items),
                "mass": sum(lf["score"] for lf in items),
                "children": [], "leaves": [], "split": None}
        if len(items) <= page or level >= maxd:
            node["leaves"] = items
            return node
        name, groups = sem_split(items, level)
        if not groups:
            name, groups = pick_split(items, level, cfg)
        if not groups:
            node["leaves"] = items
            return node
        node["split"] = name
        kids = [build(v, level + 1, (path + "/" + k) if path else k)
                for k, v in groups.items()]
        kids.sort(key=lambda n: (-n["mass"], n["path"]))
        if len(kids) > fanout:
            tail = kids[fanout - 1:]
            tail_items = [lf for k in tail for lf in walk_leaves(k)]
            kids = kids[: fanout - 1] + [build(tail_items, level + 1,
                                               (path + "/其他") if path else "其他")]
            kids.sort(key=lambda n: (-n["mass"], n["path"]))
        node["children"] = kids
        return node

    if not leaves:
        return []
    roots = [build(v, 1, k) for k, v in group_by_facet(leaves, dom_fn, cfg).items()]
    roots.sort(key=lambda n: (-n["mass"], n["path"]))
    max_dom = int(cfg.get("max_domains") or 16)
    if len(roots) > max_dom:
        tail = roots[max_dom - 1:]
        items = [lf for r in tail for lf in walk_leaves(r)]
        roots = roots[: max_dom - 1] + [build(items, 1, "其它")]
        roots.sort(key=lambda n: (-n["mass"], n["path"]))
    return roots


LAST_SEM = {"domains": 0, "clusters": 0, "reused": 0, "recomputed": 0}


def build_trees(leaves, cfg):
    """两棵树：concept（概念/认知）与 impl（代码/实现）。关闭 split_trees 时合成一棵 all。

    cluster.enabled 打开时走 build_forest_sem（域内语义簇）；关闭或失败时与旧行为一致。
    """
    if not cfg.get("split_trees"):
        return {"all": build_forest_sem(leaves, cfg, "all")}
    buckets = {"concept": [], "impl": []}
    for lf in leaves:
        buckets[classify_leaf(lf, cfg)].append(lf)
    trees = {}
    for name in ("concept", "impl"):
        if buckets[name]:
            trees[name] = build_forest_sem(buckets[name], cfg, name)
    return trees or {"all": []}


def flatten_trees(trees):
    out = []
    for name in ("concept", "impl", "all"):
        out.extend(trees.get(name) or [])
    return out


def seed_queue(roots):
    """R1 已经印过根节点行，下一层从它们的子节点起；叶子根只补标题。"""
    q = []
    for r in roots:
        if r["children"]:
            q.extend((k, r["level"] + 1, True) for k in r["children"])
        else:
            q.append((r, r["level"], False))
    return q


def count_trees(trees):
    return sum(count_nodes(v) for v in trees.values())


def depth_trees(trees):
    return max([forest_depth(v) for v in trees.values()] or [0])


def render_r1(trees, leaves, cfg):
    cap = layer_budget(cfg, 0)
    roots = flatten_trees(trees)
    hd = Budget(cap)
    hd.add("# R1 · 根索引（%d 条叶子 / %d 域 / %d 节点 / 结构深度 %d / 读取层数 %d）"
           % (len(leaves), len(roots), count_trees(trees), depth_trees(trees),
              len(cfg["budgets"])))
    hd.add("知识库: %s" % KB)
    hd.add("根规则（先读）: %s" % (os.environ.get("KB_ROOT_DOCS", "").replace(";", " ; ") or "(未设置)"))
    hd.add("预算阶梯: %s（合计 %d ≤ 上限 %d）"
           % (" / ".join("%s=%d" % (n, b) for n, b in zip(cfg["layer_names"], cfg["budgets"])),
              sum(cfg["budgets"]), cfg["ceiling"]))
    hd.add("索引: %s" % load_json(INDEX, {}).get("built", "未构建（跑 kb build）"))
    dom = Budget(max(40, int((cap - hd.used) * 0.66)))
    for name, label in (("concept", "概念树（认知在上）"), ("impl", "实现树（代码垫底）"),
                        ("all", "知识树")):
        rs = trees.get(name) or []
        if not rs:
            continue
        dom.add("")
        dom.add("## %s：%d 域 / %d 条 → 下钻 `kb pack --node <路径>`" % (
            label, len(rs), sum(r["count"] for r in rs)))
        for r in rs:
            dom.add(node_row(r, cfg))
    hot = Budget(max(40, cap - hd.used - dom.used))
    hot.add("")
    hot.add("## HOT %d（眼前最该看的；全文 `kb pack --key <键> --full`）"
            % min(len(leaves), int(cfg.get("hot_rows") or HOT_SIZE)))
    for lf in leaves[: int(cfg.get("hot_rows") or HOT_SIZE)]:
        hot.add("- [%d/%s] %s · key=%s · %s" % (
            lf["score"], lf["meta"]["impact"], short(lf["meta"]["title"], 36),
            lf["meta"]["key"], lf["file"]))
    text = "\n".join(hd.lines + dom.lines + hot.lines)
    notes = []
    if dom.dropped:
        notes.append("域索引截断 %d 个，其余用 kb query" % dom.dropped)
    if hot.dropped:
        notes.append("HOT 截断 %d 条" % hot.dropped)
    if not notes:
        return text
    return fit(text, "\n> 预算截断：" + "；".join(notes), cap)


def emit_layer(queue, budget, cfg):
    """在给定预算里继续把 queue 的节点往下铺（深度不设限）。

    结构优先：先铺节点行；队列耗尽或预算近满后，还有余量才铺叶子标题。
    返回 (剩余队列, 统计)；统计里的 next 就是"下一步该去哪里"。
    """
    stats = {"nodes": 0, "depth": 0, "blocked": 0, "next": [], "titles": 0, "rest": 0}
    leaf_nodes = []
    q = list(queue)
    while q:
        node, lv, show_row = q.pop(0)
        if show_row:
            if not budget.add(node_row(node, cfg)):
                stats["blocked"] += 1
                if len(stats["next"]) < 3:
                    stats["next"].append(node["path"])
                continue
            stats["nodes"] += 1
            stats["depth"] = max(stats["depth"], lv)
        if node["children"]:
            q.extend((k, lv + 1, True) for k in node["children"])
        else:
            leaf_nodes.append(node)
    spare = budget.limit - budget.used
    if spare > 50 and leaf_nodes:
        lb = Budget(spare)
        for node in leaf_nodes:
            for lf in node["leaves"]:
                if lb.add(leaf_line(lf, cfg)):
                    stats["titles"] += 1
        budget.lines.extend(lb.lines)
        budget.used += lb.used
    stats["rest"] = len(q)
    return q, stats


def _merge_stats(dst, st):
    for k in ("nodes", "titles", "blocked", "rest"):
        dst[k] = dst.get(k, 0) + st.get(k, 0)
    dst["depth"] = max(dst.get("depth", 0), st.get("depth", 0))
    for p in st.get("next", []):
        if len(dst.setdefault("next", [])) < 3:
            dst["next"].append(p)


def render_read(trees, leaves, cfg, n):
    """按读取层数逐层加深：概念树先走，实现树最后进（且只给索引）。

    返回 (parts, stats, 概念剩余队列, 实现剩余队列)。
    """
    names, budgets = cfg["layer_names"], cfg["budgets"]
    concept_roots = trees.get("concept") or trees.get("all") or []
    impl_roots = trees.get("impl") or []
    parts, stats = [], []
    t = render_r1(trees, leaves, cfg)
    parts.append(t)
    stats.append((names[0], est_tokens(t), budgets[0]))
    cq = seed_queue(concept_roots)
    iq = seed_queue(impl_roots)
    impl_done = not iq

    for i in range(1, n):
        name, cap = names[i], budgets[i]
        last = (i == n - 1)
        b = Budget(cap)
        b.add("# %s · 读取层（预算 %d tok；没满就继续往下读）" % (name, cap))
        st_all = {"nodes": 0, "depth": 0, "titles": 0, "blocked": 0, "next": []}
        # 概念树优先，最后一层给它留 45% 收尾
        cb = b
        if last and not impl_done:
            cb = Budget(max(120, int(cap * 0.45)))
            cb.add("## 概念树（收尾）")
        _rc, st_c = emit_layer(cq, cb, cfg)
        cq = _rc
        _merge_stats(st_all, st_c)
        if cb is not b:
            b.lines.extend(cb.lines)
            b.used += cb.used
        # 实现树：概念铺完或到了最后一层才出现
        if not impl_done and (last or not cq):
            ib = Budget(max(120, cap - b.used))
            ib.add("## 实现树（只放索引；正文 `kb pack --node <路径> --full`）")
            _ri, st_i = emit_layer(iq, ib, cfg)
            iq = _ri
            impl_done = not iq
            _merge_stats(st_all, st_i)
            b.lines.extend(ib.lines)
            b.used += ib.used
        # 说明
        tail = []
        if st_all["blocked"]:
            tail.append("预算满：铺到第 %d 层、%d 个节点（%d 条标题），另有 %d 个节点未展开"
                        % (st_all["depth"], st_all["nodes"], st_all["titles"], st_all["blocked"]))
            for p in st_all["next"]:
                tail.append("  下一步 kb pack --node %s" % p)
            tail.append("换分支仍用 --node；要全量复核 `kb build`（满了会自动压深重构）。")
        elif st_all["nodes"] == 0:
            tail.append("本层只补了 %d 条叶子标题（正文用 --node <路径> --full）。" % st_all["titles"])
        else:
            tail.append("结构装下：到第 %d 层、%d 个节点 / %d 条标题。"
                        % (st_all["depth"], st_all["nodes"], st_all["titles"]))
        if cq:
            tail.append("概念树还有 %d 个节点没铺到：加大 --layers 或预算。" % len(cq))
        if last and iq:
            tail.append("实现树还有 %d 个节点没铺到。" % len(iq))
        note = "\n" + "\n".join("> " + x for x in tail)
        parts.append(fit(b.text, note, cap))
        stats.append((name, est_tokens(parts[-1]), cap))
        if not cq and impl_done and i < n - 1:
            break
    return parts, stats, cq, iq


def render_r3(roots, leaves, cfg, node_path=None, key=None, full=False):
    cap = layer_budget(cfg, len(cfg["budgets"]) - 1)
    b = Budget(cap)
    if key:
        sel = [lf for lf in leaves if lf["meta"]["key"] == key]
        b.add("# 明细 · 键 %s（%d 条全文 · 预算 %d tok）" % (key, len(sel), cap))
        for lf in sel:
            dump_leaf(b, lf, cfg)
        return finish(b, "键不存在时用 `kb query <词>`。")
    node = find_node(roots, node_path) if node_path else None
    if node is not None and full:
        ls = walk_leaves(node)
        b.add("# 明细 · %s 全文（%d 条 · 预算 %d tok）" % (node["path"], len(ls), cap))
        for lf in ls:
            dump_leaf(b, lf, cfg)
        return finish(b, "缩小到子节点：`kb pack --node <子路径> --full`。")
    if node is not None:
        b.add("# 明细 · %s（本节点 %d 条 · %s）—— 预算内继续往下"
              % (node["path"], node["count"], ("拆自" + node["split"]) if node["split"] else "叶子层"))
        seed = ([(k, node["level"] + 1, True) for k in node["children"]]
                or [(node, node["level"], False)])
        _rest, st = emit_layer(seed, b, cfg)
        return finish(b, ("本节点铺到第 %d 层、%d 个节点，余 %d 个未展开；`--full` 取本节点全文。"
                          % (st["depth"], st["nodes"], st["blocked"])))
    b.add("# 明细 · 全库（预算内尽量深；`--node <路径>` 锁定分支，`--full` 取全文）")
    _rest, st = emit_layer([(n, 1, True) for n in roots], b, cfg)
    return finish(b, ("已铺到第 %d 层、%d 个节点，余 %d 个未展开；用 --node 锁定。"
                      % (st["depth"], st["nodes"], st["blocked"])))


# ── AUTOLOAD：DSH 自动注入用的体积硬受限切片 ─────────────────────────────
# CONTEXT.md 给人读（可到 300k tok）；AUTOLOAD.md 给 agent-instructions 自动注入，
# 单文件硬顶 65536 字节 —— 超了就整文件被丢，所以这里另配一套小预算，字节级封顶。
AUTOLOAD_MARK = "kb:autoload"        # 首行必须含这个标记（自检 autoload-exists 认它）
AUTOLOAD_HARD_BYTES = 65536          # DSH 单文件读取上限，必须留余量
AUTOLOAD_MIN_TOKENS = 120            # 每层地板，防止层数没铺开就被 max_tokens 挤死


def autoload_cfg(base):
    """解析 context.autoload：全部字段可选、有默认值，且做范围收敛。"""
    raw = base.get("autoload") if isinstance(base, dict) else None
    d = dict(CONTEXT_DEFAULTS["autoload"])
    if isinstance(raw, dict):
        d.update({k: v for k, v in raw.items() if v is not None})
    try:
        layers = int(d.get("layers") or CONTEXT_DEFAULTS["autoload"]["layers"])
    except (TypeError, ValueError):
        layers = CONTEXT_DEFAULTS["autoload"]["layers"]
    try:
        mtok = int(d.get("max_tokens") or CONTEXT_DEFAULTS["autoload"]["max_tokens"])
    except (TypeError, ValueError):
        mtok = CONTEXT_DEFAULTS["autoload"]["max_tokens"]
    try:
        mbyte = int(d.get("max_bytes") or CONTEXT_DEFAULTS["autoload"]["max_bytes"])
    except (TypeError, ValueError):
        mbyte = CONTEXT_DEFAULTS["autoload"]["max_bytes"]
    enabled = d.get("enabled", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in ("0", "false", "no", "off", "")
    return {
        "enabled": bool(enabled),
        "path": str(d.get("path") or CONTEXT_DEFAULTS["autoload"]["path"]).replace("\\", "/"),
        "layers": max(1, min(12, layers)),
        "max_tokens": max(AUTOLOAD_MIN_TOKENS, mtok),
        "max_bytes": min(AUTOLOAD_HARD_BYTES - 1536, max(200, mbyte)),   # 永远留在 65536 以内
    }


def render_layers(layers, budgets, leaves=None):
    """按 layers 与逐层 budgets 渲染 R1..Rn 切片（复用 CONTEXT.md 那一套渲染）。

    budgets 是列表，下标 = 层号 - 1；长度不足时按上一层的 2 倍续。
    leaves 省略时自己 prepare 一遍；返回 (parts, stats)，parts 已按层顺序排好。
    """
    cfg = load_context_cfg()
    n = max(1, min(12, int(layers)))
    bl = [int(b) for b in (budgets or [])][:n]
    while len(bl) < n:
        bl.append(max(500, (bl[-1] if bl else 1000) * 2))
    cfg["budgets"] = bl
    cfg["layer_names"] = ["R%d" % (i + 1) for i in range(n)]
    cfg["ceiling"] = sum(bl)
    cfg["read_layers"] = n
    if leaves is None:
        leaves = prepare_leaves()
    parts, stats, _cq, _iq = render_read(build_trees(leaves, cfg), leaves, cfg, n)
    return parts, stats


def autoload_budgets(acfg):
    """AUTOLOAD 的小预算：顺着预设梯子等比缩到 max_tokens，每层留地板。"""
    ladder = list(PRESETS.get(load_context_cfg().get("preset") or "balanced",
                              PRESETS["balanced"]))
    while len(ladder) < acfg["layers"]:
        ladder.append(max(500, ladder[-1] * 2))
    caps = ladder[: acfg["layers"]]
    total = sum(caps)
    target = acfg["max_tokens"]
    if total > target:
        ratio = target / float(total)
        caps = [max(AUTOLOAD_MIN_TOKENS, int(c * ratio)) for c in caps]
    return caps


def clip_utf8(text, limit):
    """把文本裁到 UTF-8 编码 ≤ limit 字节，绝不从多字节字符中间切断。

    先丢整行（保结构、保首行标记），最后一行实在超才在字符边界上截。
    """
    if limit <= 0:
        return ""
    if len(text.encode("utf-8")) <= limit:
        return text
    lines = text.split("\n")
    keep = []
    used = 0
    for i, ln in enumerate(lines):
        cost = len(ln.encode("utf-8")) + (1 if i or keep else 0)
        if used + cost > limit:
            break
        keep.append(ln)
        used += cost
    out = "\n".join(keep)
    if out:
        out = out.rstrip("\n")
        return out if len(out.encode("utf-8")) <= limit else _clip_chars(out, limit)
    return _clip_chars(text, limit)


def _clip_chars(text, limit):
    """连一行都放不下时：按字符边界退，直到字节数合规。"""
    s = text
    while s and len(s.encode("utf-8")) > limit:
        s = s[: max(0, len(s) - 1)]
    return s


def render_autoload(leaves, acfg):
    """渲染 AUTOLOAD.md：R1..R{layers} 切片 + 头部 + 一行预算结论，双重硬顶。

    token 顶（max_tokens）用现成的 Budget 逻辑在层内生效，字节顶（max_bytes）
    在最后统一按 UTF-8 实际长度裁，保证不切坏多字节字符。
    """
    caps = autoload_budgets(acfg)
    parts, stats = render_layers(acfg["layers"], caps, leaves=leaves)
    max_tok, max_byte = acfg["max_tokens"], acfg["max_bytes"]

    # 层间去重：某一层结构已全部铺完（和上一层完全重叠）就不再多吐一份，
    # 免得 1 层库也印出一条空的 ## R2。
    body_parts, body_names = [], []
    seen = set()
    for i, p in enumerate(parts):
        key = " ".join(p.split())
        if key and key in seen:
            continue
        seen.add(key)
        body_parts.append(p)
        body_names.append(stats[i][0] if i < len(stats) else "R%d" % (i + 1))

    def _mk_head():
        return ["<!-- " + AUTOLOAD_MARK + " 自动注入切片：本文件由 kb build 生成，勿手改。"
                "配置见 .kb/config.json 的 context.autoload -->",
                "",
                "# 知识库自动注入（R1..R%d）" % acfg["layers"],
                "",
                "> 生成时间 %s · 叶子 %d 条 · 实际用量 %d tok（上限 %d）· 文件 (ACTUAL) 字节（上限 %d）"
                % (now().isoformat(timespec="seconds"), len(leaves),
                   sum(est_tokens(p) for p in body_parts), max_tok, max_byte),
                ""]

    def _mk_body():
        return "\n".join("## %s\n%s\n" % (body_names[i], body_parts[i])
                         for i in range(len(body_parts)))

    body_full = _mk_body()
    head_full = "\n".join(_mk_head())
    used_tok = sum(est_tokens(p) for p in body_parts)
    reasons = ["token 上限 %d" % max_tok] if used_tok >= max_tok else []

    def _mk_tail(hit_bytes):
        rs = list(reasons) + (["字节上限 %d" % max_byte] if hit_bytes else [])
        if rs:
            return ("预算满（%s）：继续读请用 kb pack --node <路径> 或 kb pack --key <键> --full"
                    % " · ".join(rs))
        return "结构全部装下（R1..R%d）" % acfg["layers"]

    def _assemble(body, hit_bytes):
        out = head_full + ("\n" + body.strip("\n") if body.strip() else "") \
            + "\n\n" + _mk_tail(hit_bytes) + "\n"
        return out

    final = _assemble(body_full, False)
    if len(final.encode("utf-8")) > max_byte:
        # 字节顶：正文按 UTF-8 实际长度裁（整行优先、绝不切字符），结论行永远保留；
        # 连一行结构都放不下时保住头部标记行，标记也放不下则只留结论行。
        tail = _mk_tail(True)
        reserve = len(tail.encode("utf-8")) + len(head_full.encode("utf-8")) + 8
        body = clip_utf8(body_full, max(0, max_byte - reserve))
        final = _assemble(body, True)
        if len(final.encode("utf-8")) > max_byte:
            final = head_full.rstrip("\n") + "\n\n" + tail + "\n"
            if len(final.encode("utf-8")) > max_byte:
                final = tail + "\n"
    if len(final.encode("utf-8")) > max_byte:                  # 绝不被字节顶撞穿
        final = _clip_chars(final.rstrip("\n"), max_byte) + "\n"
    final = final.replace("(ACTUAL)", str(len(final.encode("utf-8"))))
    while len(final.encode("utf-8")) > max_byte:               # 数字占位撑大时继续退字符
        final = _clip_chars(final.rstrip("\n"), len(final.rstrip("\n").encode("utf-8")) - 1) + "\n"
    return final


def cmd_build_autoload(leaves, base_cfg):
    """build 末尾顺手刷新自动注入切片（不碰 CONTEXT.md 的预算）。

    相对 path 按 **项目根**（KB_REPO = `.kb/config.json` 所在目录）解析，不是 KB_ROOT：
    DSH 的 agent-instructions 只认项目根下的文件名（候选名 `join(root, name)`），
    落到 `docs/kb/` 子目录就命中不了注入通道。
    """
    acfg = autoload_cfg(base_cfg)
    if not acfg["enabled"]:
        return None
    text = render_autoload(leaves, acfg)
    rel = acfg["path"]
    if os.path.isabs(rel):
        path = rel
    else:
        # KB_REPO 必须真的是个现存项目根才认；悬空的 KB_REPO（目录不存在）会让产物
        # 落到一个凭空建出来的假项目根里，那时回落到 KB_ROOT 的上一级。
        base = find_repo_root() or ""
        if not base or not os.path.isdir(base):
            base = os.path.dirname(os.path.abspath(KB))
        path = os.path.join(base, rel)
    d = os.path.dirname(path)
    if d:                                   # 根目录一定存在，子路径也顺手建好
        os.makedirs(d, exist_ok=True)
    with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path, text, acfg


def render_pack_v2(leaves, cfg, upto=None, node=None, key=None, full=False):
    """按配置的读取层数逐层加深；概念树先走，实现树最后进（只给索引）。

    层数来自 cfg["read_layers"]（或 --layers），每层上限来自 cfg["budgets"]。
    """
    trees = build_trees(leaves, cfg)
    roots = flatten_trees(trees)
    names, budgets = cfg["layer_names"], cfg["budgets"]
    n = len(budgets) if not upto else max(1, min(int(upto), len(budgets)))
    if key or full or node:
        t = render_r3(roots, leaves, cfg, node_path=node, key=key, full=full)
        cap = layer_budget(cfg, n - 1)
        return t, [(names[n - 1] + "+", est_tokens(t), cap)], roots
    parts, stats, _cq, _iq = render_read(trees, leaves, cfg, n)
    return "\n\n".join(parts), stats, roots


def cmd_pack_v2(a):
    cfg = load_context_cfg()
    if getattr(a, "preset", None):
        cfg["preset"] = a.preset
        cfg["budgets"] = list(PRESETS[a.preset])
        cfg["layer_names"] = ["R%d" % (i + 1) for i in range(len(cfg["budgets"]))]
    if getattr(a, "layers", None):
        n = max(1, min(12, int(a.layers)))
        base = list(cfg["budgets"])
        while len(base) < n:
            base.append(max(500, base[-1] * 2))
        cfg["budgets"] = base[:n]
        cfg["layer_names"] = ["R%d" % (i + 1) for i in range(n)]
        total = sum(cfg["budgets"])
        if total > int(cfg["ceiling"]):          # 加层后仍守总上限
            ratio = int(cfg["ceiling"]) / float(total)
            cfg["budgets"] = [max(200, int(v * ratio)) for v in cfg["budgets"]]
    if getattr(a, "max_tokens", None):
        mt = int(a.max_tokens)
        total = sum(cfg["budgets"])
        ratio = mt / float(total) if total else 1.0
        cfg["budgets"] = [max(200, int(v * ratio)) for v in cfg["budgets"]]
        cfg["ceiling"] = mt
    full = bool(getattr(a, "full", False))
    leaves = prepare_leaves()
    text, stats, roots = render_pack_v2(leaves, cfg, upto=getattr(a, "layers", None),
                                        node=getattr(a, "node", None),
                                        key=getattr(a, "key", None), full=full)
    if getattr(a, "check", False):
        print("preset=%s  layers=%d  ceiling=%d  leaves=%d  域=%d  节点=%d  结构深度=%d"
              % (cfg.get("preset"), len(cfg["budgets"]), cfg["ceiling"], len(leaves),
                 len(roots), count_nodes(roots), forest_depth(roots)))
        ok = True
        for name, used, cap in stats:
            ok = ok and used <= cap
            print("  %-4s %6d / %6d tok  (%3d%%)  %s"
                  % (name, used, cap, used * 100 // max(1, cap), "PASS" if used <= cap else "FAIL"))
        print("  预算阶梯 %s；合计 %d ≤ 上限 %d"
              % (" / ".join(str(b) for b in cfg["budgets"]), sum(cfg["budgets"]), cfg["ceiling"]))
        return 0 if ok else 1
    out = getattr(a, "out", None)
    if out:
        out = out if os.path.isabs(out) else os.path.join(os.getcwd(), out)
        with io.open(out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text + "\n")
        sys.stderr.write("kb: 已写入 %s（%s）\n" % (
            out, " · ".join("%s %d/%d" % (n, u, c) for n, u, c in stats)))
    else:
        sys.stdout.write(text + "\n")
    return 0


def cmd_budget_v2(a):
    cfg = load_context_cfg()
    leaves = prepare_leaves()
    trees = build_trees(leaves, cfg)
    print("预设（每层预算，可被 read_layers / layer_budgets 覆盖）")
    for name, ladder in PRESETS.items():
        print("  %-10s %-34s 合计 %d%s" % (
            name, " / ".join(str(v) for v in ladder), sum(ladder),
            "   ← 当前" if name == cfg.get("preset") else ""))
    print("\n生效：读取层数 %d · 阶梯 %s · 合计 %d ≤ 硬上限 %d"
          % (len(cfg["budgets"]),
             " / ".join("%s=%d" % (n, b) for n, b in zip(cfg["layer_names"], cfg["budgets"])),
             sum(cfg["budgets"]), cfg["ceiling"]))
    print("仓库            %s" % (cfg["root"] or "(未找到 .kb/config.json)"))
    print("产出文件        %s" % os.path.join(KB, cfg.get("output") or "CONTEXT.md"))
    for name in ("concept", "impl", "all"):
        rs = trees.get(name)
        if rs is None:
            continue
        n_leaf = sum(r["count"] for r in rs)
        print("树 %-8s       %3d 域 / %3d 节点 / %3d 条 / 深度 %d"
              % (name, len(rs), count_nodes(rs), n_leaf, forest_depth(rs)))
    print("页容量 / 扇出 / 域上限  %d / %d / %d"
          % (int(cfg.get("page_capacity") or 12), int(cfg.get("fanout") or FANOUT),
             int(cfg.get("max_domains") or 16)))
    text, stats, _r = render_pack_v2(leaves, cfg)
    for name, used, cap in stats:
        print("  %-4s 实测 %6d / %6d tok (%3d%%)%s"
              % (name, used, cap, used * 100 // max(1, cap), "  ← 满" if used >= cap * 0.95 else ""))
    return 0


def build_tree_v3(trees):
    """把两棵树都落盘：tree/<树名>/<path>.md，一层目录一级节点，叶子表格在所在节点里。"""
    if os.path.isdir(TREE):
        for p in glob.glob(os.path.join(TREE, "**", "*"), recursive=True):
            if os.path.isfile(p):
                os.remove(p)
    written = []

    def emit(node, tree):
        rel = os.path.join(tree, node["path"].replace("/", os.sep))
        path = os.path.join(TREE, rel + ".md")
        os.makedirs(os.path.dirname(path) or TREE, exist_ok=True)
        lines = ["# %s（%d 条 · 分 %d · 第 %d 层%s）"
                 % (node["path"], node["count"], node["mass"], node["level"],
                    (" · 拆自" + node["split"]) if node["split"] else " · 叶子层"),
                 "", "> 自动生成，勿手改。`kb build` 重建于 %s。" % now().strftime("%Y-%m-%d %H:%M"),
                 "> 下钻：`kb pack --node %s` · 全文：`kb pack --node %s --full`" % (node["path"], node["path"]),
                 ""]
        if node["children"]:
            lines += ["| 子节点 | 条 | 分 | 下钻 |", "|---|---|---|---|"]
            for k in node["children"]:
                lines.append("| %s | %d | %d | `kb pack --node %s` |"
                             % (k["path"].rsplit("/", 1)[-1], k["count"], k["mass"], k["path"]))
            lines += ["", "### 本节点直接挂的叶子（%d 条）" % len(node["leaves"]), ""]
        if node["leaves"]:
            lines += ["| 影响 | 范围 | 状态 | 分 | 标题 | 键 | 文件 |", "|---|---|---|---|---|---|---|"]
            for lf in node["leaves"]:
                m = lf["meta"]
                lines.append("| %s | %s | %s | %d | %s | %s | `%s` |" % (
                    m["impact"], m["scope"], BADGE.get(lf.get("stale", "unbound"), "—"),
                    lf["score"], m["title"], m["key"], lf["file"]))
        with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
        written.append({"path": path, "prefix": tree + "/" + node["path"],
                        "count": node["count"], "depth": node["level"]})
        for k in node["children"]:
            emit(k, tree)

    for name in ("concept", "impl", "all"):
        for r in (trees.get(name) or []):
            emit(r, name)
    return written


# ── init（像 git init：在某个路径下建立知识库）────────────────────────────
# AGENTS.md 里只有本工具管理的块会被更新，周围用户规则保持原样。
GUIDANCE_FILE = "AGENTS.template.md"
GUIDANCE_BEGIN = "<!-- kb:guidance:begin -->"
GUIDANCE_END = "<!-- kb:guidance:end -->"


def load_guidance():
    path = os.path.join(HERE, GUIDANCE_FILE)
    try:
        with io.open(path, "r", encoding="utf-8-sig", newline="") as f:
            text = f.read()
    except OSError as e:
        raise RuntimeError("读不到 KB 协作模板 %s: %s" % (path, e))
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise RuntimeError("KB 协作模板为空: %s" % path)
    return text


def guidance_block(guidance, newline="\n"):
    return newline.join([GUIDANCE_BEGIN, guidance.replace("\n", newline), GUIDANCE_END])


def merge_guidance(text, guidance, newline="\n"):
    """把受管块并入已有正文；返回 (新正文, 是否有变化)。不改块外内容。"""
    opens, closes = text.count(GUIDANCE_BEGIN), text.count(GUIDANCE_END)
    if opens != closes or opens > 1:
        raise ValueError("AGENTS.md 中的 KB 受管块标记不成对或重复，请先人工处理")
    block = guidance_block(guidance, newline)
    if opens == 1:
        start = text.find(GUIDANCE_BEGIN)
        stop = text.find(GUIDANCE_END, start)
        if stop < 0:
            raise ValueError("AGENTS.md 中的 KB 受管块标记顺序不对，请先人工处理")
        stop += len(GUIDANCE_END)
        old_block = text[start:stop]
        norm = lambda s: s.replace("\r\n", "\n").replace("\r", "\n")
        if norm(old_block) == norm(block):
            return text, False
        return text[:start] + block + text[stop:], True
    if not text:
        return block + newline, True
    if text.endswith(newline * 2) or text.endswith("\n\n") or text.endswith("\r\n\r\n"):
        sep = ""
    elif text.endswith("\n") or text.endswith("\r"):
        sep = newline
    else:
        sep = newline * 2
    return text + sep + block + newline, True


def write_agent_guidance(project_root, guidance=None):
    """创建/更新 <root>/AGENTS.md 的受管块；返回 (路径, 是否改动)。"""
    path = os.path.join(project_root, "AGENTS.md")
    raw = None
    if os.path.exists(path):
        if not os.path.isfile(path):
            raise RuntimeError("AGENTS.md 不是普通文件: %s" % path)
        with open(path, "rb") as f:
            raw = f.read()
    bom = raw is not None and raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig" if bom else "utf-8") if raw is not None else ""
    except UnicodeDecodeError as e:
        raise RuntimeError("AGENTS.md 不是 UTF-8，未改写: %s" % e)
    newline = "\r\n" if "\r\n" in text else ("\r" if "\r" in text and "\n" not in text else "\n")
    new_text, changed = merge_guidance(text, guidance if guidance is not None else load_guidance(), newline)
    if not changed:
        return path, False
    data = (b"\xef\xbb\xbf" if bom else b"") + new_text.encode("utf-8")
    tmp = path + ".kb-guidance.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if raw is not None:
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return path, True


def cmd_init(a):
    target = os.path.abspath(a.dir or os.getcwd())
    rootname = (a.root or "docs/kb").replace("\\", "/").strip("/")
    cfgdir = os.path.join(target, ".kb")
    cfgpath = os.path.join(cfgdir, "config.json")
    kbdir = os.path.join(target, rootname)

    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        print("kb: 无法创建项目目录 %s: %s" % (target, e))
        return 2

    try:
        guidance = load_guidance()
    except RuntimeError as e:
        print("kb: %s" % e)
        return 2

    # 已经初始化过的项目再次 init 只刷新受管块，不重写已有配置。
    if os.path.exists(cfgpath) and not a.force:
        try:
            agent_path, agent_changed = write_agent_guidance(target, guidance)
        except (OSError, RuntimeError, ValueError) as e:
            print("kb: 写入 KB 协作规范失败: %s" % e)
            return 2
        print("kb: 这里已经是知识库仓库: %s" % cfgpath)
        print("  KB 协作规范 : %s（%s）" % (agent_path, "已更新" if agent_changed else "已是最新"))
        print("  配置保持不变；要重建配置才加 --force")
        return 0

    try:
        agent_path, agent_changed = write_agent_guidance(target, guidance)
    except (OSError, RuntimeError, ValueError) as e:
        print("kb: 写入 KB 协作规范失败: %s" % e)
        return 2

    for d in ("leaves", "tree", "cold", "promoted"):
        os.makedirs(os.path.join(kbdir, d), exist_ok=True)
    ledger = os.path.join(kbdir, "ledger.json")
    if not os.path.exists(ledger):
        with io.open(ledger, "w", encoding="utf-8", newline="\n") as f:
            f.write("{}\n")

    if a.root_docs:
        docs = [x.strip() for x in a.root_docs.split(",") if x.strip()]
    elif os.path.isfile(os.path.join(target, "AGENTS.md")):
        docs = ["AGENTS.md"]
    else:
        docs = []

    cfg = {"kb": {"root": rootname, "rootDocs": docs}}
    os.makedirs(cfgdir, exist_ok=True)
    with io.open(cfgpath, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")

    print("initialized kb repository in %s" % cfgpath)
    print("  知识库目录 : %s" % kbdir)
    print("  根规则文档 : %s" % (", ".join(docs) if docs else "(未设置)"))
    print("  KB 协作规范 : %s（%s）" % (agent_path, "已写入" if agent_changed else "已是最新"))

    env = dict(os.environ)
    env["KB_ROOT"] = kbdir
    env["KB_REPO"] = target
    import subprocess
    rc = subprocess.call([sys.executable, os.path.abspath(__file__), "build"], env=env)
    if rc != 0:
        return rc
    # 新库顺手建检索索引；可选后端失败不抹掉已经成功的初始化，也不拦后续使用。
    if kb_index is not None:
        rrc = subprocess.call([sys.executable, os.path.abspath(__file__), "reindex"], env=env)
        if rrc != 0:
            sys.stderr.write("kb: 初始检索索引未建立；可用 kb reindex 重试\n")
    return 0


# ── doctor：诊断当前知识库，能修的顺手修掉 ────────────────────────────
def cmd_doctor(a):
    problems, fixed = [], []

    def fix_or_report(msg, fixfn):
        problems.append(msg)
        if a.fix:
            try:
                fixfn()
                fixed.append(msg)
            except OSError as e:
                sys.stderr.write("kb: 修复失败 %s: %s\n" % (msg, e))

    print("KB_ROOT   : %s" % KB)
    print("KB_REPO   : %s" % (REPO_ROOT or "(未设置)"))
    print("front rules: %s" % (os.environ.get("KB_ROOT_DOCS", "(默认)")))

    if not os.path.isdir(KB):
        fix_or_report("知识库根目录不存在", lambda: os.makedirs(KB, exist_ok=True))
    for d in (LEAVES, TREE, COLD, PROMOTED):
        if not os.path.isdir(d):
            fix_or_report("缺目录 %s" % os.path.basename(d), lambda d=d: os.makedirs(d, exist_ok=True))
    if not os.path.exists(LEDGER):
        fix_or_report("缺 ledger.json", lambda: save_json(LEDGER, {}))

    files = sorted(glob.glob(os.path.join(LEAVES, "*.md")))
    print("leaves    : %d 个文件" % len(files))

    bad, keys, ids = [], {}, {}
    for p in files:
        meta, body, err = parse(p)
        name = os.path.basename(p)
        if err:
            bad.append((name, err))
            continue
        keys.setdefault(meta["key"], []).append(name)
        ids.setdefault(meta["id"], []).append(name)

    if bad:
        print("\n解析失败 %d 个（这些不会进索引）:" % len(bad))
        for name, err in bad[:20]:
            print("  %-60s %s" % (name, err))
        if len(bad) > 20:
            print("  ... 还有 %d 个" % (len(bad) - 20))
        problems.append("%d 个笔记无法解析" % len(bad))

    dup_key = {k: v for k, v in keys.items() if len(v) > 1}
    dup_id = {k: v for k, v in ids.items() if len(v) > 1}
    if dup_key:
        print("\n同键多条（复发计数会合并，通常是有意的）: %d 个键" % len(dup_key))
        for k, v in list(dup_key.items())[:8]:
            print("  %-28s %d 条" % (k, len(v)))
    if dup_id:
        print("\n⚠ 同 id 多条（这是异常）:")
        for k, v in list(dup_id.items())[:8]:
            print("  %-20s %s" % (k, ", ".join(v)))
        problems.append("存在重复 id")

    # 索引是否落后于 leaves
    idx = load_json(INDEX, {})
    if idx and len(idx.get("leaves", idx if isinstance(idx, list) else [])) not in (0, len(files)):
        problems.append("index.json 与 leaves 数量不一致，建议 kb build")
        if a.fix:
            cmd_build(a)
            fixed.append("重建索引")

    print("")
    if not problems:
        print("doctor: 一切正常")
    else:
        print("doctor: %d 个问题" % len(problems))
        for m in problems:
            print("  - " + m)
        if fixed:
            print("已修复 %d 个" % len(fixed))
        if not a.fix:
            print("\n加 --fix 可以自动修掉其中可修的项")
    # 可选层的降级状态：不许静默 —— 与 status 同一份口径
    print(optional_layer_status())
    return 0 if not problems or a.fix else 1


def main():
    ap = argparse.ArgumentParser(description="原子笔记 + 聚合树 + 热点（知识沉淀）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new")
    p.add_argument("--title", required=True)
    p.add_argument("--id")
    p.add_argument("--scope", choices=SCOPES, default="service")
    p.add_argument("--impact", choices=IMPACTS, default="med")
    p.add_argument("--key", help="同类问题的稳定键（复发统计用）")
    p.add_argument("--tags")
    p.add_argument("--artifact", help="绑定的工件（绝对路径或仓库相对路径）")
    p.add_argument("--body")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("init")
    p.add_argument("--dir", help="在哪里初始化（默认当前目录）")
    p.add_argument("--root", help="知识库目录名，相对项目根（默认 docs/kb）")
    p.add_argument("--root-docs", dest="root_docs", help="根规则文档，逗号分隔（默认自动探测 AGENTS.md）")
    p.add_argument("--force", action="store_true", help="已存在配置时也重建")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("doctor")
    p.add_argument("--fix", action="store_true", help="自动修复可修的项")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("build"); p.set_defaults(func=cmd_build)
    p = sub.add_parser("check"); p.set_defaults(func=cmd_check)
    p = sub.add_parser("status"); p.set_defaults(func=cmd_status)

    p = sub.add_parser("query")
    p.add_argument("text", nargs="*", help="一个或多个词，自动合并")
    p.add_argument("--tag")
    p.add_argument("--limit", "--top", dest="limit", type=int, default=8,
                   help="返回条数（--top 为同义词）")
    p.add_argument("--tree", choices=("concept", "impl", "all"), default="all",
                   help="限定在哪棵树里检索（默认 all）")
    p.add_argument("--lexical", action="store_true",
                   help="旧行为：窗格字符串包含匹配（降级路径）")
    p.add_argument("--explain", action="store_true",
                   help="打印 bm25_rank / vec_rank / pr_rank / rrf_score")
    p.set_defaults(func=cmd_query)

    p = sub.add_parser("reindex", help="重建/增量更新 SQLite 索引（docs/kb/.index/kb.sqlite）")
    p.add_argument("--full", action="store_true", help="全量重建（忽略 body_sha）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="只报告不写盘")
    p.set_defaults(func=cmd_reindex)

    p = sub.add_parser("stamp"); p.set_defaults(func=cmd_stamp)

    p = sub.add_parser("context")
    p.add_argument("--service")
    p.add_argument("--whole", action="store_true", help="输出整份索引（接手上手时用）")
    p.set_defaults(func=cmd_context)

    p = sub.add_parser("promote", help="写进人工文档：旧式 bullet 追加，或按区标记渲染一组 key")
    p.add_argument("--key", help="单键（旧路径：追加一行 bullet）")
    p.add_argument("--to", required=True, help="目标文档绝对路径")
    p.add_argument("--block", help="区名：把 <!-- kb:begin 区名 --> 与 <!-- kb:end 区名 --> 之间整体替换")
    p.add_argument("--keys", help="逗号分隔的一组 key，按给定顺序渲染（只能配 --block）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="只把渲染结果打到 stdout，不写文档、不动 ledger、不动 leaves")
    p.add_argument("--archive", action="store_true",
                   help="把 key 的全部 leaf 移进 promoted/（默认不归档，留在 leaves/ 继续进树）")
    p.set_defaults(func=cmd_promote)

    p = sub.add_parser("pack", help="分层上下文包：R1/R2 常驻（有界），R3 用 --node 无限往下")
    p.add_argument("--layers", type=int,
                   help="本次读取层数（覆盖 read_layers）；层数越多，预算内能铺得越深")
    p.add_argument("--node", help="下钻节点路径，如 tv 或 tv/miu；默认输出该节点的下一层")
    p.add_argument("--key", help="按稳定键取全文")
    p.add_argument("--full", action="store_true", help="对 --node/--key 输出全文而不是下一层索引")
    p.add_argument("--preset", choices=sorted(PRESETS), help="lean / balanced / full")
    p.add_argument("--max-tokens", dest="max_tokens", type=int, help="三层总上限（等比缩放）")
    p.add_argument("--out", help="写入文件（相对当前目录）；不传则打到 stdout")
    p.add_argument("--check", action="store_true", help="只打印各层用量与 PASS/FAIL")
    p.set_defaults(func=cmd_pack_v2)

    p = sub.add_parser("budget", help="查看预设、生效预算、结构规模与实测用量")
    p.set_defaults(func=cmd_budget_v2)

    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
