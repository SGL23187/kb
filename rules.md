# 知识沉淀规则（原子笔记 + 聚合树）

> 一句话：**写的时候只管写原子笔记，组织是算出来的，人只读根规则和 `HOT.md`。**

## 为什么不按"逐级上浮的文档"来做

线性分层（记录 → 服务文档 → 系统文档 → 根文档）有三个硬伤：层是死的（靠人判断归属）、
上浮靠人（不推就烂在底层）、没有容量概念（根文档会无限膨胀）。

## 现在的结构

```
/data/Knowledge/
├── leaves/      原子笔记：一条一件事，只追加（真相层，唯一的写入点）
├── index.json   确定性索引（机器用，人别读）
├── tree/        聚合节点：按标签分桶、扇形 ≤5、深度 ≤3（每次 build 重建）
├── HOT.md       有界热点榜：最多 12 条（人只读这里）
├── cold/        衰减归档：低影响 + 120 天没被引用 → 移出视野，仍可 query
├── promoted/    已写进人工文档的原件（保留溯源）
└── ledger.json  哪个键已经写进哪个文档（防止重复提醒）
```

**类比**：`leaves` 是数据页，`tree` 是索引页（B/M 树），`HOT` 是缓存。
它们都是**可丢弃重建**的——组织信息不落盘，只有事实落盘。

## 一条笔记长什么样

```markdown
---
id: k-a1b2c3d4
title: 改名时目标目录已存在 → mv 变成"移入"
date: 2026-11-29T01:33:00+08:00
scope: system          # service | system | global
impact: high           # low | med | high
key: mkdir-mv-trap     # 同类问题的稳定键（复发统计）
tags: [filesystem, migration]
---
## 事实
...
## 证据
...
```

`key` 是复发计数的依据，也是 promote 的抓手。

## 排序（HOT 怎么算）

```
分数 = 影响(1/2/3)×3 + 范围(service+0/system+2/global+3) + 复发加成(最多+6) + 被引用(最多+3) + 新鲜度(最多+3)
```

`HOT.md` 只留前 12 条。**这就是"重要信息自动浮上来"的机制**——不需要任何人记得去上浮。

## 三种日常动作

```sh
# 1) 干完活：写一条笔记（AI 每次都做）
python3 kb.py new --title "..." --key mkdir-mv-trap --scope system --impact high --tags filesystem

# 2) 重建索引/树/热点（cron 每 30 分钟自动跑，也可手动）
python3 kb.py build

# 3) 要用知识时：不问"文档在哪"，直接问
python3 kb.py query 挂载
python3 kb.py context --service music     # 给 AI 的上下文包
```

## 写进人工文档（唯一路径）

```sh
python3 kb.py promote --key mkdir-mv-trap --to /data/DOC/conventions.md
```

- 只有 `promote` 能改 `/data/DOC/*` 和 `/data/README.md`；
- 写进去之后，`ledger.json` 记账，`HOT.md` 里标注"已沉淀"，不会重复提醒；
- **默认不归档**：leaf 留在 `leaves/`，继续进树、继续被 `kb pack` 读到、继续参与复发计数。
  需要"原件离开 leaves/"的显式加 `--archive`，才会 `shutil.move` 进 `promoted/`。
  （2026-12-08 之前是无条件归档，会让笔记从树里消失，属于缺陷，已改。）

## CI 闸门

| 时机 | 动作 | 失败后果 |
|---|---|---|
每 30 分钟 | `kb.py build && kb.py check` | 写 `/log/kb-*.log`，笔记格式错/疑似密钥会被点名 |
提交代码前 | 仓库 `.githooks/pre-commit` | 改了代码但没更新 `CHANGES.md`/`docs/` → 拒绝提交 |
每天 04:17 | `kb.py build` | 重建索引与热点 |

## 三条铁律

1. **只往 `leaves/` 写**，别去改 `tree/`、`HOT.md`（它们会被覆盖）。
2. **一条笔记一件事**，`key` 相同才算复发。
3. **不写密钥**（`check` 会点名；一律进 `console/secrets.json`）。

## 2026-11-29 增补：借用 AOCI 的三件事

### 1. 工件绑定（变化检测）

```yaml
artifact: tools/nas/music/music_server.py   # 仓库相对路径，或 NAS 绝对路径
fingerprint: ca955328954bac14                # kb.py stamp 写入
```

- `kb.py stamp` 重算并写回指纹（在工件所在机器跑）；
- `kb.py check` 比对：不一致 → `⚠ 待复核`；绑定的是仓库文件而本机没有仓库 → `? 未校验`（**不是**缺失）；
- 出现在 `HOT.md` 的「状态」列。

