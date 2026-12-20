#Requires -Version 5.1
# kb.ps1 -- 本地知识库工具。
#
# 行为原则（比"命令形状"更重要）：
#   1. 能不打断就不打断：写操作遇到未初始化的目录，自动初始化并说明做了什么。
#   2. 永远告诉使用者"我现在用的是哪个库"：跨目录发现时在 stderr 报一行。
#   3. 配置写的目录不存在就当它是"还没建"，建出来而不是报错。
#   4. 读操作没有库可读时，不假装成功——明确说没找到，并给出下一步。
#   5. 写操作跨进程互斥：同一个库同一时刻只允许一个写者（命名 Mutex，内核级、崩溃自动释放）。
#      只读操作不加锁——查一次不该等一分钟。逃生口 --no-lock。

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'

# 写操作：会改 leaves / index / tree / HOT / promoted / 人工文档的命令
$WRITE_CMDS = @('new', 'build', 'init', 'promote', 'stamp', 'reindex')
# 只读操作：不加锁
$READ_CMDS = @('status', 'query', 'pack', 'check', 'budget', 'context', 'doctor', 'export', 'show', 'tree', 'hot', 'help')
# 锁等待上限（毫秒）；KB_LOCK_TIMEOUT_MS 可覆盖，仅用于自测与极端场景
$LOCK_TIMEOUT_MS = 120000
if ($env:KB_LOCK_TIMEOUT_MS) {
    $parsed = 0
    if ([int]::TryParse($env:KB_LOCK_TIMEOUT_MS, [ref]$parsed) -and $parsed -gt 0) { $LOCK_TIMEOUT_MS = $parsed }
}

# ── 解析 -C / --directory / --no-lock ───────────────────────────
$argv = @($args)
$dirOverride = $null
$noLock = $false
$rest = @()
for ($i = 0; $i -lt $argv.Count; $i++) {
    $a = [string]$argv[$i]
    if ($a -eq '-C' -or $a -eq '--directory') {
        $i++
        if ($i -lt $argv.Count) { $dirOverride = [string]$argv[$i] }
        continue
    }
    if ($a -match '^-C(?<p>.+)$') { $dirOverride = $Matches['p']; continue }
    if ($a -eq '--no-lock') { $noLock = $true; continue }
    $rest += $argv[$i]
}
if ($dirOverride) {
    if (-not (Test-Path -LiteralPath $dirOverride)) {
        Write-Host "kb: 目录不存在: $dirOverride" -ForegroundColor Yellow
        exit 2
    }
    Set-Location -LiteralPath $dirOverride
}

$py = Join-Path $PSScriptRoot 'kb.py'
if (-not (Test-Path -LiteralPath $py)) { Write-Host "kb: 找不到 $py" -ForegroundColor Red; exit 2 }

$cmd = if ($rest.Count -gt 0) { [string]$rest[0] } else { '' }
# 写意图判定：写集合里的命令；doctor 只有带 --fix 才算写
$isWrite = ($WRITE_CMDS -contains $cmd) -or ($cmd -eq 'doctor' -and (($rest -contains '--fix') -or ($rest -contains '-f')))
if ($cmd -eq 'init') { & python $py @rest; exit $LASTEXITCODE }

function Find-KbRepo {
    $dir = (Get-Location).Path
    while ($dir) {
        $p = Join-Path $dir '.kb\config.json'
        if (Test-Path -LiteralPath $p) {
            return [pscustomobject]@{ Root = $dir; Path = $p; Cfg = (Get-Content -LiteralPath $p -Raw -Encoding UTF8 | ConvertFrom-Json) }
        }
        $parent = Split-Path -Parent $dir
        if (-not $parent -or $parent -eq $dir) { break }
        $dir = $parent
    }
    $userCfg = Join-Path $env:USERPROFILE '.kb\config.json'
    if (Test-Path -LiteralPath $userCfg) {
        return [pscustomobject]@{ Root = (Get-Location).Path; Path = $userCfg; Cfg = (Get-Content -LiteralPath $userCfg -Raw -Encoding UTF8 | ConvertFrom-Json) }
    }
    return $null
}

function Resolve-InRoot($root, $p) {
    if (-not $p) { return $null }
    if ([IO.Path]::IsPathRooted($p)) { return $p }
    return (Join-Path $root $p)
}

$proj = Find-KbRepo
$cwd = (Get-Location).Path

# ── 未初始化：写操作自动建，读操作明确拒绝 ────────────────────────
if (-not $proj) {
    if ($WRITE_CMDS -contains $cmd) {
        [Console]::Error.WriteLine("kb: 这里还没有知识库，正在初始化（$cwd）")
        & python $py init --dir $cwd
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        $proj = Find-KbRepo
    } else {
        Write-Host "kb: 这里（及上层）没有知识库: $cwd" -ForegroundColor Yellow
        Write-Host "    要在当前目录建一个：kb init" -ForegroundColor Gray
        exit 2
    }
}

