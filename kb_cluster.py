"""kb_cluster.py —— kb.py 的可选语义聚类层（embedding + 密度/质心聚类）。

定位
----
现有建树是「域 → 簇(key 前缀) → 键 → 月 → 影响」的启发式拆分，"簇"这一层靠人命名
key 的习惯，不稳。本模块在**每个域内部**用 bge-m3 句向量发现簇，把域下的第二层换成
语义簇，名字取自簇内 TF-IDF 最高的中文词。

契约（调用方 kb.py 只认这一条）
------------------------------
    import kb_cluster
    labels = kb_cluster.semantic_labels(leaves, cfg, scope="concept/注意力", kb_root=KB)
    # labels: {leaf_ident: "簇名"}  |  None 表示"本层不用语义簇，请走原启发式"

任何失败（未启用 / 服务没起 / 超时 / 维度不符 / 集群为空 / 依赖缺失）一律返回 None，
并在 stderr 印一行降级警告；**从不抛异常给调用方**，建树永远能继续。

稳定性优先于准确度
------------------
树结构一旦震荡，注入的上下文就跟着变，模型每轮看到的索引都不一样 —— 这比簇分得不准
糟得多。所以：
  * 固定随机种子（cfg["seed"]，k-means 用；密度聚类本身确定）；
  * 簇分配与当时的叶子数持久化进 `<kb_root>/.tree-state.json` 的 `cluster` 段；
  * 只有叶子数相对上次聚类增长超过 `recompute_threshold`（默认 20%）才整域重算；
  * 否则复用上次分配，新叶子按"到各簇质心的余弦距离最近"归入。

向量缓存
--------
`<kb_root>/.index/notes_vec.json`：note key → 1024 个 float。按 body_sha 判增量，
正文没变就不重算，也就不发请求。
"""

import hashlib
import io
import json
import math
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request

CLUSTER_DEFAULTS = {
    "enabled": False,
    "method": "hdbscan",
    "min_cluster_size": 3,
    "seed": 42,
    "recompute_threshold": 0.20,
    "embedding_endpoint": "http://127.0.0.1:8081/v1/embeddings",
    "embedding_model": "bge-m3",
    # 下面几项不在需求书里，但都是"失败了要能退化"和"别把服务打爆"需要的旋钮
    "dim": 1024,
    "timeout": 20,
    "batch": 32,
    "max_clusters": 8,
    "min_domain": 4,          # 域内叶子少于这个数就别聚了，直接走启发式
    "name_terms": 3,          # 簇名取几个词
}

WARN_PREFIX = "kb: 语义聚类降级"
LAST_STATS = {"requests": 0, "texts": 0, "cached": 0, "reused": False,
              "recomputed": False, "fallback": None, "clusters": 0}


class Fallback(Exception):
    """需要退回启发式的任何一种情况。"""


# ── 配置 ────────────────────────────────────────────────────────────────
def cluster_cfg(ctx):
    """从 context 配置里取 cluster 段，补默认值。"""
    raw = {}
    if isinstance(ctx, dict):
        c = ctx.get("cluster")
        if isinstance(c, dict):
            raw = c
    out = dict(CLUSTER_DEFAULTS)
    out.update({k: v for k, v in raw.items() if v is not None})
    try:
        out["enabled"] = bool(out["enabled"])
        out["min_cluster_size"] = max(2, int(out["min_cluster_size"]))
        out["seed"] = int(out["seed"])
        out["recompute_threshold"] = max(0.0, float(out["recompute_threshold"]))
        out["dim"] = max(8, int(out["dim"]))
        out["timeout"] = max(1, int(out["timeout"]))
        out["batch"] = max(1, int(out["batch"]))
        out["max_clusters"] = max(2, int(out["max_clusters"]))
        out["min_domain"] = max(2, int(out["min_domain"]))
        out["name_terms"] = max(1, min(4, int(out["name_terms"])))
    except (TypeError, ValueError):
        raise Fallback("cluster 配置有非数字项")
    out["method"] = str(out.get("method") or "hdbscan").lower()
    return out


