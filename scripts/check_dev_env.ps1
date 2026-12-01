#Requires -Version 5.1
<#
BeltVision 开发环境自检（只读，不修改任何文件）。
用法: powershell -ExecutionPolicy Bypass -File scripts\check_dev_env.ps1
退出码: 0 = 没有失败项（允许警告）; 1 = 有失败项，按提示修复后重跑。
#>
param(
    [switch]$SkipPaddleImport
)

$ErrorActionPreference = 'Continue'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$results = New-Object System.Collections.ArrayList

function Add-Result {
    param([string]$Status, [string]$Name, [string]$Detail)
    [void]$results.Add([pscustomobject]@{ Status = $Status; Name = $Name; Detail = $Detail })
}

function Invoke-CmdLine {
    param([string]$CommandLine)
    $text = cmd /c "$CommandLine 2>&1" | Out-String
    return [pscustomobject]@{ Output = $text.Trim(); Exit = $LASTEXITCODE }
}

function Get-DriveFreeGB {
    param([string]$Name)
    $drive = Get-PSDrive -Name $Name -ErrorAction SilentlyContinue
    if (-not $drive) { return -1 }
    return [math]::Round($drive.Free / 1GB, 1)
}

function Get-DisplayWidth {
    param([string]$Text)
    $width = 0
    foreach ($ch in $Text.ToCharArray()) {
        if ([int]$ch -gt 0x2E7F) { $width += 2 } else { $width += 1 }
    }
    return $width
}

function Format-Row {
    param([string]$Status, [string]$Name, [string]$Detail)
    $pad = 22 - (Get-DisplayWidth $Name)
    if ($pad -lt 1) { $pad = 1 }
    return ("[{0,-4}] {1}{2} {3}" -f $Status, $Name, (' ' * $pad), $Detail)
}

# 1. 平台与架构 -------------------------------------------------------------
$arch = $env:PROCESSOR_ARCHITECTURE
if ($arch -eq 'AMD64' -and [System.Environment]::OSVersion.Platform -eq 'Win32NT') {
    Add-Result 'OK' '平台' "Windows x64 ($([System.Environment]::OSVersion.VersionString))"
} else {
    Add-Result 'FAIL' '平台' "当前 $arch / $([System.Environment]::OSVersion.Platform)；uv.lock 只锁定 win_amd64 与 macOS arm64 的 wheel"
}

# 2. 仓库路径 ---------------------------------------------------------------
if ($repo -match '[^\x00-\x7F]') {
    Add-Result 'FAIL' '仓库路径' "$repo 含非 ASCII 字符；Paddle/OpenCV 的 C++ 层会崩溃，需换到纯英文路径"
} else {
    Add-Result 'OK' '仓库路径' "$repo（纯 ASCII）"
}

# 3. 磁盘 -------------------------------------------------------------------
$repoDrive = (Split-Path -Qualifier $repo).TrimEnd(':')
$repoFree = Get-DriveFreeGB $repoDrive
if ($repoFree -lt 0) {
    Add-Result 'WARN' "磁盘 $repoDrive" '无法读取剩余空间'
} elseif ($repoFree -lt 12) {
    Add-Result 'FAIL' "磁盘 $repoDrive" "剩余 $repoFree GB；仓库侧 .venv 约 4.7 GB，至少需要 12 GB"
} else {
    Add-Result 'OK' "磁盘 $repoDrive" "剩余 $repoFree GB"
}

# cargo 编译目录与 uv 缓存默认落在 %LOCALAPPDATA%，与仓库所在盘无关。
$localFree = Get-DriveFreeGB 'C'
$targetHint = $env:CARGO_TARGET_DIR
if (-not $targetHint) { $targetHint = Join-Path $env:LOCALAPPDATA 'BeltVision\cargo-target' }
$targetDrive = (Split-Path -Qualifier $targetHint).TrimEnd(':')
$targetFree = Get-DriveFreeGB $targetDrive
if ($localFree -lt 0) {
    Add-Result 'WARN' '磁盘 C:（缓存盘）' '无法读取剩余空间'
} elseif ($localFree -lt 6) {
    Add-Result 'FAIL' '磁盘 C:（缓存盘）' "剩余 $localFree GB；cargo 产物约 4.8 GB + uv 缓存约 6.8 GB 默认都写 C 盘，可设 CARGO_TARGET_DIR / UV_CACHE_DIR 改到数据盘"
} elseif ($localFree -lt 12) {
    Add-Result 'WARN' '磁盘 C:（缓存盘）' "剩余 $localFree GB；首次编译前建议清理，或把 CARGO_TARGET_DIR / UV_CACHE_DIR 改到数据盘"
} else {
    Add-Result 'OK' '磁盘 C:（缓存盘）' "剩余 $localFree GB"
}

