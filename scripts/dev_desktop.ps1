#Requires -Version 5.1
<#
BeltVision 桌面开发版启停（Windows）。
  scripts\dev_desktop.ps1 -Action start      后台启动 Vite + Tauri + 本机后端，等到 1421 就绪并验收
  scripts\dev_desktop.ps1 -Action status     查看端口、进程、数据库和日志尾部
  scripts\dev_desktop.ps1 -Action stop       优雅关闭（关窗口，必要时强杀进程树）并清理 SQLite 旁文件
  scripts\dev_desktop.ps1 -Action restart

参数:
  -CargoTargetDir  覆盖 cargo 编译目录；默认沿用 CARGO_TARGET_DIR，否则 %LOCALAPPDATA%\BeltVision\cargo-target
  -TimeoutSeconds  启动等待上限，默认 600 秒

不要用 start-desktop.cmd 做自动化：它失败时会 pause 卡住终端。
#>
param(
    [ValidateSet('start', 'stop', 'status', 'restart')]
    [string]$Action = 'start',
    [string]$CargoTargetDir = '',
    [int]$TimeoutSeconds = 600
)

$ErrorActionPreference = 'Continue'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$runtimeDir = Join-Path $repo 'runtime'
$logPath = Join-Path $runtimeDir 'tauri-dev.log'
$pidPath = Join-Path $runtimeDir 'tauri-dev.pid'
$viteUrl = 'http://127.0.0.1:1421/'
$dbPath = Join-Path $repo 'database\beltvision.sqlite3'

function Get-HttpCode {
    param([string]$Url)
    $code = cmd /c "curl.exe -s -o NUL -w ""%{http_code}"" --noproxy ""*"" $Url 2>NUL"
    return ($code | Out-String).Trim()
}

function Get-PortOwner {
    param([int]$Port)
    $conn = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue
    if ($conn) { return @($conn)[0].OwningProcess }
    return 0
}

function Get-AppProcess {
    return Get-Process -Name 'beltvision-desktop' -ErrorAction SilentlyContinue
}

function Wait-PortFree {
    param([int]$Port, [int]$Seconds = 15)
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if ((Get-PortOwner $Port) -eq 0) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return ((Get-PortOwner $Port) -eq 0)
}

function Show-LogTail {
    param([int]$Lines = 30)
    if (Test-Path $logPath) {
        Write-Host "--- $logPath（最后 $Lines 行）---"
        # 用 Write-Host 输出，避免日志混进函数的返回值被当成退出码；顺手剥掉 cargo 的 ANSI 颜色码。
        Get-Content $logPath -Tail $Lines -Encoding UTF8 -ErrorAction SilentlyContinue | ForEach-Object {
            Write-Host ([regex]::Replace($_, "$([char]27)\[[0-9;]*m", ''))
        }
        Write-Host '--- 结束 ---'
    }
}

function Get-CargoTargetDir {
    if ($CargoTargetDir) { return $CargoTargetDir }
    if ($env:CARGO_TARGET_DIR) { return $env:CARGO_TARGET_DIR }
    return (Join-Path $env:LOCALAPPDATA 'BeltVision\cargo-target')
}