**为什么要它**：没有变化检测的笔记会静默过期——这是 AOCI 最值得抄的一点。

### 2. leaves 进仓库（权威副本）

```
仓库 docs/kb/leaves/    ← 权威，git 版本化，可 diff/回滚/换机
NAS  /data/Knowledge/leaves/   ← 镜像，供 cron rebuild 与运行时读取
```

同步：`pwsh -File tools/kb/sync.ps1`
（推送 leaves → NAS 重建 → 回拉 `HOT.md`/`index.json`/`tree/` 进仓库）

### 3. 整份索引（上手用）

```sh
python3 kb.py context --whole     # 按 影响 → 范围 → 新鲜度 排序列出全部条目
```

`HOT.md` 解决"现在该看哪几条"，`--whole` 解决"我刚来，这系统是什么"。

### 分工不变

| 场景 | 用哪个 |
|---|---|
每次动手前 | `kb.py context`（根规则 + HOT 12 条） |
接手上手 / 复盘 | `kb.py context --whole` |
查具体事实 | `kb.py query <词>` |
要写进人工文档 | `kb.py promote --key ... --to /data/DOC/xxx.md` |

---

## 2026-12-08 增补：预算驱动读取（层数与 token 上限都可配置）

### 一句话

**读取层数和每层 token 上限都是配置项；树的深度不设限。预算没满就继续往下读，满了才停，
并且停下的地方一定写着"下一步去哪"；真的撑满了，`kb build` 会自动把大节点往深里拆（压深重构）。**

### 为什么不是"固定三层"

- 固定层数把"结构深度"和"读取预算"混成一个东西：库小了浪费额度，库大了第三层就被截断，
  而截断又是静默的——读者不知道还有多少没看。
- 现在：**结构深度**由内容自己决定（节点内条目 ≤ `page_capacity` 就停，否则按维度继续往下分），
  **读取层数**由 `read_layers` 决定，每层是一段独立预算的切片，`R2..Rn` 承接上一层的队列继续铺。

### 结构：自适应分桶森林

```
域 → 簇 → 键 → 月 → 影响 → （装得下就停）
```

- 每一级用一个维度分桶，`pick_split()` 从当前维度往后试，跳过"拆出一堆单例"的维度；
- 每级扇出 `fanout`（默认 5），溢出不再压成一个扁平"其他"，而是合成一个**还能继续往下拆**的节点；
- 域数超过 `max_domains`（默认 16）时尾部合成 `其它`，`其它` 同样继续往下拆；
- 单个节点内的条目 ≤ `page_capacity`（默认 12）就不再分——这是"页"，不是"层"。

### 读取：预算驱动的广度优先

| 层 | 内容 | 预算（balanced） |
|---|---|---|
| R1 | 根规则路径 + 域索引 + HOT 12 | 3 000 |
| R2..Rn | 承接上一层队列，按分数广度优先继续铺节点；铺满再补叶子标题 | 16 000 / 90 000 … |

- 结构优先：先铺节点行（一行 ≈ 30–45 tok，带 `kb pack --node <路径>`），有余量再铺叶子标题（一行 ≈ 54 tok）；
- 每段末尾二选一：`结构全部装下（到第 N 层…）` 或 `预算满：… 下一步：kb pack --node <路径>`；
- `kb pack --node <路径>` 是一条可无限续的下钻链，`--full` 取该子树全文；
- 任何一层都不会越过自己的上限（`Budget` 行级记账 + `fit()` 预留说明文字的空间）。

### 压深重构（预算撑满才发生）

`kb build` 渲染一次读取包，若任意一层的用量 ≥ `restructure_at`（默认 0.95）：

1. `page_capacity` 减半（12→6→4，下限 4），`max_depth` 抬到 9；
2. 重新分桶 → 大节点被拆成更多更深的小节点，同样的预算能装下更多"入口"；
3. 结果写进 `docs/kb/.tree-state.json`，`kb pack` 下次自动继承，不会出现"build 用的树和 pack 用的树不一样"。

实测（300 条合成库、上限 12k）：页容量 12→6→4，树节点 84→152，结构深度 2→3，R1/R2 均在 98% 附近停住并给出 `--node` 入口。

### 配置（`.kb/config.json`）

