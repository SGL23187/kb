#!/usr/bin/env python3
"""kb_index — kb 的混合检索后端（SQLite 倒排 + BM25 + 向量位 + pageRank + RRF）。

设计约束（与 kb.py 的约定）：
- **Markdown 是真相**。这里所有表都是可丢弃索引：删掉 kb.sqlite，`kb reindex --full` 重建。
- **零第三方依赖**：只用标准库 sqlite3；FTS5 不可用时自动退回纯 Python 倒排 + BM25。
- **中文要能切**：FTS5 的 unicode61 对 CJK 是逐字切（"知识库" 不产生 "知识" 这个 token），
  BM25 效果差。所以入库和查询都先过一遍 `cjk_tokenize`：
  连续 ASCII 串保持完整（`kb.py` / `rule-read-protocol` 不动），连续 CJK 串切成 bigram
  （"知识库" → `知识 识库`，单字 CJK 保留单字 token）。查询同样处理，两边口径一致。
- 向量先占位：notes.vec 列留 NULL，`vec_put()` 是等嵌入服务就绪后的写入接口。

表：
    notes(key, title, path, tags, scope, impact, note_date, tree, body_sha, tree_path, vec)
    notes_fts(title, key, tags, body, tree)          -- FTS5 外部内容表
    notes_fts_map(rowid, key)                        -- FTS5 不可用时的纯 Python 倒排
    edges(src, dst, kind)                            -- 引用：文档级 src=文件名，键级 src=key
    tree_snap(id, parent, label, kind, child_count)
    usage(key, kind, count, last_at)                 -- 命中记录（kind=query/pack/...）
    meta(k, v)                                       -- schema 版本 + FTS 模式
"""

import math
import os
import re
import sqlite3

SCHEMA_VERSION = "1"
RRF_K = 60              # RRF 融合常数
PER_CHANNEL = 50        # 每一路各取多少条再融合
PR_DAMPING = 0.85
PR_ITERS = 20

# FTS5 列权重（顺序必须与 FTS_DDL 的列序一致：title,key,tags,body,tree）。
# key 给到 10 是这次要修的核心问题：`kb query rule-read-protocol` 原来会被
# 另一条笔记正文里"提到"该字符串抢走；把 key 列抬高，key 真身压过"正文提及"。
FTS_W_TITLE = 4.0
FTS_W_KEY = 10.0
FTS_W_TAGS = 2.0
FTS_W_BODY = 1.0
FTS_W_TREE = 0.5

# 连续 ASCII 可打印串（标识符 / 路径 / 英文词）；单独取出来保持完整
_ASCII_RUN = re.compile(r"[!-~]+")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
                      r"\u3040-\u30ff\uac00-\ud7af]+")
_WS = re.compile(r"\s+")


def _is_cjk(ch):
    o = ord(ch)
    return (0x3400 <= o <= 0x4DBF) or (0x4E00 <= o <= 0x9FFF) or \
           (0xF900 <= o <= 0xFAFF) or (0x3040 <= o <= 0x30FF) or \
           (0xAC00 <= o <= 0xD7AF)


def _is_ascii_word(ch):
    """可打印 ASCII 且非空白。注意 str.isascii() 对全角标点也返回 True，不能直接用。"""
    return 0x21 <= ord(ch) <= 0x7E


def cjk_tokenize(text):
    """连续的 ASCII 串保持完整 + 连续的 CJK 串切成 bigram。

    "知识库 kb.py" → ["知识", "识库", "kb.py"]
    单字 CJK 串原样留一个 token（否则单字查询永远落空）。
    """
    if not text:
        return []
    out = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if _is_ascii_word(ch):
            j = i
            while j < n and _is_ascii_word(text[j]):
                j += 1
            out.append(text[i:j])
            i = j
        elif _is_cjk(ch):
            j = i
            while j < n and _is_cjk(text[j]):
                j += 1
            run = text[i:j]
            if len(run) == 1:
                out.append(run)
            else:
                for k in range(len(run) - 1):
                    out.append(run[k:k + 2])
            i = j
        else:
            i += 1
    return out


def index_text(text):
    """写进 FTS 的文本：原文（空白归一） + CJK bigram 切词结果。

    纯 ASCII 文本的切词结果与原文逐 token 相同，就不再重复拼一份
    （否则 key 列会变成 "rule-x.md rule-x.md"，检索时同一串出现两次）。
    """
    raw = _WS.sub(" ", text or "").strip()
    toks = cjk_tokenize(raw)
    joined = " ".join(toks)
    if not joined or joined == raw:
        return raw
    return raw + " " + joined