$kbCfg = $null
if ($proj.Cfg.PSObject.Properties.Name -contains 'kb') { $kbCfg = $proj.Cfg.kb }
function Cfg($name, $default) {
    if ($kbCfg -and ($kbCfg.PSObject.Properties.Name -contains $name) -and $kbCfg.$name) { return [string]$kbCfg.$name }
    return $default
}

$kbRootRel = Cfg 'root' 'docs/kb'
$kbRoot = Resolve-InRoot $proj.Root $kbRootRel

# ── 配置指向的库目录不存在：建出来，不报错 ────────────────────────
if (-not (Test-Path -LiteralPath $kbRoot)) {
    try {
        foreach ($d in @('leaves', 'tree', 'cold', 'promoted')) {
            New-Item -ItemType Directory -Force -Path (Join-Path $kbRoot $d) | Out-Null
        }
        $ledger = Join-Path $kbRoot 'ledger.json'
        if (-not (Test-Path -LiteralPath $ledger)) { Set-Content -LiteralPath $ledger -Value '{ }' -Encoding UTF8 }
        [Console]::Error.WriteLine("kb: 知识库目录原本不存在，已建好: $kbRoot")
    } catch {
        Write-Host "kb: 无法创建知识库目录 $kbRoot : $_" -ForegroundColor Red
        exit 2
    }
}

# 根规则文档
$rootDocs = @()
if ($kbCfg -and ($kbCfg.PSObject.Properties.Name -contains 'rootDocs') -and $kbCfg.rootDocs) {
    foreach ($d in $kbCfg.rootDocs) {
        $rp = Resolve-InRoot $proj.Root $d
        if ($rp -and (Test-Path -LiteralPath $rp)) { $rootDocs += ($rp -replace '\\', '/') }
        else { $rootDocs += [string]$d }
    }
}

$env:KB_ROOT = $kbRoot
$env:KB_REPO = $proj.Root
$env:KB_EXTRA_ROOT = ''
if ($rootDocs.Count -gt 0) { $env:KB_ROOT_DOCS = ($rootDocs -join ';') }

# ── 说明"现在用的是哪个库" ──────────────────────────────────────
$leafCount = @(Get-ChildItem -LiteralPath (Join-Path $kbRoot 'leaves') -Filter *.md -ErrorAction SilentlyContinue).Count
$isHome = ($proj.Root -eq $cwd)
if ($cmd -eq 'status') {
    Write-Host "kb repository : $($proj.Root)$(if (-not $isHome) { '   (由上层目录发现)' })"
    Write-Host "  config      : $($proj.Path)"
    Write-Host "  knowledge   : $kbRootRel  ($leafCount 条)"
    if ($rootDocs.Count -gt 0) { Write-Host "  root docs   : $($rootDocs -join ', ')" }
    Write-Host ""
} elseif (-not $isHome) {
    # 跨目录发现：stdout 保持干净，提示走 stderr
    [Console]::Error.WriteLine("kb: 使用 $($proj.Root) 的知识库（$kbRootRel, $leafCount 条）")
}

if ($env:KB_DEBUG) {
    Write-Host "  [debug] KB_ROOT=$kbRoot"
    Write-Host "  [debug] KB_REPO=$($proj.Root)"
    Write-Host "  [debug] KB_ROOT_DOCS=$env:KB_ROOT_DOCS"
    Write-Host "  [debug] cmd=$cmd"
    Write-Host "  [debug] noLock=$noLock"
}

# ── 写锁：命名 Mutex，按仓库路径区分 ────────────────────────────
function Get-KbLockName($repoRoot) {
    $key = ([string]$repoRoot).TrimEnd('\', '/').ToLowerInvariant()
    $sha = [System.Security.Cryptography.SHA1]::Create()
    try {
        $bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($key))
    } finally { $sha.Dispose() }
    $hex = -join ($bytes | ForEach-Object { $_.ToString('x2') })
    return 'kb-write-' + $hex.Substring(0, 8)
}

# 判定写意图（已在解析阶段算好，见上方 $isWrite）
$lockInfoPath = Join-Path (Join-Path $kbRoot '.index') '.lockinfo'
$mtx = $null
$held = $false
$lockName = $null

if ($isWrite -and $noLock) {
    [Console]::Error.WriteLine("kb: ⚠ --no-lock：跳过写锁（仅限确认无其它会话时使用）")
}

