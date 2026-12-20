# kb promote 区标记渲染 —— 全流程自测
# 用临时库（KB_ROOT 指向 .selftest 下临时目录），不碰真实 docs/kb。
# 用法：pwsh -NoProfile -File D:\2Environment\kb\.selftest\run.ps1

$ErrorActionPreference = 'Stop'
$KB = 'D:\2Environment\kb\kb.py'
$Base = Join-Path $PSScriptRoot 'tmp'
$Lib = Join-Path $Base 'lib'
$DocDir = Join-Path $Base 'doc'
$Doc = Join-Path $DocDir 'target.md'
$BadDoc = Join-Path $DocDir 'nomarker.md'
$OldDoc = Join-Path $DocDir 'old.md'

if (Test-Path $Base) { Remove-Item $Base -Recurse -Force }
New-Item -ItemType Directory -Path $Lib, $DocDir -Force | Out-Null

$env:KB_ROOT = $Lib
New-Item -ItemType Directory -Path $Lib, (Join-Path $Lib 'leaves'), (Join-Path $Lib 'tree'),
  (Join-Path $Lib 'cold'), (Join-Path $Lib 'promoted') -Force | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'
function Kb { param([string[]]$a) $out = & python $KB @a 2>&1; return @{ Out = $out; Code = $LASTEXITCODE } }
function Rc { param($r) if ($r.Out -is [array]) { return ($r.Out -join "`n") } else { return [string]$r.Out } }
$script:Pass = 0; $script:Fail = 0
function Check { param([string]$Name, [bool]$Ok, [string]$Detail)
  if ($Ok) { $script:Pass++; Write-Host ("PASS  {0}  {1}" -f $Name, $Detail) }
  else { $script:Fail++; Write-Host ("FAIL  {0}  {1}" -f $Name, $Detail) } }

# ── 造两条笔记：alpha 两条（复发=2）、beta 一条 ────────────────────────
$b1 = "## 事实`n`n区渲染应该替换标记之间的内容，不动标记本身。`n`n## 证据`n`nselftest-ALPHA-1 早期那条"
$b2 = "## 事实`n`n幂等靠 leaf 的 date，不靠当前时间。`n`n## 证据`n`nselftest-ALPHA-2 最新那条"
$b3 = "## 事实`n`n区里多个 key 按 --keys 顺序排列，段间空一行。`n`n## 证据`n`nselftest-BETA 唯一一条"
$f1 = Join-Path $Base 'n1.md'; $f2 = Join-Path $Base 'n2.md'; $f3 = Join-Path $Base 'n3.md'
[IO.File]::WriteAllText($f1, $b1, (New-Object System.Text.UTF8Encoding $false))
[IO.File]::WriteAllText($f2, $b2, (New-Object System.Text.UTF8Encoding $false))
[IO.File]::WriteAllText($f3, $b3, (New-Object System.Text.UTF8Encoding $false))
$r1 = Kb @('new','--title','Alpha 早期结论','--key','st-alpha','--impact','low','--tags','概念,t1','--body',"@$f1")
if ($r1.Code -ne 0) { Write-Host ("  new1 失败: " + (Rc $r1)) }
Start-Sleep -Milliseconds 1100   # kb new 的文件名按秒取，同 key 连发会撞名
$r2 = Kb @('new','--title','Alpha 最新结论','--key','st-alpha','--impact','high','--tags','概念,t1','--body',"@$f2")
if ($r2.Code -ne 0) { Write-Host ("  new2 失败: " + (Rc $r2)) }
$r3 = Kb @('new','--title','Beta 结论','--key','st-beta','--impact','med','--tags','实现,t2','--body',"@$f3")
if ($r3.Code -ne 0) { Write-Host ("  new3 失败: " + (Rc $r3)) }
$nLeaves = (Get-ChildItem (Join-Path $Lib 'leaves') -Filter *.md).Count
Check '00 造库' ($nLeaves -eq 3) "leaves=$nLeaves"

# ── 1. 目标文档写入空区标记 ────────────────────────────────────────────
@(
  '# 目标文档','',
  '前置正文保留。','',
  '<!-- kb:begin demo -->',
  '<!-- kb:end demo -->','',
  '尾部正文保留。',''
) -join "`n" | Set-Content $Doc -NoNewline
$origLen = (Get-Content $Doc -Raw).Length
Check '01 建带标记文档' ((Get-Content $Doc -Raw) -match 'kb:begin demo') "len=$origLen"