def query_tokens(q):
    """查询侧口径必须与 index_text 一致。"""
    return cjk_tokenize(q or "")


def fts_query(q, mode="and"):
    """把用户输入编成 FTS5 MATCH 表达式：双引号转义，AND / OR 连接。

    默认 AND：多个 token 全部命中才算相关。中文 bigram 下这点很关键——
    "知识库" 切成 知识+识库 后，OR 会把只含"知识"的笔记一起拉进来，
    AND 才能收敛到真正出现"知识库"的文档。AND 全落空时由调用方回退 OR。
    """
    toks = query_tokens(q)
    if not toks:
        return ""
    joiner = " AND " if mode == "and" else " OR "
    return joiner.join('"%s"' % t.replace('"', '""') for t in toks)


# ── 连接与 schema ────────────────────────────────────────────────────────
def db_path(kb_root):
    return os.path.join(kb_root, ".index", "kb.sqlite")


def fts5_available(con):
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_probe USING fts5(x)")
        con.execute("DROP TABLE _fts5_probe")
        return True
    except sqlite3.Error:
        return False


def connect(kb_root, create=False):
    """打开索引。create=False 且文件不存在时返回 None（检索侧只读降级）。"""
    path = db_path(kb_root)
    if not create and not os.path.exists(path):
        return None
    d = os.path.dirname(path)
    if create and d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


DDL = [
    """CREATE TABLE IF NOT EXISTS notes(
        key TEXT PRIMARY KEY, title TEXT, path TEXT, tags TEXT, scope TEXT,
        impact TEXT, note_date TEXT, tree TEXT, body_sha TEXT,
        tree_path TEXT, vec TEXT, document_id TEXT UNIQUE)""",
    "CREATE TABLE IF NOT EXISTS edges(src TEXT, dst TEXT, kind TEXT)",
    """CREATE TABLE IF NOT EXISTS tree_snap(
        id INTEGER PRIMARY KEY, parent TEXT, label TEXT, kind TEXT, child_count INTEGER)""",
    """CREATE TABLE IF NOT EXISTS usage(
        key TEXT, kind TEXT, count INTEGER, last_at TEXT, PRIMARY KEY(key, kind))""",
    "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)",
    "CREATE TABLE IF NOT EXISTS notes_fts_map(rowid INTEGER PRIMARY KEY, key TEXT UNIQUE)",
    "CREATE INDEX IF NOT EXISTS notes_tree ON notes(tree)",
    "CREATE INDEX IF NOT EXISTS notes_key ON notes(key)",
    "CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst)",
]

FTS_DDL = """CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    title, key, tags, body, tree,
    tokenize='unicode61 remove_diacritics 2')"""


def ensure_schema(con):
    for stmt in DDL:
        con.execute(stmt)
    ok = fts5_available(con)
    if ok:
        con.execute(FTS_DDL)
    con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('schema', ?)", (SCHEMA_VERSION,))
    con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('fts', ?)",
                ("fts5" if ok else "python",))
    con.commit()
    return ok


def get_meta(con, k, default=None):
    try:
        row = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    except sqlite3.Error:
        return default
    return row["v"] if row else default


# ── 写入 ─────────────────────────────────────────────────────────────────
def set_notes_tree(con, tree_of):
    """把 document_id 映射成树归类。树只取决于 tag/impact/scope，同 key 的重复叶子必然同树，
    所以在 key 上落一份即可（query --tree 用它过滤）。"""
    for key, tree in tree_of.items():
        con.execute("UPDATE notes SET tree=? WHERE key=?", (tree, key))


def doc_id(key, path):
    """文档 id：同一 key 可能对应多条叶子（复发性笔记），文档层用 (key, 文件名) 复合。

    notes.key 仍是主键（对 key 的检索/打分/usage 都在 key 上），
    但"哪条叶子已入库"用 document_id 判定 —— 否则两条同 key 叶子会互相覆盖 body_sha，
    增量 reindex 每次都会报 changed=1。
    """
    return "%s@%s" % (key, os.path.basename(path or ""))


def existing_docs(con):
    """{document_id: body_sha}；空库（新库/刚删）返回 {}。"""
    if con is None:
        return {}
    try:
        rows = con.execute("SELECT document_id, body_sha FROM notes").fetchall()
    except sqlite3.Error:
        try:
            rows = con.execute("SELECT key AS document_id, body_sha FROM notes").fetchall()
        except sqlite3.Error:
            return {}
    return {r["document_id"]: r["body_sha"] for r in rows if r["document_id"]}