```json
{
  "kb": {
    "root": "docs/kb",
    "rootDocs": ["AGENTS.md"],
    "context": {
      "preset": "balanced",
      "read_layers": 3,
      "max_tokens": 300000,
      "layer_budgets": {"R2": 24000},
      "autobuild": true,
      "output": "CONTEXT.md",
      "max_domains": 16,
      "fanout": 5,
      "page_capacity": 12,
      "max_depth": 8,
      "restructure_at": 0.95,
      "hot_rows": 12,
      "snippet_chars": 48,
      "domains": {"tv": ["tv", "tvos", "android"], "nas": ["nas", "smb", "nginx"]}
    }
  }
}
```

- `read_layers`：读取层数（1–12）。多于预设长度时按上一层 2 倍续；
- `layer_budgets`：按键覆盖某层（`R2` / `L2` / `2` 都认），也可直接给数组；
- `max_tokens`：所有层之和的硬上限，越界等比缩（层有最小预算，缩不动时如实抬高上限并在输出里写明）；
- `page_capacity` / `max_depth` / `fanout` / `max_domains`：结构形状；
- `restructure_at`：触发压深重构的用量比例。

### 命令

```sh
kb budget                        # 层数 / 预算阶梯 / 结构规模 / 各层实测
kb pack                          # R1..Rn 逐层加深 → stdout（受配置约束）
kb pack --check                  # 各层 PASS/FAIL（CI 可用）
kb pack --layers 5               # 临时改读取层数（越界仍受 max_tokens 约束）
kb pack --max-tokens 40000       # 临时改总上限（等比缩放，实测 4k 也能跑）
kb pack --node tv                # 锁定分支，从该节点继续往下铺
kb pack --node tv/其他 --full    # 取该子树全文
kb pack --key <键> --full        # 单键全文
kb build                         # 重建 index/tree/HOT/CONTEXT.md，必要时压深重构
```

### 预设阶梯（每层预算，可被 read_layers / layer_budgets 覆盖）

| 预设 | 阶梯 | 合计 |
|---|---|---|
| `lean` | 2k / 8k / 30k | 40k |
| `balanced`（默认） | 3k / 16k / 90k | 109k |
| `full` | 4k / 32k / 264k | 300k |

---

## 2026-12-08 增补二：两棵树（认知在上，代码垫底）

### 铁律

**概念与认知高于任何代码。代码只留在最底层或倒数几层。**

### 结构

```
concept 树：概念 / 原理 / 机制 / 认知 / 理论 / 推导 / 直觉 / 数学      ← 永远先读
impl   树：实现 / 代码 / kernel / cuda / torch / 工程 / 调参 / 部署     ← 只垫最后一层，默认只给索引
```

- 分类：`kb.context.concept_tags` / `impl_tags` 命中即归树；都没命中归 `default_tree`（默认 concept）。
- 渲染顺序由代码保证，不靠自觉：R1 先印概念树的根，中间各层只推进概念树；到 `read_layers` 的最后一层才给实现树（并给它留 55% 层预算，概念收尾占 45%）；概念树提前铺完时实现树可以提前进当层。
- 实现树里的正文永远要显式索取：`kb pack --node <impl 路径> --full`。
- 落盘：`docs/kb/tree/concept/**.md` 与 `docs/kb/tree/impl/**.md`，两棵树各自独立分桶、独立 `page_capacity`。
- 关闭开关：`split_trees: false` → 合成一棵 `all`（不推荐；只在纯工程库或临时对比时用）。

### 为什么值得单独一层结构

代码是可替换的实现细节，概念是能迁移走的东西。混在一棵树里，检索会用"哪个函数/哪个参数"的噪音盖住"为什么这样设计"；
学习密度高的领域（大模型尤其）必须先把心智模型立起来，再让代码挂在该模型下面——
两棵树把"读多少代码"变成一次显式选择，而不是默认灌满上下文。

### 用法

```sh
kb budget                        # 分别打印 树 concept / 树 impl 的域·节点·条数·深度
kb pack                          # 概念树在前，实现树在最后（索引）
kb pack --node <概念路径>          # 只在一个概念分支里往下
kb pack --node <impl 路径> --full  # 落地细节（正文）
kb new ... --tags "概念,attention"     # 归概念树
kb new ... --tags "实现,cuda,kv-cache" # 归实现树
```

## 2026-12-08 增补三：promote 的区标记渲染

### 一句话

旧的 `promote --key` 一次只产出一行 bullet；要给一篇人工文档同时铺一组 key 的完整段落，
用区标记渲染：在文档里放一对标记，`promote` 把两标记之间的内容整段替换掉。

### 新参数

```sh
kb promote --to <文档> --block <区名> --keys k1,k2,k3 [--dry-run] [--archive]
```