# ── 向量 ────────────────────────────────────────────────────────────────
def _norm(v):
    s = 0.0
    for x in v:
        s += x * x
    n = math.sqrt(s)
    return s, n


def cos(a, b):
    s, na = _norm(a)
    _sb, nb = _norm(b)
    if na <= 0 or nb <= 0:
        return 0.0
    dot = 0.0
    for x, y in zip(a, b):
        dot += x * y
    return dot / (na * nb)


def centroid(vecs):
    if not vecs:
        return []
    acc = [0.0] * len(vecs[0])
    for v in vecs:
        for i, x in enumerate(v):
            acc[i] += x
    n = float(len(vecs))
    return [x / n for x in acc]


def _post(url, payload, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def embed_texts(texts, ccfg):
    """一批一批地取向量；任何网络/维度问题抛 Fallback。"""
    if not texts:
        return []
    url = ccfg["embedding_endpoint"]
    model = ccfg["embedding_model"]
    dim = ccfg["dim"]
    out = []
    bs = ccfg["batch"]
    for i in range(0, len(texts), bs):
        chunk = texts[i:i + bs]
        try:
            r = _post(url, {"input": chunk, "model": model}, ccfg["timeout"])
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
            raise Fallback("embedding 服务不可达（%s）：%s" % (url, e))
        except ValueError as e:
            raise Fallback("embedding 响应不是 JSON：%s" % e)
        LAST_STATS["requests"] += 1
        LAST_STATS["texts"] += len(chunk)
        data = (r or {}).get("data")
        if not isinstance(data, list) or len(data) != len(chunk):
            raise Fallback("embedding 返回条数不符（期望 %d）" % len(chunk))
        for item in data:
            v = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(v, list) or not v:
                raise Fallback("embedding 条目缺 embedding 字段")
            if len(v) != dim:
                raise Fallback("向量维度 %d ≠ 期望 %d" % (len(v), dim))
            try:
                out.append([float(x) for x in v])
            except (TypeError, ValueError):
                raise Fallback("向量含非数字元素")
    return out


# ── 向量缓存（按 body_sha 增量）──────────────────────────────────────────
def vec_cache_path(kb_root):
    return os.path.join(kb_root, ".index", "notes_vec.json")


def _load_cache(kb_root, ccfg):
    p = vec_cache_path(kb_root)
    try:
        with io.open(p, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    # 换了模型/维度 → 缓存整体作废（1024 维对 1024 维也可能是别的模型）
    if d.get("model") != ccfg["embedding_model"] or int(d.get("dim") or 0) != ccfg["dim"]:
        return {"model": ccfg["embedding_model"], "dim": ccfg["dim"], "items": {}}
    items = d.get("items")
    if not isinstance(items, dict):
        items = {}
    return {"model": ccfg["embedding_model"], "dim": ccfg["dim"], "items": items}


def _save_cache(kb_root, cache):
    p = vec_cache_path(kb_root)
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = p + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False)
        os.replace(tmp, p)
    except OSError as e:
        sys.stderr.write("kb: 向量缓存写不进去（%s）：%s\n" % (p, e))


def body_sha(body):
    return hashlib.sha1((body or "").encode("utf-8")).hexdigest()


def leaf_text(lf):
    """进 embedding 的文本：标题 + 正文（截断到 1200 字符 ≈ 500 token，避开服务端上限）。"""
    t = (lf["meta"].get("title") or "").strip()
    b = " ".join((lf.get("body") or "").split())
    return (t + "。" + b)[:1200]


def ensure_vectors(leaves, ccfg, kb_root):
    """返回 {note_key: vec}；命中缓存的不发请求。"""
    cache = _load_cache(kb_root, ccfg)
    items = cache["items"]
    by_key = {}
    order = []
    todo, todo_keys = [], []
    for lf in leaves:
        k = lf["meta"]["key"]
        if k in by_key:
            continue
        by_key[k] = lf
        order.append(k)
        sha = body_sha(lf.get("body"))
        rec = items.get(k)
        if isinstance(rec, dict) and rec.get("sha") == sha:
            v = rec.get("vec")
            if isinstance(v, list) and len(v) == ccfg["dim"]:
                LAST_STATS["cached"] += 1
                continue
        todo.append(leaf_text(lf))
        todo_keys.append(k)
    if todo:
        vecs = embed_texts(todo, ccfg)
        for k, v in zip(todo_keys, vecs):
            items[k] = {"sha": body_sha(by_key[k].get("body")), "vec": v}
        # 清掉已经不存在的 key，缓存不会无限长
        live = set(by_key)
        for k in [x for x in items if x not in live]:
            items.pop(k, None)
        _save_cache(kb_root, cache)
    out = {}
    for k in order:
        rec = items.get(k)
        if isinstance(rec, dict) and isinstance(rec.get("vec"), list):
            out[k] = rec["vec"]
    return out


# ── 聚类算法 ────────────────────────────────────────────────────────────
def _kmeans(keys, vecs, k, seed, iters=40):
    """纯 stdlib k-means（k-means++ 初始化 + 固定种子），返回 label 列表。"""
    n = len(keys)
    if n == 0:
        return []
    k = max(1, min(k, n))
    rnd = random.Random(seed)
    cent = [vecs[rnd.randrange(n)]]
    while len(cent) < k:
        # k-means++：按到最近质心的距离平方加权
        d2 = []
        for v in vecs:
            best = min(1.0 - cos(v, c) for c in cent)
            d2.append(max(best, 0.0) ** 2)
        total = sum(d2)
        if total <= 0:
            cent.append(vecs[rnd.randrange(n)])
            continue
        r = rnd.random() * total
        acc = 0.0
        pick = n - 1
        for i, w in enumerate(d2):
            acc += w
            if acc >= r:
                pick = i
                break
        cent.append(vecs[pick])
    labels = [0] * n
    for _ in range(iters):
        changed = False
        for i, v in enumerate(vecs):
            best, bj = -2.0, 0
            for j, c in enumerate(cent):
                s = cos(v, c)
                if s > best:
                    best, bj = s, j
            if labels[i] != bj:
                labels[i] = bj
                changed = True
        groups = {}
        for i, lab in enumerate(labels):
            groups.setdefault(lab, []).append(vecs[i])
        new = [centroid(groups[j]) if groups.get(j) else cent[j] for j in range(k)]
        cent = new
        if not changed:
            break
    return labels


def _density(keys, vecs, min_cluster_size, min_samples):
    """stdlib 版"密度聚类"：余弦核心点 + 单链连通，产出簇标签与 -1 噪声。

    不追求复刻 HDBSCAN 的层次压缩，只保留它对本任务最关键的两个性质：
      * 稀疏区不硬塞进某个簇（标 -1）；
      * 结果与点序无关、无随机性 → 连续两次 build 完全一致。
    eps 自动从高往低试，取第一个"簇数 >= 2 且噪声占比 <= 50%"的配置。
    """
    n = len(vecs)
    if n == 0:
        return []
    sim = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            s = cos(vecs[i], vecs[j])
            sim[i][j] = s
            sim[j][i] = s
    for eps in (0.90, 0.85, 0.80, 0.75, 0.70, 0.65, 0.60, 0.55):
        core = []
        for i in range(n):
            cnt = sum(1 for j in range(n) if j != i and sim[i][j] >= eps)
            core.append(cnt >= min_samples)
        # 单链连通：两个核心点若互相 >= eps 就连边；非核心点吸附到相邻核心点
        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)

        for i in range(n):
            for j in range(i + 1, n):
                if sim[i][j] >= eps and (core[i] or core[j]):
                    union(i, j)
        groups = {}
        for i in range(n):
            if core[i]:
                groups.setdefault(find(i), []).append(i)
        labels = [-1] * n
        kept = [g for g in groups.values() if len(g) >= min_cluster_size]
        kept.sort(key=lambda g: (-len(g), g[0]))
        for cid, g in enumerate(kept):
            for i in g:
                labels[i] = cid
        # 非核心点：贴到最近的已定簇；没簇可贴就仍是噪声
        if kept:
            cents = [centroid([vecs[i] for i in g]) for g in kept]
            for i in range(n):
                if labels[i] == -1:
                    best, bj = -2.0, -1
                    for j, c in enumerate(cents):
                        s = cos(vecs[i], c)
                        if s > best:
                            best, bj = s, j
                    if bj >= 0:
                        labels[i] = bj
        noise = sum(1 for x in labels if x == -1)
        if len(kept) >= 2 and noise <= n * 0.5:
            return labels
    return []