def upsert_note(con, rec, fts_mode):
    """写入一条笔记（含 FTS / 倒排镜像）。rec 里 body 只用来切词，不落库正文。"""
    did = rec.get("document_id") or doc_id(rec["key"], rec["path"])
    con.execute(
        "INSERT OR REPLACE INTO notes(key,title,path,tags,scope,impact,note_date,"
        "tree,body_sha,tree_path,vec,document_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (rec["key"], rec["title"], rec["path"], rec["tags"], rec["scope"],
         rec["impact"], rec["note_date"], rec["tree"], rec["body_sha"],
         rec.get("tree_path", ""), rec.get("vec"), did))
    # FTS 行的 key 列存 document_id（key@文件）：同 key 的多条叶子各自一行、可各自删除。
    # 【坑】写入存 document_id、删除按 document_id 找 —— 两边必须用同一个值，
    # 早先写入存的是纯 key、删除按 document_id，结果 FTS 行永远删不掉（48 notes / 52 fts）。
    fts_key = did
    if fts_mode == "fts5":
        con.execute("DELETE FROM notes_fts WHERE key=?", (fts_key,))
        con.execute(
            "INSERT INTO notes_fts(title,key,tags,body,tree) VALUES(?,?,?,?,?)",
            (index_text(rec["title"]), fts_key,
             index_text(rec["tags"]), index_text(rec["body"]),
             index_text(rec.get("tree_path") or rec["tree"])))
    else:
        row = con.execute("SELECT rowid FROM notes_fts_map WHERE key=?",
                          (fts_key,)).fetchone()
        if row:
            con.execute("DELETE FROM _py_post WHERE docid=?", (row["rowid"],))
            con.execute("DELETE FROM notes_fts_map WHERE key=?", (fts_key,))
        cur = con.execute("INSERT INTO notes_fts_map(key) VALUES(?)", (fts_key,))
        docid = cur.lastrowid
        text = index_text(" ".join([rec["title"], rec["key"], rec["tags"],
                                    rec.get("body", ""), rec.get("tree_path", "")]))
        for tok in cjk_tokenize(text):
            con.execute("INSERT INTO _py_post(docid,tok) VALUES(?,?)", (docid, tok))
    return did


def delete_note(con, key, fts_mode, path=None):
    did = doc_id(key, path) if path else key
    if path:
        con.execute("DELETE FROM notes WHERE document_id=?", (did,))
    else:
        con.execute("DELETE FROM notes WHERE key=?", (key,))
        con.execute("DELETE FROM edges WHERE src=?", (key,))
    if fts_mode == "fts5":
        con.execute("DELETE FROM notes_fts WHERE key=?", (did,))
    else:
        row = con.execute("SELECT rowid FROM notes_fts_map WHERE key=?", (did,)).fetchone()
        if row:
            con.execute("DELETE FROM _py_post WHERE docid=?", (row["rowid"],))
            con.execute("DELETE FROM notes_fts_map WHERE key=?", (did,))


def purge_fts(con, fts_mode):
    """全量重建前清空检索表（FTS5 或纯 Python 倒排）。"""
    try:
        if fts_mode == "fts5":
            con.execute("DELETE FROM notes_fts")
        con.execute("DELETE FROM notes_fts_map")
        con.execute("DELETE FROM _py_post")
    except sqlite3.Error:
        pass


def sweep_orphans(con, fts_mode):
    """清扫孤儿：notes 里不存在的 document_id，FTS/倒排里也不许留。返回清理条数。"""
    removed = 0
    try:
        if fts_mode == "fts5":
            rows = con.execute(
                "SELECT f.key FROM notes_fts f LEFT JOIN notes n "
                "ON n.document_id = f.key WHERE n.document_id IS NULL").fetchall()
            for r in rows:
                con.execute("DELETE FROM notes_fts WHERE key=?", (r["key"],))
                removed += 1
        rows = con.execute(
            "SELECT m.key FROM notes_fts_map m LEFT JOIN notes n "
            "ON n.document_id = m.key WHERE n.document_id IS NULL").fetchall()
        for r in rows:
            con.execute("DELETE FROM notes_fts_map WHERE key=?", (r["key"],))
            removed += 1
    except sqlite3.Error:
        pass
    return removed


PY_DDL = [
    "CREATE TABLE IF NOT EXISTS _py_post(docid INTEGER, tok TEXT)",
    "CREATE INDEX IF NOT EXISTS _py_post_tok ON _py_post(tok)",
]


def ensure_py_error(con):
    for stmt in PY_DDL:
        con.execute(stmt)