- `--block` 与 `--key` 互斥；
- `--block` 必须同时给 `--keys`；`--keys` 只允许配 `--block`；
- 违反任一条 → `exit 2`，stderr 一行说明。

### 标记语法

```html
<!-- kb:begin <区名> -->
（这一段由 kb promote 整段替换，不要手写内容）
<!-- kb:end <区名> -->
```

标记必须成对、begin 在 end 之前，且不嵌套。标记自身永远保留，只换中间。
找不到成对标记时不写文件，`exit 2`，stderr 打印两行提示让调用方自己决定插在哪。

### 渲染格式（一个 key 一段，段间空一行）

```
#### <title>
`<key>` · impact=<impact> · recurrence=<复发次数> · <date>

<正文原文，原样输出>

```

- 多个 key 严格按 `--keys` 里给出的顺序；
- `recurrence` 是同键 leaf 条数（与 `prepare_leaves` 的 `key_counts` 同一口径）；
- `date` 取 leaf 前置元数据里的 `date`，**不取当前时间**。

### 幂等保证

同一文档 + 同一组 key 连跑两次，第二次写出的字节与第一次完全一致。
依据是第 7 条：日期来自 leaf 的 `date`；区之间是整段替换而不是追加，
所以不存在"跑两次两段"的问题。

### 默认不归档

不加 `--archive` 时 leaf 留在 `leaves/`：继续进树、继续被 `kb pack` 读到、复发计数继续累计。
`--archive` 才把 **`--keys` 里点到的那几个 key** 的全部 leaf 移进 `promoted/`
（其它 key 不动）。旧的 `--key` 单键路径同样默认不归档，只有 `--archive` 才归档。

### 缺 key / 缺标记

| 情况 | 行为 | 退出码 |
|---|---|---|
| 某个 key 在 `leaves/` 里不存在 | 不中断，在该位置输出一行 `> 缺笔记：<key>`，其余 key 正常渲染；stdout 汇总里点名 | 0 |
| 文档里没有成对标记 | 不写文件，stderr 两行提示 | 2 |
| 参数组合非法 | 不写文件，stderr 一行说明 | 2 |

### `--dry-run`

只把渲染结果打到 stdout：不写目标文档、不动 `ledger.json`、不动 `leaves/`。
用来先看排版再落笔。


## 2026-12-08 增补四：promote 渲染的标题降级

### 问题

`render_block` 把 `leaves/*.md` 的正文原样拼进人工文档。叶子习惯用 `## 事实` / `## 证据`
分段，promote 进 `AGENTS.md` 这类文档后，这些二级标题会插进宿主的 `## 7. 运行模式` 层级中间，
把目录结构打散。

### 规则（`kb.py` 的 `downgrade_headings`）

| 输入 | 输出 | 说明 |
|---|---|---|
| `## 事实` | `**事实**` | 正文里 1~6 级标题统一降成加粗独立行，不保留层级 |
| `#### 更深的标题` | `**更深的标题**` | `####` 及以下同样只留加粗 |
| ``` 或 ~~~ 围栏内 `# 这是注释` | 原样保留 | fenced block 内部不算标题（注释 / shebang / shell 片段） |
| `#### <leaf title>` | 不动 | block 自己的结构标题由 `render_block` 生成，不属于正文 |

- 先跑 fenced 状态机（``` / `~~~`，按字符与长度配平，收尾行后面不许再跟内容），再处理标题行。
- 标题行识别：0~3 空格缩进 + 1~6 个 `#` + 空格或行尾；4 空格以上是缩进代码块，不动。
- 收尾 `#`（`## 事实 ##`）按 CommonMark 去掉；空标题（只有 `##`）原样保留，不留悬挂加粗。
- 降级后经 `collapse_blank_lines` 把连续空行合并成一个：标题补的上下空行会与原有空行叠成双空行，
  不合并就到不了不动点，第二次 promote 字节会变。

### 幂等

降级输出是不动点：标题行坐标必然被替换成 `**文字**`，第二遍进来已不是标题行，输出不再变化。
`collapse_blank_lines` 保证空行节奏稳定。所以同一 block 连跑两次，逐字节相同（日期本就来自 leaf 的 `date`）。

### 自检（`.selftest/run.ps1`，新增 3 组共 13 项断言）

| 组 | 断言 |
|---|---|
| `render-heading-downgrade` | 造 `## 事实` / `### 细节` / `#### 更深` 叶子 → 区内出现 `**事实**` `**细节**` `**更深的标题**`；区内除 `#### <title>` 外无任何行首标题；加粗行上下各一空行 |
| `render-fenced-preserved` | 反引号与波浪号两种围栏内的 `# 这是注释` 原样保留；围栏外的 `## 事实` 仍降级；围栏标记不丢 |
| `render-block-idempotent` | 连续两次 promote exit0；去时间戳行后逐字节相同；原始文档 SHA256 也相同 |