def _hdbscan(keys, vecs, ccfg):
    """真 HDBSCAN（sklearn 在位时）；不在位时由调用方退回 _density。"""
    try:
        from sklearn.cluster import HDBSCAN     # sklearn >= 1.5
    except Exception:                           # noqa: BLE001
        return None
    try:
        m = HDBSCAN(min_cluster_size=ccfg["min_cluster_size"],
                    min_samples=ccfg["min_cluster_size"],
                    metric="cosine")
        lab = list(m.fit_predict(_as_matrix(vecs)))
        return [int(x) for x in lab]
    except Exception:                           # noqa: BLE001
        return None


def _as_matrix(vecs):
    try:
        import numpy as np
    except Exception:                           # noqa: BLE001
        raise Fallback("numpy 缺失，无法走 sklearn 路径")
    return np.asarray(vecs, dtype="float64")


# ── 簇命名：TF-IDF 最高中文词 ────────────────────────────────────────────
_STOP = set("""的 了 是 在 和 与 就 都 而 及 或 一个 一种 我们 你们 他们 它们 这个 那个
这些 那些 什么 因为 所以 但是 如果 就是 不是 没有 可以 需要 应该 已经 现在 时候 问题
方式 方法 情况 东西 这里 那里 自己 以及 通过 进行 对于 关于 由于 因此 然后 而且 并且
一条 两条 之后 之前 里面 外面 上面 下面 只 又 很 更 最 把 被 让 给 从 到 对 为 以
这 那 有 无 也 还 会 能 要 说 看 做 用""".split())