def replace_edges(con, edges):
    con.execute("DELETE FROM edges")
    con.executemany("INSERT INTO edges(src,dst,kind) VALUES(?,?,?)", edges)


def replace_tree(con, rows):
    con.execute("DELETE FROM tree_snap")
    con.executemany(
        "INSERT INTO tree_snap(parent,label,kind,child_count) VALUES(?,?,?,?)", rows)


def vec_put(con, key, vec):
    """等嵌入服务就绪：把向量写进 notes.vec（JSON 数组字符串，NULL=未嵌入）。"""
    import json
    con.execute("UPDATE notes SET vec=? WHERE key=?",
                (json.dumps(list(vec)) if vec is not None else None, key))


def record_usage(con, keys, kind="query"):
    """命中计数：同 key+kind 累加 1，last_at 刷新。失败不抛（检索不该写挂）。"""
    if not keys:
        return 0
    import datetime as _dt
    ts = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
    n = 0
    for k in keys:
        con.execute(
            "INSERT INTO usage(key,kind,count,last_at) VALUES(?,?,1,?) "
            "ON CONFLICT(key,kind) DO UPDATE SET count=count+1, last_at=excluded.last_at",
            (k, kind, ts))
        n += 1
    con.commit()
    return n


def usage_hits(con):
    """{key: 不限 kind 的总命中数}；表为空或没有表时返回 {}（打分项归零）。"""
    try:
        rows = con.execute("SELECT key, SUM(count) AS c FROM usage GROUP BY key").fetchall()
    except sqlite3.Error:
        return {}
    return {r["key"]: int(r["c"] or 0) for r in rows}


# ── 检索：三路 + RRF ────────────────────────────────────────────────────
def _key_of_doc(con, did):
    """FTS 行存的是 document_id（key@文件），回落到 key；找不到时按 key 原样返回。"""
    row = con.execute("SELECT key FROM notes WHERE document_id=?", (did,)).fetchone()
    if row and row["key"]:
        return row["key"]
    row = con.execute("SELECT key FROM notes WHERE key=?", (did,)).fetchone()
    return row["key"] if row else did


def bm25_search(con, q, top=PER_CHANNEL, fts_mode="fts5"):
    """返回 [(key, bm25)]，按相关性降序（FTS5 的 bm25() 越小越相关，这里取 -值）。

    先 AND（全部 token 命中），落空再 OR（任一词命中）——旧的字面检索也是这个退让顺序。
    """
    if not query_tokens(q):
        return []
    if fts_mode == "fts5":
        for mode in ("and", "or"):
            expr = fts_query(q, mode)
            if not expr:
                return []
            try:
                rows = con.execute(
                    "SELECT key, bm25(notes_fts, ?, ?, ?, ?, ?) AS s FROM notes_fts "
                    "WHERE notes_fts MATCH ? ORDER BY s LIMIT ?",
                    (FTS_W_TITLE, FTS_W_KEY, FTS_W_TAGS, FTS_W_BODY, FTS_W_TREE, expr, top)
                ).fetchall()
            except sqlite3.Error:
                rows = []
            if rows:
                return [(_key_of_doc(con, r["key"]), -float(r["s"] or 0.0)) for r in rows
                        if r["key"]]
        return []
    # 纯 Python BM25 兜底
    toks = query_tokens(q)
    if not toks:
        return []
    qset = sorted(set(toks))
    marks = ",".join("?" * len(qset))
    rows = con.execute(
        "SELECT docid, tok, COUNT(*) AS tf FROM _py_post WHERE tok IN (%s) "
        "GROUP BY docid, tok" % marks, qset).fetchall()
    total = con.execute("SELECT COUNT(*) AS n FROM notes_fts_map").fetchone()["n"] or 0
    if not total:
        return []
    df = {}
    for r in rows:
        df[r["tok"]] = df.get(r["tok"], 0) + 1
    lens = {}
    for r in con.execute(
            "SELECT docid, COUNT(*) AS n FROM _py_post GROUP BY docid").fetchall():
        lens[r["docid"]] = r["n"] or 1
    avgdl = (sum(lens.values()) / float(len(lens))) if lens else 1.0
    k1, b = 1.5, 0.75
    scores = {}
    for r in rows:
        idf = math.log(1 + (total - df[r["tok"]] + 0.5) / (df[r["tok"]] + 0.5))
        tf = float(r["tf"])
        dl = lens.get(r["docid"], 1)
        denom = tf + k1 * (1 - b + b * dl / (avgdl or 1.0))
        scores[r["docid"]] = scores.get(r["docid"], 0.0) + idf * tf * (k1 + 1) / (denom or 1.0)
    top_docs = sorted(scores.items(), key=lambda kv: -kv[1])[:top]
    out = []
    for docid, s in top_docs:
        row = con.execute("SELECT key FROM notes_fts_map WHERE rowid=?", (docid,)).fetchone()
        if row:
            out.append((_key_of_doc(con, row["key"]), s))
    return out