# 4. 工具链 -----------------------------------------------------------------
$git = Get-Command git -ErrorAction SilentlyContinue
if ($git) {
    $v = (git --version)
    Add-Result 'OK' 'git' $v
} else {
    Add-Result 'FAIL' 'git' '未找到 git'
}

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) {
    Add-Result 'FAIL' 'uv' '未找到 uv；Windows 可用 winget install --id astral-sh.uv -e 安装'
} else {
    $uvVer = (uv --version) -replace '^uv\s+', ''
    Add-Result 'OK' 'uv' $uvVer
    $lock = Invoke-CmdLine 'uv lock --check'
    if ($lock.Exit -eq 0) {
        Add-Result 'OK' 'uv.lock 一致性' 'uv.lock 与 pyproject.toml 匹配'
    } else {
        Add-Result 'FAIL' 'uv.lock 一致性' "uv lock --check 失败（退出码 $($lock.Exit)）；不要手改锁文件，先确认 git 是否完整"
    }
}

$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if (-not $nodeCmd) {
    Add-Result 'FAIL' 'Node.js' '未找到 node；需要 ^20.19.0 或 >=22.12.0'
} else {
    $nodeVer = (node -v).TrimStart('v')
    $parts = $nodeVer.Split('.')
    $major = [int]$parts[0]
    $minor = [int]$parts[1]
    $nodeOk = ($major -eq 20 -and $minor -ge 19) -or ($major -ge 22)
    if ($nodeOk) {
        Add-Result 'OK' 'Node.js' "$nodeVer（满足 Vite 7 要求）"
    } else {
        Add-Result 'FAIL' 'Node.js' "$nodeVer 不满足 ^20.19.0 或 >=22.12.0"
    }
}

$npmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
if ($npmCmd) {
    $npmVer = (cmd /c "npm.cmd -v 2>&1" | Out-String).Trim()
    Add-Result 'OK' 'npm' $npmVer
} else {
    Add-Result 'FAIL' 'npm' '未找到 npm.cmd（PowerShell 下用 npm.cmd，避免 npm.ps1 被执行策略拦截）'
}

$rustc = Get-Command rustc -ErrorAction SilentlyContinue
if (-not $rustc) {
    Add-Result 'FAIL' 'Rust' '未找到 rustc；需要 >= 1.85，可用 rustup 安装 stable-msvc'
} else {
    $rustVer = (rustc --version) -replace '^rustc\s+', ''
    $rustNum = [version](($rustVer -split '\s+')[0])
    if ($rustNum -ge [version]'1.85') {
        Add-Result 'OK' 'Rust' $rustVer
    } else {
        Add-Result 'FAIL' 'Rust' "$rustVer 低于 1.85，执行 rustup update stable"
    }
}

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
if (Test-Path $vswhere) {
    $vcPath = (& $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath 2>$null | Out-String).Trim()
    if ($vcPath) {
        Add-Result 'OK' 'MSVC C++ 生成工具' $vcPath
    } else {
        Add-Result 'FAIL' 'MSVC C++ 生成工具' 'vswhere 未找到 VC Tools 组件；安装 VS Build Tools 并勾选“使用 C++ 的桌面开发”'
    }
} else {
    Add-Result 'FAIL' 'MSVC C++ 生成工具' '未找到 vswhere.exe；未安装 Visual Studio Build Tools'
}