def _tokenize_local(text):
    """kb_index 不在时的本地实现：ASCII 串整块 + CJK 串切 bigram。"""
    out = []
    buf_cjk, buf_asc = "", ""

    def flush():
        nonlocal buf_cjk, buf_asc
        if buf_cjk:
            if len(buf_cjk) == 1:
                out.append(buf_cjk)
            else:
                out.extend(buf_cjk[i:i + 2] for i in range(len(buf_cjk) - 1))
            buf_cjk = ""
        if buf_asc:
            out.append(buf_asc)
            buf_asc = ""

    for ch in text:
        o = ord(ch)
        if 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF:
            if buf_asc:
                out.append(buf_asc)
                buf_asc = ""
            buf_cjk += ch
        elif 0x21 <= o <= 0x7E:
            if buf_cjk:
                if len(buf_cjk) == 1:
                    out.append(buf_cjk)
                else:
                    out.extend(buf_cjk[i:i + 2] for i in range(len(buf_cjk) - 1))
                buf_cjk = ""
            buf_asc += ch
        else:
            flush()
    flush()
    return out


def _tokenize(text):
    """中文 bigram + ASCII 词；复用 kb_index 的切词口径（没有就用本地实现）。"""
    try:
        import kb_index
        toks = kb_index.cjk_tokenize(text or "")
    except Exception:                           # noqa: BLE001
        toks = _tokenize_local(text or "")
    out = []
    for t in toks:
        t = t.strip()
        if not t or t.lower() in _STOP or t in _STOP:
            continue
        if len(t) < 2:
            continue
        out.append(t)
    return out


# 洗词用的字符集：ASCII 记号 + 中英文标点，一律换成空格。
# 显式拼接，避免长字符类里出现重复/漏写（曾因重复片段被误判为乱码）。
_CLEAN_CHARS = (
    "`*#>|[]{}()-=_~^<>\"'"
    "“”‘’·•…"
    "、，。；：！？,.;:!?/\\"
    "（）【】《》〈〉「」『』"
)
_CLEAN = re.compile("[" + re.escape(_CLEAN_CHARS) + "]")
_ALNUM = re.compile(r"[0-9A-Za-z]")
_CJKRE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF]")