红→绿已验证：把 `downgrade_headings` 改成直接返回原文，10/11 组立刻 FAIL（`stray=4 ## 事实 | ### 细节 | #### 更深的标题 | ## 证据`），
恢复后 30/30 PASS。
## 2026-12-08 增补五：自动注入切片渲染（KB-AUTOLOAD.md）

### 它是什么

`kb build` 除了刷新 `CONTEXT.md`，还会额外产出一份 **体积硬受限** 的注入切片（默认 `KB-AUTOLOAD.md`），
专供 DSH 的 `agent-instructions` 自动注入通道使用（会话开始与每次 compact 后重注入成 durable user message）。

两份文件的分工是**读者不同**，不是内容不同：

| 文件 | 读者 | 体积 | 谁控 |
|---|---|---|---|
| `CONTEXT.md` | 人 / 手工 `kb pack` | 可到 300k token | `kb.context.preset` / `read_layers` / `layer_budgets` |
| `KB-AUTOLOAD.md` | DSH 自动注入 | **硬顶 65536 字节**（DSH 单文件读取上限） | `kb.context.autoload.max_tokens` / `max_bytes` |

超过 65536 字节的候选文件会被 DSH **整文件丢弃**，所以它必须有自己的一套小预算，不能借用 `CONTEXT.md` 的。

### 配置（`.kb/config.json` 的 `context.autoload`，全部可选）

```json
"autoload": {
  "enabled": true,
  "path": "KB-AUTOLOAD.md",
  "layers": 2,
  "max_tokens": 8000,
  "max_bytes": 60000
}
```

| 字段 | 默认 | 含义 |
|---|---|---|
| `enabled` | `true` | 关掉就不生成；`CONTEXT.md` 不受影响 |
| `path` | `KB-AUTOLOAD.md` | **相对项目根（`KB_REPO`）**，不是 `KB_ROOT`；显式写了就照用，绝对路径也认 |
| `layers` | `2` | 渲染 R1..R{layers} 切片，1~12 收敛 |
| `max_tokens` | `8000` | token 硬顶，地板 120；层内靠现成的 `Budget` 生效 |
| `max_bytes` | `60000` | 字节硬顶，内部再夹到 `65536-1536`，永远留在 DSH 上限以内 |

### 产物结构

```
<!-- kb:autoload 自动注入切片：本文件由 kb build 生成，勿手改。配置见 .kb/config.json 的 context.autoload -->

# 知识库自动注入（R1..R{layers}）

> 生成时间 / 叶子数 / 实际用量 tok（上限）/ 文件 N 字节（上限）

## R1
<现有 R1 切片>

## R2
<现有 R2 切片>

结构全部装下（R1..R2）      ← 没触顶时
预算满（token 上限 200）：继续读请用 kb pack --node <路径> 或 kb pack --key <键> --full   ← 触顶时
```

- **复用不重写**：新增 `render_layers(layers, budgets, leaves=None)` 把 `render_read()` 包一层，
  `CONTEXT.md` 与 `AUTOLOAD.md` 走的是同一套 `render_r1` / `emit_layer` / `Budget`，不存在第二份渲染逻辑。
- 每层的预算顺着 `PRESETS` 梯子等比缩到 `max_tokens`，每层地板 120 tok。
- **槽位标签全复用**，不自造新变量：`budgets`→`cfg["budgets"]`、`n`→`read_layers`、`cb`→`Budget`。
- 首行标记 `<!-- kb:autoload ... -->` 固定第一个字节，`autoload-exists` 认它。
- 触顶结论行**必须保留**：字节裁到最后连头部都放不下时，先牺牲头部保结论行——因为"下一步给谁"比"这是什么"更值钱。
- 原因写法固定：`token 上限 {max_tokens}` / `字节上限 {max_bytes}`，两者同时触顶用 ` · ` 连接。

### 字节顶的三条硬规矩

1. **按 UTF-8 实际编码长度算**（`len(s.encode("utf-8"))`），不是 `len(str)`——中文一字 3 字节，按字符算会越界 3 倍。
2. **绝不在多字节字符中间切断**：`clip_utf8()` 先整行丢（保结构），一行都放不下才 `_clip_chars()` 按字符退，永不按字节退。
3. **结论行先占位再裁正文**：`reserve = 结论行字节 + 头部字节 + 8`，正文只拿剩下的；占位符 `(ACTUAL)` 事后回填，
   回填撑大时继续退字符直到合规。

