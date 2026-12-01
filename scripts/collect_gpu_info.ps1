#Requires -Version 5.1
<#
现场采集：显卡型号、驱动版本、CUDA 能力与 Paddle 是否可用。
不依赖本仓库、不依赖 Python，只要 Windows + PowerShell 5.1 就能跑。

用法（把本文件拷到现场工控机任意目录）：
    powershell -ExecutionPolicy Bypass -File collect_gpu_info.ps1
    powershell -ExecutionPolicy Bypass -File collect_gpu_info.ps1 -OutFile D:\gpu-info.txt

如果现场机器上已经有本仓库，可加 -RepoPath 让脚本顺带验证 Paddle：
    powershell -ExecutionPolicy Bypass -File collect_gpu_info.ps1 -RepoPath D:\develop\my_projects\belt_ocr

判定基准（与 pyproject.toml 锁定的 Paddle CUDA 12.9 构建对齐）：
    Windows 驱动 >= 576.02；GPU 算力需在该 wheel 的架构列表内。
#>
param(
    [string]$OutFile = '',
    [string]$RepoPath = ''
)

$ErrorActionPreference = 'Continue'

$lines = New-Object System.Collections.ArrayList

function Add-Line {
    param([string]$Text = '')
    [void]$lines.Add($Text)
}

function Add-Verdict {
    param([string]$Status, [string]$Text)
    Add-Line ("[{0}] {1}" -f $Status, $Text)
}

# 1. 操作系统 ---------------------------------------------------------------
Add-Line '=== 系统 ==='
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    Add-Line ("{0}  build {1}" -f $os.Caption.Trim(), $os.BuildNumber)
} catch {
    Add-Line ("无法读取操作系统信息：{0}" -f $_.Exception.Message)
}
Add-Line ("PowerShell {0} / {1}" -f $PSVersionTable.PSVersion, $env:PROCESSOR_ARCHITECTURE)

# 2. 所有显示适配器（含核显，区分是否 N 卡） -------------------------------
Add-Line ''
Add-Line '=== 显示适配器（WMI） ==='
$adapters = @()
try {
    $adapters = @(Get-CimInstance Win32_VideoController -ErrorAction Stop)
} catch {
    Add-Line ("读取失败：{0}" -f $_.Exception.Message)
}
if ($adapters.Count -eq 0) {
    Add-Line '未读取到显示适配器'
}
foreach ($adapter in $adapters) {
    $date = ''
    if ($adapter.DriverDate) {
        try { $date = ([datetime]$adapter.DriverDate).ToString('yyyy-MM-dd') } catch { $date = '' }
    }
    # 不打印 AdapterRAM：Win32_VideoController 用 32 位字段，显存大于 4GB 会显示成 4GB 或 0，容易误判。
    Add-Line ("{0} | 驱动 {1} ({2}) | 状态 {3}" -f $adapter.Name, $adapter.DriverVersion, $date, $adapter.Status)
}

# 3. nvidia-smi -------------------------------------------------------------
Add-Line ''
Add-Line '=== NVIDIA（nvidia-smi） ==='
$nvidiaSmi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
$smiQuery = $null
$driverApi = $null
$computeCap = $null
if (-not $nvidiaSmi) {
    Add-Line '未找到 nvidia-smi：未安装 NVIDIA 驱动，或不是 NVIDIA 显卡'
} else {
    $raw = cmd /c "nvidia-smi --query-gpu=name,driver_version,compute_cap,memory.total --format=csv,noheader 2>&1" | Out-String
    $smiQuery = $raw.Trim()
    if ($LASTEXITCODE -ne 0) {
        Add-Line ("nvidia-smi 执行失败：{0}" -f $smiQuery)
    } else {
        foreach ($row in ($smiQuery -split "`r?`n" | Where-Object { $_.Trim() })) {
            $parts = $row.Split(',') | ForEach-Object { $_.Trim() }
            Add-Line ("{0} | 驱动 {1} | 算力 {2} | 显存 {3}" -f $parts[0], $parts[1], $parts[2], $parts[3])
            if (-not $driverApi) { $driverApi = $parts[1] }
            if (-not $computeCap) { $computeCap = $parts[2] }
        }
        $head = cmd /c "nvidia-smi 2>&1" | Out-String
        if ($head -match 'CUDA Version:\s*([0-9.]+)') {
            Add-Line ("驱动支持的 CUDA API 上限：{0}" -f $Matches[1])
        }
    }
}