# ── 2. dry-run：不写盘 ─────────────────────────────────────────────────
$h0 = (Get-FileHash $Doc -Algorithm SHA256).Hash
$dry = Kb @('promote','--to',$Doc,'--block','demo','--keys','st-alpha,st-beta','--dry-run')
$h0b = (Get-FileHash $Doc -Algorithm SHA256).Hash
$dryOut = Rc $dry
$fmtOk = ($dryOut -match '^#### Alpha 最新结论\n`st-alpha` · impact=high · recurrence=2 · \d{4}-\d{2}-\d{2}T')
Check '02 dry-run 不写盘' (($dry.Code -eq 0) -and ($h0 -eq $h0b)) "code=$($dry.Code) hashSame=$($h0 -eq $h0b)"
Check '02 dry-run 格式' ($fmtOk -and ($dryOut -match 'selftest-ALPHA-2') -and ($dryOut -match '#### Beta 结论')) "首行=$(($dryOut -split "`n")[0])"

# ── 3. 真写：标记之间被替换、标记还在 ─────────────────────────────────
$w1 = Kb @('promote','--to',$Doc,'--block','demo','--keys','st-alpha,st-beta')
$t1 = Get-Content $Doc -Raw
$keepOk = ($t1 -match '前置正文保留') -and ($t1 -match '尾部正文保留') -and
          ($t1 -match '(?m)^<!-- kb:begin demo -->') -and ($t1 -match '(?m)^<!-- kb:end demo -->')
$bodyOk = ($t1 -match 'selftest-ALPHA-2') -and ($t1 -match 'selftest-BETA') -and
          ($t1 -match 'impact=high · recurrence=2')
Check '03 真写替换+留标记' (($w1.Code -eq 0) -and $keepOk -and $bodyOk) "code=$($w1.Code) keepMarker=$keepOk"
$insideOk = ($t1.IndexOf('selftest-BETA') -lt $t1.IndexOf('<!-- kb:end demo -->')) -and
            ($t1.IndexOf('selftest-BETA') -gt $t1.IndexOf('<!-- kb:begin demo -->'))
Check '03 内容落在标记之间' $insideOk "inside=$insideOk"

# ── 4. 幂等：第二次字节一致 ───────────────────────────────────────────
$ha = (Get-FileHash $Doc -Algorithm SHA256).Hash
$w2 = Kb @('promote','--to',$Doc,'--block','demo','--keys','st-alpha,st-beta')
$hb = (Get-FileHash $Doc -Algorithm SHA256).Hash
Check '04 字节级幂等' ($ha -eq $hb) "h1=$($ha.Substring(0,16)) h2=$($hb.Substring(0,16))"

# ── 5. 缺 key：输出提示行、退出码 0 ───────────────────────────────────
$miss = Kb @('promote','--to',$Doc,'--block','demo','--keys','st-alpha,st-nope')
$tMiss = Get-Content $Doc -Raw
Check '05 缺 key exit0' ($miss.Code -eq 0) "code=$($miss.Code)"
Check '05 缺 key 提示行' (($tMiss -match '(?m)^> 缺笔记：st-nope$') -and ((Rc $miss) -match '缺笔记：st-nope')) "line=$((Rc $miss) -replace "`n",' | ')"

# ── 6. 缺标记文档：exit 2 且不改文件 ──────────────────────────────────
'# 无标记文档' + "`n" + '原文不动。' | Set-Content $BadDoc -NoNewline
$hBad0 = (Get-FileHash $BadDoc -Algorithm SHA256).Hash
$bad = Kb @('promote','--to',$BadDoc,'--block','demo','--keys','st-alpha')
$hBad1 = (Get-FileHash $BadDoc -Algorithm SHA256).Hash
$badOut = Rc $bad
Check '06 缺标记 exit2' ($bad.Code -eq 2) "code=$($bad.Code)"
Check '06 缺标记不改文件' ($hBad0 -eq $hBad1) "hashSame=$($hBad0 -eq $hBad1)"
Check '06 缺标记提示两行' (($badOut -match '未找到区标记，请在目标文档合适位置粘贴') -and ($badOut -match 'kb:begin demo')) "out=$(($badOut -split "`n")[0])"

# ── 7. 旧路径 --key：输出文字一致、leaf 仍在 leaves/ ─────────────────
'# 旧文档' + "`n" | Set-Content $OldDoc -NoNewline
$old = Kb @('promote','--key','st-beta','--to',$OldDoc)
$oldOut = Rc $old
$expectOld = "已把 1 条（key=st-beta）写进 $OldDoc，未归档"
$oldDocText = Get-Content $OldDoc -Raw
$bulletOk = $oldDocText -match '(?m)^- \*\*Beta 结论\*\* —— '
$stayOk = (Test-Path (Join-Path $Lib 'leaves')) -and ((Get-ChildItem (Join-Path $Lib 'leaves') -Filter *.md).Count -eq 3)
Check '07 旧路径输出' ($oldOut.Trim() -eq $expectOld) "out=$($oldOut.Trim())"
Check '07 旧路径 bullet + 不归档' ($bulletOk -and $stayOk) "bullet=$bulletOk leaves=$((Get-ChildItem (Join-Path $Lib 'leaves') -Filter *.md).Count)"
$midMarker = $oldDocText -match '## 沉淀（kb.py promote 追加）'
Check '07 旧路径沉淀段' $midMarker "marker=$midMarker"

# ── 8. --archive：只归档点到的 key ────────────────────────────────────
$arc = Kb @('promote','--to',$Doc,'--block','demo','--keys','st-alpha,st-beta','--archive')
$leavesLeft = (Get-ChildItem (Join-Path $Lib 'leaves') -Filter *.md).Count
$promotedN = (Get-ChildItem (Join-Path $Lib 'promoted') -Filter *.md).Count
Check '08 --archive 归档' (($arc.Code -eq 0) -and ($leavesLeft -eq 0) -and ($promotedN -eq 3)) "leaves=$leavesLeft promoted=$promotedN"

# ── 附：参数校验 ──────────────────────────────────────────────────────
$v1 = Kb @('promote','--to',$Doc,'--block','demo','--key','st-alpha')
$v2 = Kb @('promote','--to',$Doc,'--block','demo')
$v3 = Kb @('promote','--to',$Doc,'--keys','st-alpha')
Check '09 参数校验 3 例 exit2' (($v1.Code -eq 2) -and ($v2.Code -eq 2) -and ($v3.Code -eq 2)) "codes=$($v1.Code)/$($v2.Code)/$($v3.Code)"
Write-Host ("  互斥: " + (Rc $v1).Trim())
Write-Host ("  block缺keys: " + (Rc $v2).Trim())
Write-Host ("  keys单用: " + (Rc $v3).Trim())

