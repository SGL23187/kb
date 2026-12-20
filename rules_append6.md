

## 2026-12-08 增补六：混合检索与 SQLite 索引

### 一句话

`kb query` 默认不再是"窗格字符串包含"，而是 **BM25(FTS5) + 向量 位 + pageRank 三路各取 top 50 → RRF(k=60) 融合**；
Markdown 仍是唯一真相，`docs/kb/.index/kb.sqlite` 是可丢弃索引，删了 `kb reindex --full` 重建。
`--lexical` 保留旧的字面行为，作为降级与对照组。

### 数据层：`docs/kb/.index/kb.sqlite`

| 表 | 存什么 | 备注 |
|---|---|---|
| `notes` | key/title/path/tags/scope/impact/note_date/tree/body_sha/**document_id**/vec | `key` 是给检索、打分、usage 用的逻辑键 |
| `notes_fts` | FTS5 虚拟表：title, key, tags, body, tree | `tokenize='unicode61 remove_diacritics 2'` |
| `edges` | (src, dst, kind) | `kind='leaf'` 是文档级（给 check），`kind='key'` 是键级（给 pageRank） |
| `tree_snap` | 树结构快照 | 只读旁路数据，不参与任何计算 |
| `usage` | (key, kind, count, last_at) | `kind='query'` 记命中；打分取"不限 kind 的总数" |
| `meta` | schema 版本 / FTS 模式 | 供降级判定 |

**`notes.key` 不是唯一键**：参考库里 `kb-context-layers` 有两条叶子（复发性笔记）。
所以"哪条叶子已入库"用 `document_id = key@文件名` 判定；只用 key 比对会让两条同 key 叶子
互相覆盖 `body_sha`，每次 `reindex` 都报 `changed=1`（这个 bug 实测过，见自检 `reindex-incremental`）。

### 中文切词：ASCII 保整 + CJK 切 bigram

unicode61 对 CJK 是**逐字切**（实测：`知识库` 不产生 `知识` 这个 token），BM25 效果差。
入库与查询**同一口径**过一遍 `cjk_tokenize`：

```
"知识库 kb.py" → ["知识", "识库", "kb.py"]
"读取协议：预算没满" → ["读取", "取协", "协议", "预算", "算没", "没满"]
```

- 连续 ASCII 串整段保留（`rule-read-protocol`、`kb.py` 不动，否则标识符会被切碎，键检索就废了）；
- 连续 CJK 串切 bigram，单字串保留自身（否则单字查询永远落空）；
- 注意 `str.isascii()` 对全角标点也返回 True，判"ASCII 词"必须用 `0x21 <= ord(ch) <= 0x7E`。

### AND-first + OR 回退

`fts_query()` 默认用 `AND` 连接 token：`"知识" AND "识库"`。
OR 会把只含"知识"的笔记一起拉进来（实测：`知识库` 的 OR 结果 5 条，AND 结果恰好 3 条，
3 条全是真正出现"知识库"的叶子）。AND 全落空时才回退 OR，与旧字面检索的退让顺序一致。

### FTS 列权重：`key=10 / title=4 / tags=2 / body=1 / tree=0.5`

这是本次要修的核心 bug：`kb query rule-read-protocol` 原来被**另一条笔记正文里提到该串**抢走首位。
实测（30 条背景语料的库）：

| 权重 | 真身 bm25 分 | 干扰项 bm25 分 | 真身位次 |
|---|---|---|---|
| `key=10`（设计值） | 4.27 | 3.81 | **1** |
| `key=1`（去掉加权） | 2.22 | 3.81 | 3 |

`key` 列只存**纯 key 字符串**（不拼 document_id），否则同一串在 FTS 里出现两次，加权被摊薄。

### pageRank

- 引用抽取：`[[key]]` 优先，其次是正文里出现的、**存在于库内的** key 串（`rule-xxx` 这类）；
  引用自己不算边；
- 标准库实现，**20 轮迭代、阻尼 0.85**，悬空目标不收分也不崩；
- 结果 **min-max 归一化**后参与 rank，只取 top 50 那一路。

### RRF 融合（k=60）

`score = Σ 1/(60 + rank)`，rank 从 1 起，三路（bm25 / vec / pr）各自算一次。
两路都 rank=1 时 `2/61 = 0.0327869`（自检里硬编码这个期望值，不用 `RRF_K` 变量自证）。

**向量路先占位**：`notes.vec` 留 NULL，`vec_put()` 是等嵌入服务就绪后的写入接口。
`notes.vec` 全空时自动降级 BM25-only，并印 `向量未建：跑 kb embed`。
占位期间**不拿哈希假向量冒充语义相似度**——那等于给检索塞噪声。

### 打分公式扩展

原：`impact×3 + scope + min(recurrence,6) + min(citations,3) + min(freshness,3)`。
新增 `min(hits,3)`，hits 来自 `usage` 表（不限 kind）。
**usage 表为空时该项恒 0**，所以兼容：改完前后 `kb build` 的
`HOT.md` / `index.json` / `CONTEXT.md` / `.tree-state.json` 去时间戳后逐字节相同（实测四项全 SAME）。

### 命令

```powershell
kb reindex [--full] [--dry-run]     # notes=N changed=M deleted=K edges=E；--dry-run 只报告
kb query <词> [--top N] [--tree concept|impl|all] [--lexical] [--explain]
```