### 分节约定

每个 `## R{n}` 分节内部仍然遵守既有的 `预算满：… 下一步：…` 约定——那是 `render_read` 里 `tail` 那几行，
AUTOLOAD 不改它。文件末尾那行是**整份文件**的预算结论，两者层次不同：分节说"这层没铺完"，末行说"整个文件没装下"。

### 产物落点：必须在项目根（2026-12-08 补）

DSH 的 `agent-instructions` 候选文件只认**项目根下的文件名**——`files.ts:336-354` 是
`join(root, candidate)`，没有子目录拼接。所以 `docs/kb/AUTOLOAD.md` 这种位置**注入通道命中不了**，
生成得再对也等于没生成。

| 项 | 结论 |
|---|---|
| 默认 `path` | `KB-AUTOLOAD.md`（项目根，无子目录） |
| 不叫 `AUTOLOAD.md` 的原因 | 根目录候选名越通用越容易和别的项目撞名；加 `KB-` 前缀 |
| 相对 path 的解析基准 | **`KB_REPO`**（`.kb/config.json` 所在目录），由 `find_repo_root()` 给出——**不是 `KB_ROOT`** |
| 碰不到 `KB_REPO` 时 | 退回 `KB_ROOT` 的上一级目录（`docs/kb` → 项目根） |
| 向后兼容 | 配置里显式写了 `path` 就照用，旧配置（含 `docs/kb/AUTOLOAD.md`）行为不变 |
| 父目录 | 写盘前 `os.makedirs(exist_ok=True)`；根目录本来就存在，子路径也顺手建好 |

实测（包装器 `kb.ps1 -C <临时库> build`）：

- 不写 `path` → `<临时库>/KB-AUTOLOAD.md`，`docs/kb/` 下不再生成
- 显式 `path: docs/kb/AUTOLOAD.md` → `<临时库>/docs/kb/AUTOLOAD.md`（相对项目根解析，兼容旧配置）
- 自定义 `path: out/KB-AUTOLOAD.md` → `<临时库>/out/KB-AUTOLOAD.md`，父目录自动创建

### slug 保留 CJK（2026-12-08 修）

`cmd_new` 的 slug 生成原先是：

```python
slug = re.sub(r"[^A-Za-z0-9]+", "-", a.title.encode("ascii", "ignore").decode())[:40].strip("-") or "note"
```

先 `encode("ascii", "ignore")` 把非 ASCII 全**丢弃**，全中文 title 的 slug 一律为空，
文件名退化成 `YYYYmmddTHHMMSS-note.md`。改成：

```python
slug = re.sub(r"[^\w]+", "-", a.title, flags=re.UNICODE)[:40].strip("-") or "note"
```

| title | 改前 slug | 改后 slug |
|---|---|---|
| `全中文标题测试` | `note` | `全中文标题测试` |
| `注意力是在为每个位置算加权平均` | `note` | `注意力是在为每个位置算加权平均` |
| `MoE 三段驻留的调参规律：cache 有天花板` | `MoE-cache` | `MoE-三段驻留的调参规律-cache-有天花板` |
| `Emoji 🚀 测试` | `Emoji` | `Emoji-测试` |
| `a+b c` | `a-b-c` | `a-b-c` |
| `###` / `---` / 全空白 | `note` | `note`（纯标点仍然回落 `note`，正确） |

- `\w` 在 `re.UNICODE` 下包含 CJK 与下划线；`：`、`+`、空格、emoji 都归并成 `-`，不会留下空 slug。
- 只影响**新建**的笔记：已存在文件名不重命名、不改写。参照库里现存的 `-note.md` 数 = **0**（此前已被清理），历史受害者不追溯。

### 自检（`.selftest/run.ps1`，我这边新增第 13 组 5 项 + 第 15 组 1 项）

| 组 | 断言 |
|---|---|
| `autoload-exists` | `kb build` 后产物存在，首行含 `kb:autoload` |
| `autoload-at-project-root` | 产物落在**项目根**：父目录 == `KB_REPO`，路径不含 `docs/kb`，旧位置 `docs/kb/AUTOLOAD.md` 不再生成 |
| `autoload-respects-layers` | `layers:1` 只含 `## R1`、不含 `## R2`，标题行是 `（R1..R1）`；`layers:2` 两者都有 |
| `autoload-respects-max-tokens` | `max_tokens:200` → 末行含 `预算满` + `kb pack --node` + `token 上限 200` |
| `autoload-respects-max-bytes` | `max_bytes:500` → UTF-8 字节数 ≤ 500 + 末行字节数；末行含 `字节上限 500`；`python -c "open(...,encoding='utf-8').read()"` 不抛异常 |
| `slug-cjk-preserved` | 造一条全中文 title（带 `：`、`+`、空格）→ 新文件名**不含** `-note.md`、含 CJK 字符、不含 `：`/`+`/空格 |