$webviewKeys = @(
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
    'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
)
$webviewVer = $null
foreach ($key in $webviewKeys) {
    if (Test-Path $key) {
        $pv = (Get-ItemProperty $key -ErrorAction SilentlyContinue).pv
        if ($pv) { $webviewVer = $pv; break }
    }
}
if ($webviewVer) {
    Add-Result 'OK' 'WebView2 运行时' $webviewVer
} elseif (Test-Path (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\EdgeWebView\Application')) {
    Add-Result 'OK' 'WebView2 运行时' '已安装（注册表未读到版本号）'
} else {
    Add-Result 'FAIL' 'WebView2 运行时' '未安装；下方链接“WebView2 Evergreen Runtime”'
}

# 5. 依赖是否已装 -----------------------------------------------------------
$venvPython = Join-Path $repo '.venv\Scripts\python.exe'
if (Test-Path $venvPython) {
    $pyVer = (& $venvPython -V 2>&1 | Out-String).Trim()
    Add-Result 'OK' '仓库 .venv' "$pyVer（$venvPython）"
    if ($SkipPaddleImport) {
        Add-Result 'WARN' 'Python 依赖' '已跳过导入验证（-SkipPaddleImport）'
    } else {
        $probe = Invoke-CmdLine "`"$venvPython`" -c ""import paddle, paddleocr, fastapi, cv2; print(paddle.__version__, paddleocr.__version__)"" 2>NUL"
        if ($probe.Exit -eq 0) {
            # paddle 导入时会往 stdout 打 ccache 探测信息，只取版本行。
            $versionLines = @($probe.Output -split "`r?`n" | Where-Object { $_ -match '^\d+\.\d+\.\d+ \d+\.\d+\.\d+$' })
            $versionText = if ($versionLines.Count -gt 0) { $versionLines[-1] } else { '版本号未解析到' }
            Add-Result 'OK' 'Python 依赖' "可导入 paddle/paddleocr/fastapi/cv2（paddle/paddleocr $versionText）"
        } else {
            Add-Result 'FAIL' 'Python 依赖' "导入失败：$($probe.Output)；执行 uv sync --locked（首次约 1.1 GB 下载）"
        }
    }
} else {
    Add-Result 'FAIL' '仓库 .venv' '不存在；在仓库根目录执行 uv sync --locked'
}

$vitePkg = Join-Path $repo 'desktop\node_modules\vite\package.json'
$tauriCmd = Join-Path $repo 'desktop\node_modules\.bin\tauri.cmd'
if ((Test-Path $vitePkg) -and (Test-Path $tauriCmd)) {
    Add-Result 'OK' '前端依赖' 'desktop\node_modules 已安装（vite + tauri CLI）'
} else {
    Add-Result 'FAIL' '前端依赖' '缺失；执行 npm.cmd --prefix desktop ci'
}

# 6. 启动前置：端口与残留进程 -----------------------------------------------
$listener = Get-NetTCPConnection -LocalPort 1421 -ErrorAction SilentlyContinue
if ($listener) {
    Add-Result 'FAIL' '端口 1421' "已被 PID $($listener[0].OwningProcess) 占用；Vite 使用 strictPort，必须先释放"
} else {
    Add-Result 'OK' '端口 1421' '空闲'
}

$stale = Get-Process -Name 'beltvision-desktop' -ErrorAction SilentlyContinue
if ($stale) {
    Add-Result 'WARN' '桌面端进程' "已有 beltvision-desktop（PID $($stale.Id -join ', ')）；启动前先执行 scripts\dev_desktop.ps1 -Action stop"
} else {
    Add-Result 'OK' '桌面端进程' '没有残留实例'
}

# 7. 输出 -------------------------------------------------------------------
Write-Host ''
Write-Host "BeltVision 开发环境自检  ($repo)"
Write-Host ('-' * 78)
foreach ($item in $results) {
    Write-Host (Format-Row $item.Status $item.Name $item.Detail)
}
Write-Host ('-' * 78)

$fails = @($results | Where-Object { $_.Status -eq 'FAIL' })
$warns = @($results | Where-Object { $_.Status -eq 'WARN' })
Write-Host ("通过 {0} 项，警告 {1} 项，失败 {2} 项" -f ($results.Count - $fails.Count - $warns.Count), $warns.Count, $fails.Count)

if ($fails.Count -gt 0) {
    Write-Host ''
    Write-Host '存在失败项，按上面的提示处理后重跑本脚本。'
    exit 1
}

if ($warns.Count -gt 0) {
    Write-Host ''
    Write-Host '警告项不阻塞启动，但请确认已理解原因。'
}

Write-Host ''
Write-Host '环境就绪：scripts\dev_desktop.ps1 -Action start'
exit 0