# 4. Paddle 可用性（可选） ---------------------------------------------------
if ($RepoPath) {
    Add-Line ''
    Add-Line '=== Paddle 运行时（需要仓库 .venv） ==='
    $python = Join-Path $RepoPath '.venv\Scripts\python.exe'
    if (-not (Test-Path $python)) {
        Add-Line ("未找到 {0}；先在仓库根目录执行 uv sync --locked" -f $python)
    } else {
        $probe = cmd /c "`"$python`" -c ""import paddle; print('paddle', paddle.__version__); print('compiled_cuda', paddle.version.cuda()); print('cudnn', paddle.version.cudnn()); paddle.utils.run_check()"" 2>&1" | Out-String
        foreach ($row in ($probe.Trim() -split "`r?`n")) {
            if ($row -match 'Driver API Version|Runtime API Version|Compute Capability|works well|^paddle |^compiled_cuda |^cudnn |ERROR|Error') {
                Add-Line $row.Trim()
            }
        }
    }
}

# 5. 判定 -------------------------------------------------------------------
Add-Line ''
Add-Line '=== 判定（基准：Paddle CUDA 12.9 构建，Windows 驱动 >= 576.02） ==='

$hasNvidia = ($smiQuery -and $smiQuery -notmatch 'not found|Failed')
if (-not $hasNvidia) {
    Add-Verdict 'WARN' '没有可用的 NVIDIA GPU 信息，只能使用 ocr.device: cpu'
} else {
    $driverOk = $false
    $driverText = ''
    if ($driverApi -match '^([0-9]+)\.([0-9]+)') {
        $major = [int]$Matches[1]
        $minor = [int]$Matches[2]
        $driverText = "$major.$minor"
        # 576.02 是本项目锁定的 CUDA 12.9 在 Windows 上的最低驱动。
        $driverOk = ($major -gt 576) -or ($major -eq 576 -and $minor -ge 2)
    }
    if (-not $driverText) {
        Add-Verdict 'WARN' '无法解析驱动版本'
    } elseif ($driverOk) {
        Add-Verdict 'PASS' ("驱动 {0} 满足 CUDA 12.9 的最低要求 576.02" -f $driverText)
    } else {
        Add-Verdict 'FAIL' ("驱动 {0} 低于 576.02：先升级驱动，或改用更低 CUDA 版本的 Paddle 构建" -f $driverText)
    }

    if ($computeCap) {
        $sm = 'sm_' + ($computeCap -replace '\.', '')
        switch ($computeCap) {
            '12.0' { Add-Verdict 'PASS' ("算力 {0}（{1}，Blackwell）需要较新的 cu12x 构建，本项目的 cu129 构建可用" -f $computeCap, $sm) }
            '12.1' { Add-Verdict 'PASS' ("算力 {0}（{1}）需要较新的 cu12x 构建，本项目的 cu129 构建可用" -f $computeCap, $sm) }
            '9.0' { Add-Verdict 'PASS' ("算力 {0}（{1}，Hopper）" -f $computeCap, $sm) }
            '8.9' { Add-Verdict 'PASS' ("算力 {0}（{1}，Ada）" -f $computeCap, $sm) }
            '8.6' { Add-Verdict 'WARN' ("算力 {0}（{1}，Ampere）：需确认该 wheel 的架构列表包含它，否则会报 no kernel image" -f $computeCap, $sm) }
            '8.0' { Add-Verdict 'WARN' ("算力 {0}（{1}，Ampere A100）：需确认该 wheel 的架构列表包含它" -f $computeCap, $sm) }
            '7.5' { Add-Verdict 'WARN' ("算力 {0}（{1}，Turing）：新构建可能不再包含，需确认" -f $computeCap, $sm) }
            default { Add-Verdict 'WARN' ("算力 {0}（{1}）：不在常见支持列表内，需确认 wheel 是否包含该架构" -f $computeCap, $sm) }
        }
    }
}

Add-Line ''
Add-Line '把上面的整段文本发回即可判断能否走 GPU、要不要升驱动。'

# 6. 输出 -------------------------------------------------------------------
$report = ($lines -join [Environment]::NewLine)
Write-Output $report

if ($OutFile) {
    $report | Set-Content -Path $OutFile -Encoding UTF8
    Write-Output ''
    Write-Output ("已写入 {0}" -f $OutFile)
}