# ── 10. 正文标题降级（render-heading-downgrade）───────────────────────
# 叶子正文带 ## 事实 / ### 细节 / #### 更深标题；promote 后这些行必须变成加粗独立行，
# 只有 block 自己的结构标题 `#### <title>` 允许以标题形式留下。
$hDir = Join-Path $Base 'hd'; New-Item -ItemType Directory -Path $hDir -Force | Out-Null
$headDoc = Join-Path $hDir 'head.md'
$hLeaf = Join-Path $Base 'h1.md'
$hBody = @(
  '## 事实','',
  'selftest-HEAD 正文结论：标题要降级。','',
  '### 细节','',
  '- 条目 A','- 条目 B','',
  '#### 更深的标题','',
  '深标题也只剩加粗，不保留层级。','',
  '## 证据','',
  'selftest-HEAD 证据行。'
) -join "`n"
[IO.File]::WriteAllText($hLeaf, $hBody, (New-Object System.Text.UTF8Encoding $false))
$rh = Kb @('new','--title','标题降级测试','--key','st-head','--impact','low','--tags','概念,t3','--body',"@$hLeaf")
Start-Sleep -Milliseconds 1100   # 文件名按秒取，紧跟着上一次 new 会撞名
if ($rh.Code -ne 0) { Write-Host ("  new-head 失败: " + (Rc $rh)) }
Check '10 造标题叶子' ($rh.Code -eq 0) "code=$($rh.Code)"
@('# 标题降级文档','','<!-- kb:begin head -->','<!-- kb:end head -->','','尾行。','') -join "`n" |
  Set-Content $headDoc -NoNewline
$hp = Kb @('promote','--to',$headDoc,'--block','head','--keys','st-head')
$ht = if (Test-Path $headDoc) { Get-Content $headDoc -Raw } else { '' }
$hLines = if ($ht) { $ht -split "`r?`n" } else { @() }
$boldFacts = @($hLines | Where-Object { $_ -eq '**事实**' }).Count
$boldDetail = @($hLines | Where-Object { $_ -eq '**细节**' }).Count
$boldDeep = @($hLines | Where-Object { $_ -eq '**更深的标题**' }).Count
Check '10 正文标题降成加粗' (($hp.Code -eq 0) -and ($boldFacts -eq 1) -and ($boldDetail -eq 1) -and ($boldDeep -eq 1)) "事实=$boldFacts 细节=$boldDetail 深=$boldDeep"
# 只看区内的行：宿主文档自己的标题（`# 标题降级文档`）不算残留。
$inBlock = [regex]::Matches($ht, '(?s)<!-- kb:begin head -->(.*?)<!-- kb:end head -->')
$blockTxt = if ($inBlock.Count -gt 0) { $inBlock[0].Groups[1].Value } else { '' }
$blockLines = if ($blockTxt) { $blockTxt -split "`r?`n" } else { @() }
# 区内允许留下的标题只有 block 结构标题一行（`#### ` + leaf title）
$structHead = '#### 标题降级测试'
$strayHead = @($blockLines | Where-Object { $_ -match '^#{1,6} ' -and $_ -ne $structHead })
Check '10 无行首残留标题' ($strayHead.Count -eq 0) "stray=$($strayHead.Count) $(($strayHead -join ' | '))"
Check '10 结构标题保留' (@($blockLines | Where-Object { $_ -eq $structHead }).Count -eq 1) "title行保留"
# 空行节奏：加粗行上下各一个空行
$idxFact = [Array]::IndexOf($hLines, '**事实**')
$padOk = ($idxFact -gt 0) -and ($hLines[$idxFact - 1] -eq '') -and
         ($idxFact + 1 -lt $hLines.Count) -and ($hLines[$idxFact + 1] -eq '')
Check '10 加粗行上下各一空行' $padOk "idx=$idxFact above=[$($hLines[$idxFact-1])] below=[$($hLines[$idxFact+1])]"

# ── 11. 代码块内 # 行原样保留（render-fenced-preserved）────────────────
$fDir = Join-Path $Base 'fc'; New-Item -ItemType Directory -Path $fDir -Force | Out-Null
$fenceDoc = Join-Path $fDir 'fence.md'
$fLeaf = Join-Path $Base 'f1.md'
$fBody = @(
  '## 事实','',
  'selftest-FENCE 代码块里的 # 是注释，不许降级。','',
  '```sh',
  '# 这是注释',
  'echo hi   # 行内注释',
  '```','',
  '~~~text',
  '# 波浪号围栏里的注释',
  '~~~','',
  '## 证据','',
  'selftest-FENCE 证据行。'
) -join "`n"
[IO.File]::WriteAllText($fLeaf, $fBody, (New-Object System.Text.UTF8Encoding $false))
$rf = Kb @('new','--title','围栏保留测试','--key','st-fence','--impact','low','--tags','实现,t3','--body',"@$fLeaf")
Start-Sleep -Milliseconds 1100
if ($rf.Code -ne 0) { Write-Host ("  new-fence 失败: " + (Rc $rf)) }
Check '11 造围栏叶子' ($rf.Code -eq 0) "code=$($rf.Code)"
@('# 围栏文档','','<!-- kb:begin fence -->','<!-- kb:end fence -->','','尾行。','') -join "`n" |
  Set-Content $fenceDoc -NoNewline