function Start-Desktop {
    if (Get-AppProcess) {
        Write-Host '失败：已有 beltvision-desktop 在运行。先执行 -Action stop。'
        return 1
    }
    $owner = Get-PortOwner 1421
    if ($owner -ne 0) {
        Write-Host "失败：端口 1421 已被 PID $owner 占用。Vite 使用 strictPort，必须先释放。"
        return 1
    }
    if (-not (Test-Path (Join-Path $repo '.venv\Scripts\python.exe'))) {
        Write-Host '失败：仓库 .venv 不存在。先执行 uv sync --locked。'
        return 1
    }
    if (-not (Test-Path (Join-Path $repo 'desktop\node_modules\.bin\tauri.cmd'))) {
        Write-Host '失败：desktop\node_modules 未安装。先执行 npm.cmd --prefix desktop ci。'
        return 1
    }

    $target = Get-CargoTargetDir
    if (-not (Test-Path $target)) { New-Item -ItemType Directory -Path $target -Force | Out-Null }
    $targetDrive = (Split-Path -Qualifier $target).TrimEnd(':')
    $drive = Get-PSDrive -Name $targetDrive -ErrorAction SilentlyContinue
    if ($drive -and ($drive.Free / 1GB) -lt 10) {
        Write-Host ("提示：cargo 编译目录 $target 所在盘仅剩 {0} GB，首次编译可能写满。可用 -CargoTargetDir 换盘。" -f [math]::Round($drive.Free / 1GB, 1))
    }

    $env:CARGO_TARGET_DIR = $target
    if (-not (Test-Path $runtimeDir)) { New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null }
    if (Test-Path $logPath) { Remove-Item $logPath -Force -ErrorAction SilentlyContinue }

    Write-Host "启动中：cargo 目录 = $target"
    $launch = "npm.cmd --prefix desktop run tauri:dev > `"$logPath`" 2>&1"
    $proc = Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', $launch -WorkingDirectory $repo -WindowStyle Hidden -PassThru
    Set-Content -Path $pidPath -Value $proc.Id -Encoding ASCII

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $ready = $false
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 1500
        if ((Get-HttpCode $viteUrl) -eq '200') { $ready = $true; break }
        $proc.Refresh()
        if ($proc.HasExited -and -not (Get-AppProcess)) {
            Write-Host '失败：启动进程提前退出。'
            Show-LogTail 40
            return 1
        }
    }

    if (-not $ready) {
        Write-Host "失败：$TimeoutSeconds 秒内 $viteUrl 未返回 200。"
        Show-LogTail 40
        return 1
    }

    # 等后端把启动完成写进日志（最多再等 20 秒）
    $appReady = $false
    $logDeadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $logDeadline) {
        if ((Test-Path $logPath) -and (Select-String -Path $logPath -Pattern 'Application startup complete' -Quiet)) { $appReady = $true; break }
        Start-Sleep -Milliseconds 500
    }

    $app = Get-AppProcess
    $code = Get-HttpCode $viteUrl
    Write-Host ''
    Write-Host '=== 启动验收 ==='
    Write-Host ("1) GET {0} -> {1}" -f $viteUrl, $code)
    if ($app) {
        Write-Host ("2) 进程 beltvision-desktop = PID {0}，窗口标题 = '{1}'" -f ($app.Id -join ','), $app.MainWindowTitle)
    } else {
        Write-Host '2) 进程 beltvision-desktop = 未找到（失败）'
    }
    Write-Host ("3) 日志 startup complete = {0}" -f $(if ($appReady) { '是' } else { '未在 20 秒内出现，请查看日志' }))
    Write-Host ("4) 数据库存在 = {0}" -f $(if (Test-Path $dbPath) { '是' } else { '否（后端尚未建库）' }))
    Write-Host ("日志：{0}" -f $logPath)

    if (($code -eq '200') -and $app -and $appReady) {
        Write-Host ''
        Write-Host '启动成功。停止：scripts\dev_desktop.ps1 -Action stop'
        return 0
    }
    return 1
}

function Stop-Desktop {
    $app = Get-AppProcess
    if ($app) {
        Write-Host ("关闭窗口：PID {0}" -f ($app.Id -join ','))
        foreach ($p in $app) {
            $p.CloseMainWindow() | Out-Null
        }
        $deadline = (Get-Date).AddSeconds(20)
        while ((Get-Date) -lt $deadline) {
            if (-not (Get-AppProcess)) { break }
            Start-Sleep -Milliseconds 500
        }
    }

    if (Get-AppProcess) {
        Write-Host '窗口未退出，强制结束桌面进程。'
        taskkill /IM beltvision-desktop.exe /T /F > $null 2>&1
        Start-Sleep -Seconds 2
    }

    if (Test-Path $pidPath) {
        $savedPid = (Get-Content $pidPath -ErrorAction SilentlyContinue | Out-String).Trim()
        if ($savedPid -and (Get-Process -Id $savedPid -ErrorAction SilentlyContinue)) {
            taskkill /PID $savedPid /T /F > $null 2>&1
        }
        Remove-Item $pidPath -Force -ErrorAction SilentlyContinue
    }

    $owner = Get-PortOwner 1421
    if ($owner -ne 0) {
        Write-Host ("结束占用 1421 的进程：PID {0}" -f $owner)
        taskkill /PID $owner /T /F > $null 2>&1
    }

    $freed = Wait-PortFree 1421 15

    # 强制结束后可能残留 SQLite 旁文件，打开一次即可让 SQLite 回收。
    # 后端进程刚退出时数据库可能仍被持有，重试几次再判定。
    $py = Join-Path $repo '.venv\Scripts\python.exe'
    if ((Test-Path $dbPath) -and (Test-Path $py)) {
        for ($i = 0; $i -lt 6; $i++) {
            if (-not (Test-Path ($dbPath + '-wal')) -and -not (Test-Path ($dbPath + '-shm'))) { break }
            & $py -c "import sqlite3; sqlite3.connect(r'$dbPath', timeout=5).close()" 2>&1 | Out-Null
            Start-Sleep -Milliseconds 800
        }
    }

    $wal = Test-Path ($dbPath + '-wal')
    $shm = Test-Path ($dbPath + '-shm')
    Write-Host ''
    Write-Host '=== 停止结果 ==='
    Write-Host ("1) 端口 1421 释放 = {0}" -f $(if ($freed) { '是' } else { '否' }))
    Write-Host ("2) beltvision-desktop 残留 = {0}" -f $(if (Get-AppProcess) { '有' } else { '无' }))
    Write-Host ("3) SQLite 旁文件 = {0}" -f $(if ($wal -or $shm) { '仍有 wal/shm（无害，下次打开数据库会自动恢复）' } else { '已清理' }))
    if ($freed -and -not (Get-AppProcess)) { return 0 }
    return 1
}

function Show-Status {
    $code = Get-HttpCode $viteUrl
    $owner = Get-PortOwner 1421
    $app = Get-AppProcess
    Write-Host '=== 桌面端状态 ==='
    Write-Host ("端口 1421：{0}" -f $(if ($owner -ne 0) { "监听中（PID $owner）" } else { '空闲' }))
    Write-Host ("接口探测：HTTP {0}" -f $code)
    if ($app) {
        Write-Host ("进程：PID {0}，窗口 '{1}'，响应 {2}" -f ($app.Id -join ','), $app.MainWindowTitle, $app.Responding)
    } else {
        Write-Host '进程：未运行'
    }
    if (Test-Path $dbPath) {
        $info = Get-Item $dbPath
        Write-Host ("数据库：{0}（{1} KB，{2}）" -f $dbPath, [math]::Round($info.Length / 1KB, 0), $info.LastWriteTime)
    } else {
        Write-Host '数据库：尚未创建'
    }
    Show-LogTail 10
    if ($app -and $owner -ne 0) { return 0 }
    return 1
}

switch ($Action) {
    'start' { $code = Start-Desktop; exit $code }
    'stop' { $code = Stop-Desktop; exit $code }
    'restart' {
        $stopCode = Stop-Desktop
        if ($stopCode -ne 0) { Write-Host '停止未完成，放弃重启。'; exit $stopCode }
        $code = Start-Desktop
        exit $code
    }
    'status' { $code = Show-Status; exit $code }
}