- `--explain` 印 `bm25_rank / vec_rank / pr_rank / rrf_score`，缺的路显示 `-`；
- 每条结果多印一行 `key=<键>`，可直接喂 `kb pack --key <键> --full`；
- 命中写入 `usage(kind='query')`。

### 教训：可选模块 import 必须 `except Exception` 兜底 + 降级必须可见

本次事故：`kb.py` 里写的是 `except ImportError`，而并行开发的 `kb_cluster.py` 在**模块级**抛了
`NameError`（缺 `import re`）。`NameError` 不是 `ImportError`，兜不住 → **整个 `kb.py` 启动即崩，
`kb.ps1` 所有子命令全部不可用**，而首报的人看到的是"某模块报错"，完全联想不到 KB 全线停摆。

两条硬规矩：

1. 可选层一律 `except Exception as _e:`，把 `repr(_e)` 存进 `_kb_cluster_err`；
2. **不许静默降级**：`kb status` / `kb doctor` 必须印出走的是降级路径：

```
cluster   : 已禁用（kb_cluster 加载失败：NameError("name 're' is not defined")）→ 树退回启发式分桶
sqlite    : 45 条 · fts=fts5 · …\docs\kb\.index\kb.sqlite
```

降级提示要带**原始异常**（否则只剩"已禁用"，跟"未安装"分不清谁是故障）。
自检 `14 check-*` 之外，兜底本身用"副本里放一个必抛 NameError 的假模块"验证过：
坏模块下 `status` 仍 exit=0，并明确打印 `NameError(...)` 与退回路径。

### 另一个坑：小语料库测不出 FTS 权重

6 条笔记的库里，目标词只出现在 3~4 篇文档，FTS5 的 `bm25()` 在匹配集很小时 IDF 趋 0，
所有分数都打印 `0.0000`，**加权与不加权排序完全一样**。断言因此"看着绿，其实没测到东西"。
自检库必须先铺 30 条无关背景文档把语料撑到真实量级，权重才有区分度；
并且断言要落在 `bm25_rank` 这种**单路原始位次**上，不要落在 RRF 首位——
pageRank 的 `1/61` 加成足以补平 BM25 从 rank1 掉到 rank4 的损失，把缺陷掩盖过去。

### 另一个坑：`kb check` 的密钥误报

64 位 hex 被 `\b[0-9a-f]{32,}\b` 命中，公开的安装包 SHA-256 校验值被当成密钥。
**上下文豁免**：同一行出现 `SHA-256` / `SHA256` / `SHA1` / `SHA512` / `MD5` / `CRC32` /
`checksum` / `fingerprint` / `digest` / `hash` / `校验值` / `校验和` / `完整性校验` 任一，
就抹掉该行的纯 hex 再检查。

边界（实测 10/10 符合预期）：

| 输入 | 结果 |
|---|---|
| `SHA-256 <64hex>` / `checksum <64hex>` / `fingerprint <64hex>` | **clean**（豁免） |
| 裸 64hex，无上下文 | WARN |
| `sk-…` / `ghp_…` / `AKIA…` / `AIza…` / `glpat-…` | **WARN**（带前缀，永不豁免） |
| `sk-…` 与 `SHA-256 <64hex>` 同一行 | **WARN**（前缀模式先查，豁免管不到） |

所以 `PREFIXED_SECRETS`（`sk-` / `ghp_` / `gho_` / `github_pat_` / `AKIA` / `xox?-` / `AIza` / `glpat-`）
是独立一轮检测，排在 hex 上下文豁免**之前**；豁免只作用于纯 hex。

### 自检（`.selftest/run.ps1` 第 14 组，共 14 项）

| 断言 | 验的是什么 |
|---|---|
| `reindex-creates-db` | sqlite 存在，`notes` 行数 == leaves 文件数 |
| `reindex-incremental` / `reindex-idempotent` | 改一条 body → `changed=1`；再跑 → `changed=0` |
| `query-hybrid-key-line` | 每条结果含 `key=` 行（可直喂 `kb pack --key`） |
| `query-key-outranks-mention` | key 真身排第一，压过"正文提到同串"的干扰 |
| `query-lexical-fallback` | `--lexical` 与 `kb.py.bak3` 旧实现**逐字节一致** |
| `query-cjk-bigram` | `知识库` 召回正确且不被无关笔记抢先 |
| `query-rrf-explain` | `--explain` 含 bm25_rank/vec_rank/pr_rank/rrf_score |
| `pagerank-edges` | 互相引用 → 分数非均等 |
| `build-unchanged` | 两次 build 去时间戳后四项产物 SAME |
| `check-hash-context-exempt` / `check-prefixed-secret-still-warns` | 校验值豁免 / 真密钥仍报 |

红→绿验证：注入 8 类缺陷（`FTS_W_KEY` 拉回 1.0、CJK 逐字切、pageRank 均匀化、
去掉 rrf_score、`RRF_K` 改 1、增量判据只看 key、query 不写 usage、关掉 FTS），
**7/8 能稳定转红**；剩下的 `FTS_W_KEY` 一项说明"权重缺陷在 RRF 层面会被 pageRank 掩盖"，
所以改由 `bm25_rank` 单路位次断言接管（30 条语料实测 4.27 vs 3.81，权重 1.0 时真身掉到第 3）。