$fp = Kb @('promote','--to',$fenceDoc,'--block','fence','--keys','st-fence')
$ft = if (Test-Path $fenceDoc) { Get-Content $fenceDoc -Raw } else { '' }
$fLines = if ($ft) { $ft -split "`r?`n" } else { @() }
Check '11 反引号围栏注释保留' (@($fLines | Where-Object { $_ -eq '# 这是注释' }).Count -eq 1) "hit=$(($fLines | Where-Object { $_ -eq '# 这是注释' }).Count)"
Check '11 波浪号围栏注释保留' (@($fLines | Where-Object { $_ -eq '# 波浪号围栏里的注释' }).Count -eq 1) "hit=$(($fLines | Where-Object { $_ -eq '# 波浪号围栏里的注释' }).Count)"
Check '11 围栏外标题仍降级' (@($fLines | Where-Object { $_ -eq '**事实**' }).Count -eq 1) "事实加粗存在"
Check '11 围栏标记未丢' ((@($fLines | Where-Object { $_ -eq '```sh' }).Count -eq 1) -and (@($fLines | Where-Object { $_ -eq '~~~text' }).Count -eq 1)) "fence标记得在"

# ── 12. 二次 promote 逐字节相同（render-block-idempotent）──────────────
# 去掉时间戳行（`key` · impact=... · date）后比较，其余必须完全一致。
function Strip-Ts { param([string]$t)
  return (($t -split "`r?`n" | Where-Object { $_ -notmatch '^`[^`]+` · impact=' }) -join "`n") }
$iDir = Join-Path $Base 'id'; New-Item -ItemType Directory -Path $iDir -Force | Out-Null
$idemDoc = Join-Path $iDir 'idem.md'
@('# 幂等文档','','<!-- kb:begin idem -->','<!-- kb:end idem -->','','尾行。','') -join "`n" |
  Set-Content $idemDoc -NoNewline
$i1 = Kb @('promote','--to',$idemDoc,'--block','idem','--keys','st-head,st-fence,st-alpha')
$t1Raw = Get-Content $idemDoc -Raw
$i2 = Kb @('promote','--to',$idemDoc,'--block','idem','--keys','st-head,st-fence,st-alpha')
$t2Raw = Get-Content $idemDoc -Raw
$s1 = Strip-Ts $t1Raw; $s2 = Strip-Ts $t2Raw
Check '12 两次 promote 均 exit0' (($i1.Code -eq 0) -and ($i2.Code -eq 0)) "codes=$($i1.Code)/$($i2.Code)"
Check '12 去时间戳后逐字节相同' ($s1 -ceq $s2) "len1=$($s1.Length) len2=$($s2.Length)"
$hIdem1 = (Get-FileHash $idemDoc -Algorithm SHA256).Hash
$i3 = Kb @('promote','--to',$idemDoc,'--block','idem','--keys','st-head,st-fence,st-alpha')
$hIdem2 = (Get-FileHash $idemDoc -Algorithm SHA256).Hash
Check '12 原始字节也相同（date 来自 leaf）' ($hIdem1 -eq $hIdem2) "h=$($hIdem1.Substring(0,16))"

# ── 13. AUTOLOAD.md：DSH agent-instructions 的硬受限自动注入切片 ───────
# 独立临时库：KB_REPO 指向 alRepo，配置写 alRepo\.kb\config.json。
# 默认 path 是项目根下的 KB-AUTOLOAD.md（DSH 的候选文件只认项目根文件名，
# `join(root, candidate)`，落 docs/kb/ 子目录命中不了注入通道）。
$alRepo = Join-Path $Base 'al'
$alLib = Join-Path $alRepo 'docs\kb'
$alCfgDir = Join-Path $alRepo '.kb'
$alCfg = Join-Path $alCfgDir 'config.json'
$alFile = Join-Path $alRepo 'KB-AUTOLOAD.md'          # 项目根，不是 docs/kb
$alOldFile = Join-Path $alLib 'AUTOLOAD.md'           # 旧默认位置，用来证明已挪走
New-Item -ItemType Directory -Path $alCfgDir, (Join-Path $alLib 'leaves') -Force | Out-Null
$env:KB_REPO = $alRepo
function Set-AlCfg { param([hashtable]$Autoload)
  @{ kb = @{ root = 'docs/kb'; rootDocs = @('AGENTS.md'); context = @{ autoload = $Autoload } } } |
    ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $alCfg -Encoding UTF8 }
function AlBytes { param([string]$p)
  if (-not (Test-Path $p)) { return 0 }
  return ([Text.Encoding]::UTF8.GetBytes([IO.File]::ReadAllText($p))).Length }
function AlText { param([string]$p)
  if (-not (Test-Path $p)) { return '' }
  return [IO.File]::ReadAllText($p) }
function AlLastLine { param([string]$p)
  $t = AlText $p; if (-not $t) { return '' }
  return (($t.TrimEnd("`r","`n") -split "`r?`n")[-1]) }
# 参照库只读：复制 40 条叶子做临时库的库体（写入全部落在 .selftest\tmp 下）
$refLeaves = 'D:\4Projects\cognitiveToken\docs\kb\leaves'
if (Test-Path $refLeaves) {
  Get-ChildItem -LiteralPath $refLeaves -Filter *.md | Copy-Item -Destination (Join-Path $alLib 'leaves')
}
$env:KB_ROOT = $alLib
$alLeaves = (Get-ChildItem (Join-Path $alLib 'leaves') -Filter *.md).Count

# 13.1 autoload-exists：build 后文件在、首行带 kb:autoload 标记
Set-AlCfg @{}
$ab = Kb @('build')
$alExists = (Test-Path $alFile)
$alHead = if ($alExists) { ((AlText $alFile) -split "`r?`n")[0] } else { '' }
Check '13 autoload-exists' (($ab.Code -eq 0) -and $alExists -and ($alHead -match 'kb:autoload')) `
  "code=$($ab.Code) leaves=$alLeaves first=$(($alHead -split '·')[0])"

# 13.1b autoload-at-project-root：产物落在项目根，路径不含 docs/kb，旧位置不再生成
Set-AlCfg @{}
$pr = Kb @('build')
$prFull = if (Test-Path $alFile) { (Get-Item $alFile).FullName } else { '' }
$atRoot = ($pr.Code -eq 0) -and $prFull -and
          ($prFull -notmatch '[\\/]docs[\\/]kb[\\/]') -and
          ((Split-Path -Parent $prFull) -eq (Resolve-Path $alRepo).Path) -and
          (-not (Test-Path $alOldFile))
Check '13 autoload-at-project-root' $atRoot `
  "at=$($prFull.Replace((Resolve-Path $alRepo).Path, '<repo>')) oldGone=$(-not (Test-Path $alOldFile))"