自检库的做法：`KB_REPO` 指到 `.selftest/tmp/al`，配置写在 `al/.kb/config.json`，
默认 `path` 是项目根的 `KB-AUTOLOAD.md`，因此落在 `al/KB-AUTOLOAD.md`；库体只从参照库**复制**叶子，写入全在临时目录，
参照库本身零改动，跑完 `Remove-Item $Base -Recurse -Force` 一并清掉。

红→绿已验证（两次）：

1. 把 `kb.py` 换成加 AUTOLOAD 之前的 `kb.py.bak2` → 第 13 组 4 项全 FAIL、`PASS=30 FAIL=4`。
2. 把 `kb.py` 换成只改路径/slug 之前的 `kb.py.bak3-render` → 6 项 FAIL、`PASS=30 FAIL=6`
   （`autoload-at-project-root` 报 `at=<空> oldGone=False`，`slug-cjk-preserved` 直接复现
   `20261208T172928-note.md`）。

换回现在这版即全绿。总数随并行改动浮动，以实测为准：

| 时点 | 总数 | 说明 |
|---|---|---|
| 本组改动前 | 34/34 | 只有第 13 组 4 项 |
| 加 `autoload-at-project-root` + `slug-cjk-preserved` | 36/36 | 我的净增 2 项 |
| 并行接入 `kb_index`（mixret）后再跑 | **46/46** | 他新增第 14 组 10 项；我把自己那项从 `14` 改成 `15` 避免撞号 |

**组号撞车**：`slug-cjk-preserved` 一开始也编在 `14`，与 mixret 的 `14 reindex-*` 同名，
虽然共用一个 `Check` 计数器不影响 PASS/FAIL，但报表会混。已统一改成第 15 组。
并行期改自检脚本要**先 grep 组号再用**，别假设下一个号是空的。
### 已知坑

| 坑 | 现象 | 绕法 |
|---|---|---|
| 按字符数裁 | 中文文件实际字节 ≈ 3× 字符数，65536 一撞就整文件被丢 | 一律 `len(s.encode("utf-8"))` |
| 字节顶形同虚设 | 截断后 `open(..., encoding='utf-8')` 抛 `UnicodeDecodeError` | `clip_utf8` 只按整行或整字符退 |
| 尾部结论行被裁掉 | 文件不越界了，但"下一步"没了 | 先 reserve 结论行，再裁正文 |
| PowerShell `.Contains` | 中文字面量断言假 FAIL（ordinal 比较 + 控制台编码） | 断言一律用 `-match` 正则，别用 `.Contains` |
| 只读参照库被写 | 参照库根目录冒出 `KB-AUTOLOAD.md` 生成物 | 自检一律把 `KB_REPO` 换到临时库再 build |
| 产物落进 `docs/kb/` | DSH 注入通道命中不了（候选名是 `join(root, name)`，只认项目根文件名） | 默认 path 固定为项目根的 `KB-AUTOLOAD.md`，不带子目录 |
| 相对 path 按错基准解析 | 写到 `docs/kb/KB-AUTOLOAD.md`，看着"生成了"其实注入不到 | 相对路径一律按 `find_repo_root()`（`KB_REPO`）解析，不用 `KB_ROOT` |
| 全中文 title 的 slug 为空 | 文件名退化成 `YYYYmmddTHHMMSS-note.md`，一眼看不出内容 | slug 用 `[^\w]+` + `re.UNICODE`，保留 CJK；纯标点/空 title 才回落 `note` |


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

### 另一个坑：`notes_fts.key` 的写入口径必须与 `notes.document_id` 一致

一次实测发现 `notes=48` 而 `notes_fts=52`。根因：`upsert_note` 写入 FTS 时 `key` 列存的是
**纯 key**，而 `delete_note` 按 **`document_id`（key@文件）** 去删 —— 两边口径不一致，
FTS 行永远删不掉。叶子改一次名，旧 FTS 行就永久留在表里，检索结果里会出现幽灵命中。

修法三层，缺一层都不稳：

1. 写入：`notes_fts.key` 存 `document_id`（删除侧本来就是按它找）；
2. `--full` 前先 `purge_fts()` 清空，不让历史孤儿被继承；
3. 每次 reindex 收尾 `sweep_orphans()`：`notes` 里没有的 `document_id`，FTS/倒排里也删掉。

