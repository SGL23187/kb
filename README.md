# kb -- 本地知识库（原子笔记 + 聚合树 + 有界热点 + 分层上下文预算）

纯本地工具，不联网。同步到远端是另一件事（`tools/kb/kb_sync.py`）。

## 初始化会把 KB 协作契约写进 AGENTS.md

```sh
kb init --dir <项目目录>
```

`kb init` 会在项目根 `AGENTS.md` 注入受管的 KB 协作块：为什么有 KB、哪些任务要主动查、怎样查、写回时必须交代的动机/动手经过/机制与边界/取舍。模板是同目录的 `AGENTS.template.md`。已有 `AGENTS.md` 的自定义规则保持不变，只追加或更新 `<!-- kb:guidance:begin -->` 与 `<!-- kb:guidance:end -->` 之间的块。

- 重复运行 `kb init`（已有库时不需要 `--force`）只刷新这个受管块，不改写已有 `.kb/config.json`；内容未变时文件字节不变。
- 新建库会自动生成根规则文档配置、索引、上下文包与初始检索库。
- 详细写作规则和注入边界见 `rules.md` 的 2026-12-19 增补七。

## 日常三件事

```sh
kb context                       # 根规则 + HOT（有界）
kb new --title "..." --key <稳定键> --scope service|system|global --impact low|med|high
kb build                         # 重建 index / tree / HOT / CONTEXT.md
```

## 分层上下文预算（2026-12-08 新增）

```sh
kb budget                        # 预设 / 生效预算 / 各层实测用量
kb pack                          # L1 索引 + L2 摘要 → stdout（常驻，硬上限）
kb pack --check                  # 用量 + PASS/FAIL
kb pack --node tv                # L3 子树全文
kb pack --key <键> --layer 3     # L3 单键全文
kb pack --layer 123 --out snap.md
kb pack --preset lean|balanced|full
```

| 层 | 内容 | balanced 预算 |
|---|---|---|
| L1 | 域索引（含下钻命令）+ HOT 12 | 3k |
| L2 | 每条叶子一行（标题/首句/key/文件名） | 16k |
| L3 | 指定子树或单键的全文，按需 | 90k |

三层总上限 `max_tokens`（默认 300000）。`kb build` 自动写 `CONTEXT.md`（= L1+L2），
**AI 每轮读这个文件**，预算保证它永远读得进去。

## promote：写进人工文档

旧路径（单键，追加一行 bullet，文字与改造前一致）：

```sh
kb promote --key <键> --to <文档>
# → - **标题** —— 摘要（`leaves/xxx.md`；同键 N 条）
```

新路径（区标记渲染：一组 key 各自渲染成完整 md 段，整段替换标记之间的内容）：

```sh
kb promote --to <文档> --block <区名> --keys k1,k2,k3 [--dry-run] [--archive]
```

文档里先放一对标记（缺标记时 exit 2 并提示粘贴这两行）：

```html
<!-- kb:begin <区名> -->
<!-- kb:end <区名> -->
```

每个 key 渲染成：

```
#### <title>
`<key>` · impact=<impact> · recurrence=<复发次数> · <date>

<正文原文>
```

要点：

- `--block` 与 `--key` 互斥；`--block` 必须带 `--keys`；`--keys` 只配 `--block`（否则 exit 2）。
- **默认不归档**：leaf 留在 `leaves/`，继续进树、继续被 `kb pack` 读到。只有 `--archive`
  才把 `--keys` 点到的那几个 key 移进 `promoted/`。旧的 `--key` 路径同理。
- **幂等**：同一文档同一组 key 连跑两次，写出的字节完全一致（日期取 leaf 的 `date`，不取当前时间）。
- **缺 key** 不断流程：就地输出 `> 缺笔记：<key>`，退出码仍为 0。
- `--dry-run` 只打 stdout，不写文档、不动 ledger、不动 leaves。

自测：`pwsh -NoProfile -File .\.selftest\run.ps1`（临时库，跑完自清）。

## 命令全集

```
init  new  build  check  status  doctor  stamp
query  context  promote
pack  budget            ← 新增：分层上下文
```

## 配置

`.kb/config.json`：`kb.root` / `kb.rootDocs` / `kb.context`（preset、max_tokens、domains…）。
远端地址只出现在 `sync` 段，本地工具不读它。

## 已知坑

- PowerShell 下逗号值必须加引号：`--tags "kb,init,env"`。
- `kb new` 正文 < 30 字符直接 exit 2（否则写进去也解析不出来）。
- 写盘统一 `newline="\n"`，避免 CRLF 让同步比对和 git 出噪音。