# 13.2 autoload-respects-layers：layers:1 只有 ## R1；layers:2 两者都有
Set-AlCfg @{ layers = 1 }
$l1 = Kb @('build'); $t1 = AlText $alFile
$r1Only = ($t1 -match '(?m)^## R1') -and (-not ($t1 -match '(?m)^## R2'))
$h1 = $t1 -match '(?m)^# 知识库自动注入（R1\.\.R1）$'
Set-AlCfg @{ layers = 2 }
$l2 = Kb @('build'); $t2 = AlText $alFile
$r12 = ($t2 -match '(?m)^## R1') -and ($t2 -match '(?m)^## R2')
$h2 = $t2 -match '(?m)^# 知识库自动注入（R1\.\.R2）$'
Check '13 autoload-respects-layers' (($l1.Code -eq 0) -and ($l2.Code -eq 0) -and $r1Only -and $r12 -and $h1 -and $h2) `
  "layers1: R1only=$r1Only len=$($t1.Length) | layers2: R1R2=$r12 len=$($t2.Length)"

# 13.3 autoload-respects-max-tokens：max_tokens 压到极小 → 末行出现"预算满"+"kb pack --node"
Set-AlCfg @{ max_tokens = 200 }
$mt = Kb @('build')
$mtLast = AlLastLine $alFile
$mtOk = ($mt.Code -eq 0) -and ($mtLast -match '预算满') -and
        ($mtLast -match 'kb pack --node') -and ($mtLast -match 'token 上限 200')
Check '13 autoload-respects-max-tokens' $mtOk "code=$($mt.Code) tail=$($mtLast.Substring(0, [Math]::Min(46, $mtLast.Length)))"

# 13.4 autoload-respects-max-bytes：max_bytes=500 → 字节数 ≤ 500 + 末行余量，且不切坏多字节字符
Set-AlCfg @{ max_bytes = 500 }
$mb = Kb @('build')
$mbBytes = AlBytes $alFile
$mbLast = AlLastLine $alFile
$mbTailBytes = ([Text.Encoding]::UTF8.GetBytes($mbLast + "`n")).Length
$pyRead = & python -c "print(len(open(r'$alFile',encoding='utf-8').read()))" 2>&1
$pyOk = ($LASTEXITCODE -eq 0) -and ($pyRead -match '^\d+$')
$mbOk = ($mb.Code -eq 0) -and ($mbBytes -le (500 + $mbTailBytes)) -and
        ($mbLast -match '预算满') -and ($mbLast -match '字节上限 500') -and $pyOk