自检 `reindex-fts-no-orphan` 断言的是**不变式**而不是行数：
`notes_fts.key ⊆ notes.document_id` 且两侧行数相等。
只断行数不够——`sweep_orphans` 兜底会把孤儿扫掉，行数看着对，写入口径的 bug 仍潜伏。
注入"FTS 存纯 key"的变异实测：不变式 `BAD 2 0` 转红，修复版 `SAME 2 2`。

教训一句话：**同一份数据的"写"和"删"必须用同一个键**，否则错的那一半不会报错，只会慢慢长毛。

两棵树（concept/impl）的 `tree` 列也有同样的"按 key 落"设计：树只取决于 tag/impact/scope，
同 key 的多条叶子必然同树，所以在 key 上落一份即可（`set_notes_tree()`）。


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

---

## 2026-12-19 增补七：动机、调用场景与写作规范（随 kb init 注入 AGENTS.md）

### 为什么必须有这类内容

以前只告诉 Agent “有 KB / 可以调用”，却没有解释什么时候值得调用、查到什么算够、为什么必须写回。零上下文 Agent 不会仅因接口存在就产生动机。它是为已有项目工作的接手者设计的：**少重复踩坑、少走错节点，让下一次判断有据可依**。所以规则的源头不只是命令，还要有动机、典型场景与可观察的结果。

### KB 由三层信息组成

- **根规则（项目根 AGENTS.md）**：动机、自动触发的情形、最小调用方法、写回要求。它是路标，不塞各模块详细参数。
- **聚合节点**：`kb pack --node <路径>` 从 R1 域索引逐层下钻，节点说明该类问题去哪读；预算末行说明下一步入口。
- **原子笔记 leaves**：`kb pack --key <键> --full` 取全文。事实、证据、适用条件与未验证边界在这里，以源码、运行观测和测试校准。

### 初始化注入契约

- 可维护模板：`AGENTS.template.md`（与 `rules.md` 同目录）。`kb init` 把它写入目标项目根 `AGENTS.md`，用 `<!-- kb:guidance:begin -->` / `<!-- kb:guidance:end -->` 包成受管块。
- 新建项目：自动创建 AGENTS.md（或给已有文件追加），并把 `AGENTS.md` 记入 `.kb/config.json` 的 `rootDocs`，随后 build 并建检索索引。
- 已有 AGENTS.md：只追加/更新受管块；块外规则、换行风格和 UTF-8 BOM 保留。标记残缺或重复时不写入并报错。重复初始化字节不变。
- 已有 KB 仓库再次 `kb init`：只刷新受管块，不重写它的配置；所以升级模板后可在已有项目主动运行 `kb init` 获取新规约。`--force` 仍是重建配置的旧行为，不应在含自定义配置的项目上盲用。
- 模板或受管块变化后，重新跑 `kb init` 即可幂等更新；不要手改块内当作长期维护，直接改模板。

### 调用规则要写成可识别的情形

- 接设备/服务/复用能力：先查连接路径和前置条件，别凭经验直接试。
- 修同名功能：先看链路边界与输出，避免改错模块。
- 重提旧方案、复发故障或接手续做：先查已有原因、否决依据和证据日期。
- 查询先 `kb query <关键词>` 或看已注入的热点，再按 key/节点下钻；够了就停。未命中如实说明，再读当前源码/运行，不将不同项目或历史版本结论当现状。

### 写 KB 的必备推理链

往后所有重要笔记（至少通过 CLI 默认模板新建的笔记）都要能解释：

1. **Why / 动机与适用**：为什么这个需求、问题或边界会出现；不做会重复付出什么代价；什么情形下复用或重读。
2. **读与做**：实际从哪些入口、源码、失败与观测读清；改了什么、怎样验证；留下日期、环境、输入和结果。不要写“已验证”却没有任何真实动作。
3. **Need / 要守住什么与当前机制**：用 Why → Need → Mechanism 写清约束、目标与现在的实现；哪里只推演过、哪里未验证，不外推。
4. **Alternatives / 为什么不采用别的**：比较过的方案、放弃理由与代价；实际失败与被否决的候选要和未试过的猜测分开。

写成可独立理解的原子笔记；详情放节点/叶子，根只路由。写完跑 `kb build` 刷新索引/HOT/上下文，并跑 `kb reindex` 让默认检索能命中。文章、实现细节与历史记录仍然遵循一条事实一处维护，不把整个对话流水账复制进 KB。