if ($isWrite -and -not $noLock) {
    $lockName = Get-KbLockName $proj.Root
    $createdNew = $false
    try {
        $mtx = New-Object System.Threading.Mutex($false, ('Global\' + $lockName), [ref]$createdNew)
    } catch {
        # Global\ 不可用（权限/非 Windows）时退回 Local\
        try {
            $mtx = New-Object System.Threading.Mutex($false, ('Local\' + $lockName), [ref]$createdNew)
            $lockName = 'Local\' + $lockName
        } catch {
            Write-Host "kb: 建不了写锁（$($_.Exception.Message)），继续无锁运行" -ForegroundColor Yellow
            $mtx = $null
        }
    }
    if ($mtx) {
        if (-not $lockName.StartsWith('Global\') -and -not $lockName.StartsWith('Local\')) { $lockName = 'Global\' + $lockName }
        try {
            $gotIt = $mtx.WaitOne(0)
        } catch [System.Threading.AbandonedMutexException] {
            $gotIt = $true     # 上一个持有者崩了，内核把锁交给我们
        }
        if (-not $gotIt) {
            # 有人持有：先报持有者信息，再等
            [Console]::Error.WriteLine("kb: 另一个会话正在写这个库（$lockName），等待中（最多 $([int]($LOCK_TIMEOUT_MS / 1000))s）…")
            if (Test-Path -LiteralPath $lockInfoPath) {
                try {
                    $info = Get-Content -LiteralPath $lockInfoPath -Raw -Encoding UTF8
                    foreach ($line in ($info -split "\r?\n")) { if ($line.Trim()) { [Console]::Error.WriteLine("      $($line.Trim())") } }
                } catch { }
            }
            try {
                $gotIt = $mtx.WaitOne($LOCK_TIMEOUT_MS)
            } catch [System.Threading.AbandonedMutexException] {
                $gotIt = $true
            }
            if (-not $gotIt) {
                [Console]::Error.WriteLine("kb: 另一个会话正在写知识库（等待超过 $([int]($LOCK_TIMEOUT_MS / 1000))s）。稍后重试，或加 --no-lock 强制运行。")
                $mtx.Dispose()
                exit 3
            }
            [Console]::Error.WriteLine("kb: 拿到写锁，继续（$lockName）")
        }
        $held = $true
        # 记录持有者，供等待方打印
        try {
            $idxDir = Split-Path -Parent $lockInfoPath
            if (-not (Test-Path -LiteralPath $idxDir)) { New-Item -ItemType Directory -Force -Path $idxDir | Out-Null }
            $self = Get-CimInstance -ClassName Win32_Process -Filter ("ProcessId = " + $PID) -ErrorAction SilentlyContinue
            $cmdline = if ($self) { [string]$self.CommandLine } else { '(unknown)' }
            $lines = @(
                "holder_pid : $PID",
                "holder_start: $((Get-Process -Id $PID).StartTime.ToString('o'))",
                "holder_cmd : kb $($rest -join ' ')",
                "holder_path: $cmdline",
                "holder_cwd : $cwd",
                "lock       : $lockName",
                "since      : $((Get-Date).ToString('o'))"
            )
            Set-Content -LiteralPath $lockInfoPath -Value ($lines -join "`n") -Encoding UTF8
        } catch { }
    }
}

# ── 执行（status 需要额外做一次 leaves/sqlite 一致性核对）──────────
try {
    if ($cmd -eq 'status') {
        $out = & python $py @rest
        $code = $LASTEXITCODE
        foreach ($line in @($out)) { Write-Host ([string]$line) }
        $nLeaves = $null; $nSqlite = $null
        foreach ($line in @($out)) {
            $s = [string]$line
            if ($s -match '^\s*leaves\s*:\s*(\d+)') { $nLeaves = [int]$Matches[1] }
            if ($s -match '^\s*sqlite\s*:\s*(\d+)') { $nSqlite = [int]$Matches[1] }
        }
        if ($null -ne $nLeaves) {
            if ($null -eq $nSqlite) {
                Write-Host ("index     : ⚠ 索引未建或读不了（leaves {0} / sqlite ?）→ 跑 kb reindex --full" -f $nLeaves) -ForegroundColor Yellow
            } elseif ($nSqlite -lt $nLeaves) {
                Write-Host ("index     : ⚠ 落后 {0} 条（leaves {1} / sqlite {2}）→ 跑 kb reindex" -f ($nLeaves - $nSqlite), $nLeaves, $nSqlite) -ForegroundColor Yellow
            } elseif ($nSqlite -gt $nLeaves) {
                Write-Host ("index     : ⚠ 多出 {0} 条（leaves {1} / sqlite {2}）→ 跑 kb reindex --full" -f ($nSqlite - $nLeaves), $nLeaves, $nSqlite) -ForegroundColor Yellow
            } else {
                Write-Host ("index     : 一致（leaves {0} / sqlite {1}）" -f $nLeaves, $nSqlite)
            }
        }
        exit $code
    }

    & python $py @rest
    exit $LASTEXITCODE
}
finally {
    if ($held -and $mtx) {
        try { $mtx.ReleaseMutex() } catch { }
        try { if (Test-Path -LiteralPath $lockInfoPath) { Remove-Item -LiteralPath $lockInfoPath -Force -ErrorAction SilentlyContinue } } catch { }
    }
    if ($mtx) { $mtx.Dispose() }
}