def _clean_text(text):
    """喂给分词前先洗一遍：去 Markdown 记号和标点，避免把 `**`、`·` 切成词。"""
    t = _CLEAN.sub(" ", text or "")
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def _is_cjk_token(t):
    """≥2 个字且全是汉字才算中文词（`概念` 算，`kb` 不算）。"""
    return len(t) >= 2 and bool(_CJKRE.search(t)) and not _ALNUM.search(t)



def tfidf_names(groups, all_leaves, max_terms):
    """groups: [(cluster_id, [leaf...])] -> {cluster_id: 人类可读名}。

    名字取簇内 TF-IDF 最高的 2-3 个**中文词**；正文是中文而 key 是英文，所以不用 key。
    中文词不够时用 ASCII 术语补，实在没有就退到簇内最高分笔记的标题短语。
    """
    docs = {}
    for lf in all_leaves:
        raw = (lf["meta"].get("title") or "") + " " + " ".join((lf.get("body") or "").split())
        docs[lf["file"]] = _tokenize(_clean_text(raw))
    n_docs = max(1, len(docs))
    df = {}
    for toks in docs.values():
        for t in set(toks):
            df[t] = df.get(t, 0) + 1

    def _score(t, c):
        idf = math.log((n_docs + 1.0) / (df.get(t, 1) + 0.5)) + 1.0
        # 中文词优先：同分时 CJK 压 ASCII
        return (c * idf, 1 if _is_cjk_token(t) else 0, t)

    names, used = {}, {}
    for cid, members in groups:
        tf, tf_en = {}, {}
        for lf in members:
            for t in docs.get(lf["file"], []):
                if _is_cjk_token(t):
                    tf[t] = tf.get(t, 0) + 1
                elif not _ALNUM.search(t) and len(t) >= 3:
                    tf_en[t] = tf_en.get(t, 0) + 1
        scored = sorted((_score(t, c) for t, c in tf.items()),
                        key=lambda x: (-x[0], -x[1], x[2]))
        scored_en = sorted((_score(t, c) for t, c in tf_en.items()),
                           key=lambda x: (-x[0], -x[1], x[2]))
        scored = scored or scored_en
        picked = []
        for _s, _c, t in scored:
            if len(picked) >= max_terms:
                break
            if any(t in p or p in t for p in picked):      # bigram 互相包含 → 去重
                continue
            picked.append(t)
        if not picked:
            top = max(members, key=lambda x: x.get("score") or 0)
            fallback = _clean_text(top["meta"].get("title") or "")[:10] or "未命名"
            picked = [fallback]
        base = "·".join(picked)
        uniq = used.get(base, 0) + 1
        used[base] = uniq
        names[cid] = base if uniq == 1 else "%s(%d)" % (base, uniq)
    return names


def _state_path(kb_root):
    return os.path.join(kb_root, ".tree-state.json")


def _load_state(kb_root):
    try:
        with io.open(_state_path(kb_root), encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(kb_root, state):
    p = _state_path(kb_root)
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = p + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, p)
    except OSError as e:
        sys.stderr.write("kb: 树状态写不进去（%s）：%s\n" % (p, e))


# ── 主入口 ──────────────────────────────────────────────────────────────
def semantic_labels(leaves, ctx, scope="", kb_root=None, verbose=True):
    """域内语义簇标签。返回 {note_key: 簇名} 或 None（→ 调用方走启发式）。

    scope 是状态键（形如 "concept/注意力"），保证两棵树、各域各自记账。
    """
    for k in ("requests", "texts", "cached", "clusters"):
        LAST_STATS[k] = 0
    LAST_STATS.update({"reused": False, "recomputed": False, "fallback": None})

    try:
        ccfg = cluster_cfg(ctx)
    except Fallback as e:
        LAST_STATS["fallback"] = str(e)
        if verbose:
            sys.stderr.write("%s（%s）→ 退回启发式簇\n" % (WARN_PREFIX, e))
        return None
    if not ccfg["enabled"]:
        return None
    if kb_root is None:
        LAST_STATS["fallback"] = "缺 kb_root"
        if verbose:
            sys.stderr.write("%s（缺 kb_root）→ 退回启发式簇\n" % WARN_PREFIX)
        return None
    if len(leaves) < ccfg["min_domain"]:
        return None

    try:
        return _labels_inner(leaves, ccfg, scope, kb_root, verbose)
    except Fallback as e:
        LAST_STATS["fallback"] = str(e)
        if verbose:
            sys.stderr.write("%s（%s）→ 退回启发式簇\n" % (WARN_PREFIX, e))
        return None
    except Exception as e:                      # noqa: BLE001
        LAST_STATS["fallback"] = "%s: %s" % (type(e).__name__, e)
        if verbose:
            sys.stderr.write("%s（%s: %s）→ 退回启发式簇\n"
                             % (WARN_PREFIX, type(e).__name__, e))
        return None