Check '13 autoload-respects-max-bytes' $mbOk `
  "code=$($mb.Code) bytes=$mbBytes limit=500 tailBytes=$mbTailBytes pyRead=$pyRead"

# ── 15. slug-cjk-preserved：全中文 title 不再退化成 -note.md ────────────
# 旧实现先 encode("ascii","ignore") 把非 ASCII 全丢掉，全中文 title 的 slug 为空，
# 文件名一律变成 YYYYmmddTHHMMSS-note.md。新实现用 \w + re.UNICODE 保留 CJK。
$alLeavesDir = Join-Path $alLib 'leaves'
$before = @(Get-ChildItem -LiteralPath $alLeavesDir -Filter *.md | Select-Object -ExpandProperty Name)
$bodyFile = Join-Path $Base 'slugbody.md'
[IO.File]::WriteAllText($bodyFile,
  "## 事实`n`nslug 必须保留中文：全中文标题也要生成可读文件名，不再退化成 note。`n`n## 证据`n`nselftest-SLUG-CJK",
  (New-Object System.Text.UTF8Encoding $false))
$cjkTitle = '中文标题落盘验证：含标点加号与空格'
$sg = Kb @('new','--title',$cjkTitle,'--key','st-slug-cjk','--impact','low','--tags','概念,slug','--body',"@$bodyFile")
Start-Sleep -Milliseconds 1100
$after = @(Get-ChildItem -LiteralPath $alLeavesDir -Filter *.md | Select-Object -ExpandProperty Name)
$newNames = @($after | Where-Object { $before -notcontains $_ })
$slugName = if ($newNames.Count -gt 0) { $newNames[0] } else { '' }
$slugOk = ($sg.Code -eq 0) -and ($newNames.Count -eq 1) -and
          (-not ($slugName -match '-note\.md$')) -and
          ($slugName -match '[\u4e00-\u9fff]') -and
          (-not ($slugName -match '：|\+|\s'))
Check '15 slug-cjk-preserved' $slugOk "code=$($sg.Code) file=$slugName"

Write-Host ""
Write-Host "幂等 hash 第一次: $ha"
Write-Host "幂等 hash 第二次: $hb"
Write-Host "AUTOLOAD 实测: $(AlBytes $alFile) 字节（最后一次配置 max_bytes=500）"

# ══════════════════ 14. 混合检索与 SQLite 索引 ══════════════════
# 独立临时库（hyLib），不碰真实 docs/kb；KB_REPO 清掉，免得读到真实仓库的配置。
Remove-Item Env:\KB_REPO -ErrorAction SilentlyContinue
$hyLib = Join-Path $Base 'hy'
New-Item -ItemType Directory -Path $hyLib, (Join-Path $hyLib 'leaves'),
  (Join-Path $hyLib 'tree'), (Join-Path $hyLib 'cold'), (Join-Path $hyLib 'promoted') -Force | Out-Null
Set-Content -LiteralPath (Join-Path $hyLib 'ledger.json') -Value '{}' -Encoding UTF8
$env:KB_ROOT = $hyLib

function NewHyLeaf { param([string]$Title, [string]$Key, [string]$Body, [string]$Impact='med')
  $f = Join-Path $Base ("hy_" + [guid]::NewGuid().ToString('N') + '.md')
  [IO.File]::WriteAllText($f, $Body, (New-Object System.Text.UTF8Encoding $false))
  $r = Kb @('new','--title',$Title,'--key',$Key,'--impact',$Impact,'--tags','概念,t9','--body',"@$f")
  Start-Sleep -Milliseconds 1100
  return $r }

# 造 4 条：中文命中 / 中文干扰 / 键真身 / 正文提及同键的干扰
$c1 = NewHyLeaf '知识库索引设计' 'hy-idx' '## 事实`n`n知识库把正文切词后写进倒排表，查询同样切词。`n`n## 证据`n`nselftest-HY-1'
$c2 = NewHyLeaf '无关的日志笔记'   'hy-log' '## 事实`n`n这条只讲日志轮转，跟检索无关。`n`n## 证据`n`nselftest-HY-2'
$c3 = NewHyLeaf '读取协议真身'     'hy-rule-read' '## 事实`n`n预算没满就继续往下读，满了才停。`n`n## 证据`n`nselftest-HY-3'
$c4 = NewHyLeaf '另一条提到规则的笔记' 'hy-other' '## 事实`n`n顺带一提 hy-rule-read 这条规则在别处也出现过。`n`n## 证据`n`nselftest-HY-4'

# 14.1 reindex-creates-db：--full 后 sqlite 存在，notes 行数 == leaves 文件数
$db = Join-Path $hyLib '.index\kb.sqlite'
$rx = Kb @('reindex','--full')
$rxOut = Rc $rx
$leavesN = (Get-ChildItem (Join-Path $hyLib 'leaves') -Filter *.md).Count
$notesN = -1
if (Test-Path $db) {
  $notesN = [int](& python -c "import sqlite3,sys;c=sqlite3.connect(r'$db');print(c.execute('select count(*) from notes').fetchone()[0])" 2>&1)
}
Check '14 reindex-creates-db' ((Test-Path $db) -and ($rx.Code -eq 0) -and ($notesN -eq $leavesN)) `
  "db=$(Test-Path $db) notes=$notesN leaves=$leavesN out=$($rxOut -split "`n" | Select-Object -First 1)"

# 14.2 reindex-incremental：改一条 body → changed=1，其余 body_sha 未变
$leafFiles = Get-ChildItem (Join-Path $hyLib 'leaves') -Filter *.md | Sort-Object Name
$shaBefore = & python -c "import sqlite3;c=sqlite3.connect(r'$db');print('|'.join('%s=%s'%(k,s) for k,s in c.execute('select key,body_sha from notes order by key')))" 2>&1
$target = $leafFiles[0].FullName
$orig = [IO.File]::ReadAllText($target)
[IO.File]::WriteAllText($target, $orig.Replace('selftest-', 'selftest-EDIT-'), (New-Object System.Text.UTF8Encoding $false))
$ri = Kb @('reindex')
$riOut = Rc $ri
$shaAfter = & python -c "import sqlite3;c=sqlite3.connect(r'$db');print('|'.join('%s=%s'%(k,s) for k,s in c.execute('select key,body_sha from notes order by key')))" 2>&1
$changedN = if ($riOut -match 'changed=(\d+)') { [int]$Matches[1] } else { -1 }
$deletedN = if ($riOut -match 'deleted=(\d+)') { [int]$Matches[1] } else { -1 }
$onlyOneChanged = ($changedN -eq 1) -and ($deletedN -eq 0) -and ($shaBefore -ne $shaAfter)
Check '14 reindex-incremental' $onlyOneChanged "changed=$changedN deleted=$deletedN shaDiffers=$($shaBefore -ne $shaAfter)"
# 再跑一次必须幂等（changed=0）
$ri2 = Kb @('reindex')
$ri2Out = Rc $ri2
$idemN = if ($ri2Out -match 'changed=(\d+)') { [int]$Matches[1] } else { -1 }
Check '14 reindex-idempotent' ($idemN -eq 0) "第二次 changed=$idemN"

# 14.3 query-hybrid-key-line：默认路径输出必须含 key= 行
$hq = Kb @('query','hy-rule-read')
$hqOut = Rc $hq
$hasKeyLine = $hqOut -match '(?m)^\s+key=hy-rule-read\s*$'
Check '14 query-hybrid-key-line' (($hq.Code -eq 0) -and $hasKeyLine) "code=$($hq.Code) keyLine=$hasKeyLine"
# 14.3b query-key-outranks-mention：key 真身必须排第一，压过"正文提到同串"的干扰项
# 这是本次要修的核心 bug（旧字面检索里，提一句该串的笔记会抢走首位）。
$hqFirst = ($hqOut -split "`n" | Where-Object { $_ -match '^\[' } | Select-Object -First 1)
$hqFirstKey = ($hqOut -split "`n" | Where-Object { $_ -match '^\s+key=' } | Select-Object -First 1)
$rankOk = ($hqFirst -match '读取协议真身') -and ($hqFirstKey -match 'hy-rule-read')
Check '14 query-key-outranks-mention' $rankOk "首条=$hqFirst 首位key=$($hqFirstKey.Trim())"