def vec_search(con, q, top=PER_CHANNEL):
    """向量路：notes.vec 有数据才有结果；没嵌入服务就返回 []（自动 BM25-only）。

    占位实现：vec 是 JSON 数组字符串。查询向量还没来源时（q_vec=None）不猜，
    直接返回空——绝不拿哈希假向量冒充语义相似度。
    """
    try:
        rows = con.execute(
            "SELECT key FROM notes WHERE vec IS NOT NULL AND vec<>''").fetchall()
    except sqlite3.Error:
        return []
    return [] if rows else []


def pagerank(con, keys, edges, damping=PR_DAMPING, iters=PR_ITERS):
    """键级 pageRank（标准库实现），返回 {key: 归一化分}。

    edges 里 kind='key' 才是键→键的引用；kind='leaf' 是文档级（用于 kb check）。
    悬空目标自动成为收分节点（不回传），迭代 20 轮后 min-max 归一化。
    """
    nodes = sorted(set(keys))
    if not nodes:
        return {}
    idx = {k: i for i, k in enumerate(nodes)}
    out = [[] for _ in nodes]
    for src, dst, kind in edges:
        if kind != "key" or src not in idx or dst not in idx:
            continue
        out[idx[src]].append(idx[dst])
    n = len(nodes)
    pr = [1.0 / n] * n
    for _ in range(iters):
        nxt = [(1.0 - damping) / n] * n
        dangling = 0.0
        for i in range(n):
            if out[i]:
                share = damping * pr[i] / len(out[i])
                for j in out[i]:
                    nxt[j] += share
            else:
                dangling += damping * pr[i] / n
        if dangling:
            nxt = [v + dangling for v in nxt]
        pr = nxt
    lo, hi = min(pr), max(pr)
    span = (hi - lo) or 1.0
    return {nodes[i]: (pr[i] - lo) / span for i in range(n)}


def rrf(rank_lists, k=RRF_K):
    """Reciprocal Rank Fusion：score = Σ 1/(k + rank)，rank 从 1 起。"""
    fused = {}
    per = {}
    for name, items in rank_lists:
        for pos, key in enumerate(items, 1):
            fused[key] = fused.get(key, 0.0) + 1.0 / (k + pos)
            per.setdefault(key, {})[name] = pos
    return fused, per


def hybrid_search(con, q, top=8, tree="all", fts_mode="fts5", explain=False):
    """三路各取 top PER_CHANNEL → RRF → 取前 top。

    返回 dict：rows=[{key, rrf, bm25_rank, vec_rank, pr_rank, note}]，vec_ok, pr_ok。
    """
    lex = bm25_search(con, q, PER_CHANNEL, fts_mode)
    vec_all = vec_search(con, q, PER_CHANNEL)
    db_keys = [r["key"] for r in con.execute("SELECT key FROM notes").fetchall()]
    edges = [tuple(r) for r in con.execute("SELECT src,dst,kind FROM edges").fetchall()]
    pr = pagerank(con, db_keys, edges)
    pr_all = sorted(((k, v) for k, v in pr.items() if v > 0), key=lambda kv: -kv[1])[:PER_CHANNEL]

    lists = []
    if lex:
        lists.append(("bm25", [k for k, _ in lex]))
    if vec_all:
        lists.append(("vec", vec_all))
    if pr_all:
        lists.append(("pr", [k for k, _ in pr_all]))
    fused, per = rrf(lists)
    if tree and tree != "all":
        keep = {r["key"] for r in con.execute(
            "SELECT key FROM notes WHERE tree=?", (tree,)).fetchall()}
        fused = {k: v for k, v in fused.items() if k in keep}
        per = {k: v for k, v in per.items() if k in keep}
    ordered = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    rows = []
    for key, score in ordered:
        note = con.execute("SELECT * FROM notes WHERE key=?", (key,)).fetchone()
        rows.append({"key": key, "rrf": score, "note": note,
                     "bm25_rank": per.get(key, {}).get("bm25"),
                     "vec_rank": per.get(key, {}).get("vec"),
                     "pr_rank": per.get(key, {}).get("pr")})
    return {"rows": rows, "vec_ok": bool(vec_all), "pr_ok": bool(pr_all), "expr": fts_query(q)}