def _labels_inner(leaves, ccfg, scope, kb_root, verbose):
    keys = []
    seen = set()
    for lf in leaves:
        k = lf["meta"]["key"]
        if k not in seen:
            seen.add(k)
            keys.append(k)
    n_now = len(keys)
    if n_now < ccfg["min_cluster_size"]:
        raise Fallback("域内只有 %d 条，少于 min_cluster_size" % n_now)

    vecs_by_key = ensure_vectors(leaves, ccfg, kb_root)
    missing = [k for k in keys if k not in vecs_by_key]
    if missing:
        raise Fallback("%d 条笔记缺向量（服务只回了部分）" % len(missing))

    state = _load_state(kb_root)
    seq = state.get("cluster") if isinstance(state.get("cluster"), dict) else {}
    if not isinstance(seq.get("trees"), dict):
        seq["trees"] = {}
    prev = seq["trees"].get(scope)

    # ── 稳定性闸门：增长没超过阈值就复用上次分配 ──────────────────────
    if isinstance(prev, dict) and prev.get("assign"):
        p_assign = prev["assign"]
        p_n = int(prev.get("leaves") or 0)
        grow = (n_now - p_n) / float(p_n) if p_n > 0 else 1.0
        same_model = (prev.get("model") == ccfg["embedding_model"]
                      and int(prev.get("dim") or 0) == ccfg["dim"])
        if same_model and grow <= ccfg["recompute_threshold"] and p_n > 0:
            cents = _centroids_of(prev, vecs_by_key)
            names = prev.get("names") or {}
            out = {}
            for k in keys:
                lab = p_assign.get(k)
                if lab is None:
                    lab = _nearest_cluster(vecs_by_key[k], cents)
                if lab is None:
                    raise Fallback("上次分配无法覆盖新叶子且没有质心可归")
                nm = names.get(str(lab)) or names.get(lab) or "簇%d" % lab
                out[k] = nm
            LAST_STATS["reused"] = True
            LAST_STATS["clusters"] = len(set(out.values()))
            # 新叶子归入的簇要落盘，下次统计叶子数才对
            if set(p_assign) != set(keys) or n_now != p_n:
                _persist_trees(seq, kb_root, scope, keys, out, names, ccfg, reused=True)
            return out

    # ── 重算 ────────────────────────────────────────────────────────
    vecs = [vecs_by_key[k] for k in keys]
    labels = []
    used_method = ccfg["method"]
    if ccfg["method"] == "hdbscan":
        labels = _hdbscan(keys, vecs, ccfg) or []
        if labels:
            # HDBSCAN 的 -1 噪声：贴到最近簇，别留一堆散点当一层
            labels = _absorb_noise(labels, vecs)
        else:
            used_method = "density(fallback)"
            labels = _density(keys, vecs, ccfg["min_cluster_size"],
                              ccfg["min_cluster_size"])
    if not labels:
        used_method = "kmeans"
        n_dom = len(keys)
        k = max(2, min(ccfg["max_clusters"],
                       int(round(math.sqrt(max(2.0, n_dom / 2.0))))))
        labels = _kmeans(keys, vecs, k, ccfg["seed"])

    clusters = {}
    for i, lab in enumerate(labels):
        if lab is None or lab < 0:
            continue
        clusters.setdefault(int(lab), []).append(i)
    groups = []
    by_key = {lf["meta"]["key"]: lf for lf in leaves}
    for cid in sorted(clusters):
        members = [by_key[keys[i]] for i in clusters[cid] if keys[i] in by_key]
        if len(members) >= 2:
            groups.append((cid, members))
    if len(groups) < 2:
        raise Fallback("切出来的簇少于 2 个（聚类没有信息量）")

    names = tfidf_names(groups, leaves, ccfg["name_terms"])
    out = {}
    cid_of = {}
    for cid, members in groups:
        nm = names.get(cid, "簇%d" % cid)
        for lf in members:
            k = lf["meta"]["key"]
            out[k] = nm
            cid_of[k] = cid
    # 没被任何簇收走的（理论上不该有）→ 归最近的簇
    cents = {cid: centroid([vecs_by_key[lf["meta"]["key"]] for lf in members])
             for cid, members in groups}
    for k in keys:
        if k in out:
            continue
        lab = _nearest_cluster(vecs_by_key[k], cents)
        out[k] = names.get(lab, "其他")
        cid_of[k] = lab

    seq["trees"][scope] = {
        "leaves": n_now,
        "model": ccfg["embedding_model"],
        "dim": ccfg["dim"],
        "method": used_method,
        "seed": ccfg["seed"],
        "assign": {k: cid_of[k] for k in keys},
        "names": {str(cid): names.get(cid, "簇%d" % cid) for cid in names},
        "centroids": {str(cid): [round(x, 6) for x in cents[cid]] for cid in cents},
        "built": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    seq.setdefault("enabled", True)
    state["cluster"] = seq
    _save_state(kb_root, state)
    LAST_STATS["recomputed"] = True
    LAST_STATS["clusters"] = len(set(out.values()))
    return out


def _absorb_noise(labels, vecs):
    groups = {}
    for i, lab in enumerate(labels):
        if lab >= 0:
            groups.setdefault(lab, []).append(vecs[i])
    if not groups:
        return labels
    cents = {cid: centroid(v) for cid, v in groups.items()}
    out = list(labels)
    for i, lab in enumerate(labels):
        if lab < 0:
            out[i] = _nearest_cluster(vecs[i], cents)
    return out


def _nearest_cluster(vec, cents):
    best, bj = -2.0, None
    for cid, c in cents.items():
        if not c:
            continue
        s = cos(vec, c)
        if s > best:
            best, bj = s, cid
    return bj


def _centroids_of(prev, vecs_by_key):
    cents = {}
    raw = prev.get("centroids") if isinstance(prev.get("centroids"), dict) else {}
    for k, v in raw.items():
        if isinstance(v, list) and v:
            try:
                cents[int(k)] = [float(x) for x in v]
            except (TypeError, ValueError):
                continue
    if cents:
        return cents
    # 老状态没存质心：用上次分配 + 现有向量现场算
    acc = {}
    for k, lab in (prev.get("assign") or {}).items():
        if k in vecs_by_key:
            acc.setdefault(int(lab), []).append(vecs_by_key[k])
    return {cid: centroid(v) for cid, v in acc.items()}


def _persist_trees(seq, kb_root, scope, keys, out, names, ccfg, reused):
    state = _load_state(kb_root)
    cur = state.get("cluster") if isinstance(state.get("cluster"), dict) else {}
    trees = cur.get("trees") if isinstance(cur.get("trees"), dict) else {}
    rec = dict(trees.get(scope) or {})
    nm2cid = {v: k for k, v in (names or {}).items()}
    rec.update({"leaves": len(keys),
                "assign": {k: (int(nm2cid.get(out[k], 0)) if str(nm2cid.get(out[k], 0)).isdigit() else 0)
                           for k in keys},
                "names": {str(nm2cid.get(v, v)): v for v in set(out.values())},
                "reused": bool(reused),
                "model": ccfg["embedding_model"], "dim": ccfg["dim"],
                "built": time.strftime("%Y-%m-%dT%H:%M:%S")})
    trees[scope] = rec
    cur["trees"] = trees
    cur.setdefault("enabled", True)
    state["cluster"] = cur
    _save_state(kb_root, state)


def tree_state_cluster(kb_root):
    """给 `kb status` / 自检看用的只读快照。"""
    st = _load_state(kb_root)
    c = st.get("cluster")
    return c if isinstance(c, dict) else {}