# 14.4 query-lexical-fallback：--lexical 与旧实现（kb.py.bak3）逐字节一致
$snapOld = Join-Path $PSScriptRoot '_snap_old.py'
$oldKb = Join-Path (Split-Path $PSScriptRoot -Parent) 'kb.py.bak3'
$lexTerms = @('hy-rule-read', '知识库')
if ((Test-Path $snapOld) -and (Test-Path $oldKb)) {
  $oldLex = (& python $snapOld $oldKb $hyLib @lexTerms 2>&1) -join "`n"
  $newParts = @()
  foreach ($t in $lexTerms) { $newParts += (((& python $KB 'query' $t '--lexical' 2>&1) -join "`n") + "`n") }
  $newLex = ($newParts -join "`n")
  Check '14 query-lexical-fallback' (($oldLex.Trim()) -ceq ($newLex.Trim())) "lenOld=$($oldLex.Trim().Length) lenNew=$($newLex.Trim().Length)"
} else {
  Check '14 query-lexical-fallback' $false "缺 _snap_old.py 或 kb.py.bak3"
}

# 14.5 query-cjk-bigram：中文词能召回、且不被无关正文抢先
$cq = Kb @('query','知识库')
$cqOut = Rc $cq
$cqFirstTitle = ($cqOut -split "`n")[0]
$cjkHit = ($cqFirstTitle -match '知识库索引设计')
$cjkNoNoise = -not ($cqOut -match '无关的日志笔记')
Check '14 query-cjk-bigram' (($cq.Code -eq 0) -and $cjkHit -and $cjkNoNoise) `
  "首条=$cqFirstTitle 无噪声=$cjkNoNoise"

# 14.6 query-rrf-explain：--explain 含 bm25_rank / rrf_score
$ex = Kb @('query','hy-rule-read','--explain')
$exOut = Rc $ex
$exOk = ($exOut -match 'bm25_rank=') -and ($exOut -match 'rrf_score=') -and
        ($exOut -match 'vec_rank=') -and ($exOut -match 'pr_rank=')
Check '14 query-rrf-explain' $exOk "有 bm25_rank/rrf_score/vec_rank/pr_rank=$exOk"

# 14.7 pagerank-edges：构造互相引用的两条，pageRank 分数非均等（且引用方被抬高）
NewHyLeaf 'PR 甲' 'hy-pr-a' '## 事实`n`n甲引用了 hy-pr-b，也说到了 hy-pr-c。`n`n## 证据`n`nselftest-PR-A' | Out-Null
NewHyLeaf 'PR 乙' 'hy-pr-b' '## 事实`n`n乙只引用了 hy-pr-a 一次。`n`n## 证据`n`nselftest-PR-B' | Out-Null
NewHyLeaf 'PR 丙' 'hy-pr-c' '## 事实`n`n丙谁也不引用，只被甲提到。`n`n## 证据`n`nselftest-PR-C' | Out-Null
$prx = Kb @('reindex')
$prJson = & python -c @"
import sys
sys.path.insert(0, r'$(Split-Path $PSScriptRoot -Parent)')
sys.stdout.reconfigure(encoding='utf-8')
import json, kb_index as K
con = K.connect(r'$hyLib')
keys = [r['key'] for r in con.execute('select key from notes')]
edges = [tuple(r) for r in con.execute('select src,dst,kind from edges')]
pr = K.pagerank(con, keys, edges)
unif = 1.0 / len([k for k in keys])
spread = max(pr.values()) - min(pr.values())
print(json.dumps({'spread': spread, 'a': pr.get('hy-pr-a'), 'b': pr.get('hy-pr-b'),
                  'c': pr.get('hy-pr-c'), 'n': len(keys)}, ensure_ascii=False))
"@ 2>&1
$prOk = $false; $prDetail = ($prJson -join ' ')
try {
  $prObj = ($prJson -join "`n") | ConvertFrom-Json
  # 非均等：分差 > 0，且甲（被乙引用）比乙高
  $prOk = ($prObj.spread -gt 0) -and ($prObj.a -gt $prObj.b)
} catch { $prOk = $false }
Check '14 pagerank-edges' $prOk $prDetail

# 14.8 build-unchanged：build 前后 CONTEXT.md/HOT.md/index.json/.tree-state.json
#      除时间戳外逐字节一致（快照由 _build_diff.py 落到 hyLib 同级，不污染库目录）
$diffPy = Join-Path $PSScriptRoot '_build_diff.py'
$bd = Kb @('build')
$bdBase = (& python $diffPy $hyLib '--reset' 2>&1) -join "`n"
Check '14 build-unchanged-first' ($bdBase -match 'BASELINE') "基准=$($bdBase.Trim())"
$bd2 = Kb @('build')
$bdCmp = (& python $diffPy $hyLib 2>&1) -join "`n"
Check '14 build-unchanged' ($bdCmp -match 'SAME') "两次 build 去时间戳对比=$($bdCmp.Trim().Split("`n")[-1])"
# 14.9 check-hash-context-exempt：SHA-256 + 64 位 hex 应 PASS（不是密钥）；
#      sk- + 长串应仍报 WARN（带前缀的真密钥不许被 hash 上下文豁免）
$secLib = Join-Path $Base 'sec'
New-Item -ItemType Directory -Path $secLib, (Join-Path $secLib 'leaves') -Force | Out-Null
Set-Content -LiteralPath (Join-Path $secLib 'ledger.json') -Value '{}' -Encoding UTF8
$secBody = Join-Path $Base 'sec_ok.md'
$hex64 = '6d48242b2ca251f280530652bbd434c41aba64530e72db07faa653bbf57d762c'
@("## 事实", "", "安装包完整性校验：SHA-256 ``$hex64``", "",
  "## 证据", "", "selftest-HASH 这是公开校验值，不是密钥。") -join "`n" |
  Set-Content -LiteralPath $secBody -Encoding UTF8
$oldKbRoot = $env:KB_ROOT
$env:KB_ROOT = $secLib
$s1 = Kb @('new','--title','含 SHA-256 校验值的笔记','--key','sec-hash','--impact','low',
           '--tags','实现,t9','--body',"@$secBody")
Start-Sleep -Milliseconds 1100
$secBad = Join-Path $Base 'sec_bad.md'
@("## 事实", "", "临时密钥 sk-abcdefghijklmnopqrstuvwxyz012345 请勿外传。", "",
  "## 证据", "", "selftest-SECRET 这条必须被 check 点名。") -join "`n" |
  Set-Content -LiteralPath $secBad -Encoding UTF8
$s2 = Kb @('new','--title','含假密钥的笔记','--key','sec-sk','--impact','low',
           '--tags','实现,t9','--body',"@$secBad")
$ck1 = Kb @('check')
$ck1Out = Rc $ck1
# 只统计"被点名的笔记"，不要算 `缺少常驻上下文包` 这类与密钥无关的告警
$secretWarned = @($ck1Out -split "`n" | Where-Object { $_ -match '⚠ .*\.md：' })
$hashWarned = @($secretWarned | Where-Object { $_ -match '含 SHA-256 校验值的笔记|sec-hash' })
$skWarned = @($secretWarned | Where-Object { $_ -match '疑似密钥' })
Check '14 check-hash-context-exempt' (($s1.Code -eq 0) -and ($hashWarned.Count -eq 0)) `
  "被点名的笔记数=$($secretWarned.Count)（应 1）· sha 笔记被点名=$($hashWarned.Count)（应 0）"
Check '14 check-prefixed-secret-still-warns' (($s2.Code -eq 0) -and ($skWarned.Count -eq 1)) `
  "sk- 被点名=$($skWarned.Count)（应 1）→ $($skWarned -join ' | ')"
$env:KB_ROOT = $oldKbRoot
# 14.10 reindex-fts-no-orphan：FTS 行数必须等于 notes 行数（删旧笔记不能留孤儿）
# 早先写入存纯 key、删除按 document_id，FTS 行永远删不掉 → notes=48 而 notes_fts=52。
# 这里造一条笔记再删掉文件，跑增量 reindex，断言 FTS 行数仍等于 notes 行数。
$orphLib = Join-Path $Base 'orph'
New-Item -ItemType Directory -Path $orphLib, (Join-Path $orphLib 'leaves') -Force | Out-Null
Set-Content -LiteralPath (Join-Path $orphLib 'ledger.json') -Value '{}' -Encoding UTF8
$env:KB_ROOT = $orphLib
$orphBody = Join-Path $Base 'orph.md'
@('## 事实','','这条笔记设了用来验证删除后 FTS 不留孤儿行。','','## 证据','','selftest-ORPH') -join "`n" |
  Set-Content -LiteralPath $orphBody -Encoding UTF8
$o1 = Kb @('new','--title','孤儿验证笔记甲','--key','orph-a','--impact','low','--tags','实现,t9','--body',"@$orphBody")
Start-Sleep -Milliseconds 1100
$o2 = Kb @('new','--title','孤儿验证笔记乙','--key','orph-b','--impact','low','--tags','实现,t9','--body',"@$orphBody")
$orf1 = Kb @('reindex','--full')
$oDb = Join-Path $orphLib '.index\kb.sqlite'
function FtsCounts { param([string]$db)
  $r = & python -c "import sqlite3;c=sqlite3.connect(r'$db');print(c.execute('select count(*) from notes').fetchone()[0],c.execute('select count(*) from notes_fts').fetchone()[0])" 2>&1
  return ("$r").Trim() }
function FtsInvariant { param([string]$db)
  # 关键不变式：notes_fts.key 必须全部是 notes.document_id（写入口径一致）；
  # 顺便要求两侧行数相等（删除不漏行）。变异成"FTS 存纯 key"时这里必然翻车。
  $r = & python -c "import sqlite3;c=sqlite3.connect(r'$db');d={x[0] for x in c.execute('select document_id from notes')};f={x[0] for x in c.execute('select key from notes_fts')};print('SAME' if (f<=d and len(f)==len(d)) else 'BAD',len(d),len(f))" 2>&1
  return ("$r").Trim() }
$inv1 = FtsInvariant $oDb
$c1 = FtsCounts $oDb
# 删掉乙这条叶子，再增量 reindex
$toDel = Get-ChildItem (Join-Path $orphLib 'leaves') -Filter *.md | Sort-Object Name | Select-Object -Last 1
Remove-Item $toDel.FullName -Force
$orf2 = Kb @('reindex')
$c2 = FtsCounts $oDb
$inv2 = FtsInvariant $oDb
Check '14 reindex-fts-no-orphan' (($inv1 -match '^SAME') -and ($inv2 -match '^SAME')) `
  "删除前 $inv1 · 删除后 $inv2 · counts $c1 → $c2 · $($orf2.Out -join ' ')"
$env:KB_ROOT = $oldKbRoot
Remove-Item (Join-Path $Base 'kb_build_snap.json') -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "PASS=$script:Pass FAIL=$script:Fail"

Remove-Item Env:\KB_ROOT
Remove-Item Env:\KB_REPO -ErrorAction SilentlyContinue
# 清理临时数据目录，保留脚本本体
Remove-Item $Base -Recurse -Force
if ($script:Fail -gt 0) { exit 1 } else { exit 0 }
