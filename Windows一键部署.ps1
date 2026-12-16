<#
.SYNOPSIS
  DigitalPlat 自动续期 Windows 一键部署脚本。

.DESCRIPTION
  - 检查或安装 Python 3.10+ 与 Google Chrome/Edge。
  - 创建 .venv 并安装 requirements.txt 中的依赖。
  - 创建/更新 config.json（仅在账号信息缺失时提示输入）。
  - 注册 Windows 计划任务（默认每天 09:10 与 21:10）。
  - 除非指定 -SkipTest，否则执行一次 --force-login --dry-run 验证。

.PARAMETER SkipTest
  不执行浏览器登录 dry-run 验证。

.PARAMETER NoSchedule
  不注册 Windows 计划任务。

.PARAMETER Times
  每日运行时间，多个时间用英文逗号分隔，默认 "09:10,21:10"。

.PARAMETER TaskName
  计划任务名称，默认 "DigitalPlatAutoRenew"。
#>
param(
    [switch]$SkipTest,
    [switch]$NoSchedule,
    [string]$Times = "09:10,21:10",
    [string]$TaskName = "DigitalPlatAutoRenew"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

try { chcp.com 65001 > $null } catch {}
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [Console]::InputEncoding = $utf8
    [Console]::OutputEncoding = $utf8
    $OutputEncoding = $utf8
} catch {}
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"

function Write-Step([string]$Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Fail([string]$Message) {
    Write-Host "[错误] $Message" -ForegroundColor Red
    exit 1
}

function Test-IsAdmin {
    try {
        $id = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($id)
        return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {
        return $false
    }
}

function Test-PythonExe([string]$Exe) {
    if (-not $Exe) { return $false }
    if (-not (Test-Path -LiteralPath $Exe)) { return $false }
    try {
        $out = & $Exe -c "import sys; print(sys.executable); print(sys.version_info[0]*100 + sys.version_info[1])" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $false }
        $lines = @($out)
        if ($lines.Count -lt 2) { return $false }
        $ver = [int]($lines[1].ToString().Trim())
        return ($ver -ge 310)
    } catch {
        return $false
    }
}

function Find-Python {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:DIGITALPLAT_PYTHON) { $candidates.Add($env:DIGITALPLAT_PYTHON) }

    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($tag in @("-3.12", "-3.11", "-3.13", "-3")) {
            try {
                $p = & $pyLauncher.Source $tag -c "import sys; print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $p) {
                    $p = (@($p) | Select-Object -First 1).ToString().Trim()
                    if ($p) { $candidates.Add($p) }
                }
            } catch {}
        }
    }

    $pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($pyCmd -and ($pyCmd.Source -notmatch "WindowsApps")) { $candidates.Add($pyCmd.Source) }

    $known = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        "C:\Python312\python.exe",
        "C:\Python311\python.exe",
        "C:\Program Files\Python312\python.exe",
        "C:\Program Files\Python311\python.exe"
    )
    foreach ($k in $known) { if ($k) { $candidates.Add($k) } }

    foreach ($c in $candidates) {
        if (Test-PythonExe $c) {
            try {
                $real = & $c -c "import sys; print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $real) {
                    $real = (@($real) | Select-Object -First 1).ToString().Trim()
                    if ($real -and (Test-PythonExe $real)) { return $real }
                }
            } catch {}
            return $c
        }
    }
    return $null
}

function Install-Python {
    Write-Host "未找到 Python 3.10+，正在尝试安装 Python 3.12..." -ForegroundColor Yellow
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        try {
            & $winget.Source install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements --silent
        } catch {
            Write-Host "winget 安装 Python 失败：$($_.Exception.Message)" -ForegroundColor Yellow
        }
        $found = Find-Python
        if ($found) { return $found }
    }

    $installer = Join-Path $env:TEMP "python-3.12.10-amd64.exe"
    $url = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe"
    Write-Host "正在下载 $url ..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
    $proc = Start-Process -FilePath $installer -ArgumentList "/quiet", "InstallAllUsers=1", "PrependPath=1", "Include_test=0" -Wait -PassThru
    if ($proc.ExitCode -ne 0) { Fail "Python 安装程序退出码：$($proc.ExitCode)。" }
    Remove-Item $installer -Force -ErrorAction SilentlyContinue
    return (Find-Python)
}

function Find-Chrome {
    $candidates = @()
    if ($env:CHROME_PATH) { $candidates += $env:CHROME_PATH }
    if ($env:ProgramFiles) {
        $candidates += (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe")
        $candidates += (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe")
    }
    if (${env:ProgramFiles(x86)}) {
        $candidates += (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe")
        $candidates += (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe")
    }
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) { return $c }
    }
    return $null
}

function Install-Chrome {
    Write-Host "未找到 Chrome/Edge，正在尝试安装 Google Chrome..." -ForegroundColor Yellow
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($winget) {
        try {
            & $winget.Source install -e --id Google.Chrome --accept-package-agreements --accept-source-agreements --silent
        } catch {
            Write-Host "winget 安装 Chrome 失败：$($_.Exception.Message)" -ForegroundColor Yellow
        }
        $found = Find-Chrome
        if ($found) { return $found }
    }

    $msi = Join-Path $env:TEMP "GoogleChromeStandaloneEnterprise64.msi"
    $url = "https://dl.google.com/chrome/install/GoogleChromeStandaloneEnterprise64.msi"
    Write-Host "正在下载 $url ..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $url -OutFile $msi -UseBasicParsing
    $proc = Start-Process -FilePath "msiexec.exe" -ArgumentList "/i", "`"$msi`"", "/qn", "/norestart" -Wait -PassThru
    if ($proc.ExitCode -ne 0 -and $proc.ExitCode -ne 3010) {
        Fail "Chrome MSI 安装程序退出码：$($proc.ExitCode)。"
    }
    Remove-Item $msi -Force -ErrorAction SilentlyContinue
    return (Find-Chrome)
}

function Run-PythonCode([string]$PythonExe, [string]$Code) {
    $tmp = Join-Path $env:TEMP ("digitalplat_" + [guid]::NewGuid().ToString("N") + ".py")
    try {
        [IO.File]::WriteAllText($tmp, $Code, (New-Object Text.UTF8Encoding($false)))
        $null = & $PythonExe $tmp
        $rc = $LASTEXITCODE
        return $rc
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
}

function Read-PlainPassword {
    $secure = Read-Host "请输入 DigitalPlat 密码" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

$scriptFilePath = $MyInvocation.MyCommand.Path
if ($env:DIGITALPLAT_HOME) {
    $AppDir = $env:DIGITALPLAT_HOME
} elseif ($scriptFilePath) {
    $AppDir = Split-Path -Parent $scriptFilePath
} else {
    $AppDir = Join-Path $HOME "DigitalPlat自动续期"
}
$ConfigPath = Join-Path $AppDir "config.json"
$ExamplePath = Join-Path $AppDir "config.example.json"
$ScriptPath = Join-Path $AppDir "digitalplat_renew.py"
$VenvDir = Join-Path $AppDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$Requirements = Join-Path $AppDir "requirements.txt"
$RepoZipUrl = if ($env:DIGITALPLAT_REPO_ZIP) { $env:DIGITALPLAT_REPO_ZIP } else { "https://github.com/187325/DigitalPlat/archive/refs/heads/main.zip" }

if (-not (Test-Path -LiteralPath $ScriptPath) -or -not (Test-Path -LiteralPath $Requirements)) {
    Write-Host "正在从 GitHub 下载项目文件到 $AppDir ..."
    $tmpId = [guid]::NewGuid().ToString("N")
    $zipPath = Join-Path $env:TEMP ("digitalplat_repo_" + $tmpId + ".zip")
    $extractDir = Join-Path $env:TEMP ("digitalplat_repo_" + $tmpId)
    try {
        New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
        if (Test-Path -LiteralPath $RepoZipUrl -PathType Leaf) {
            Copy-Item -LiteralPath $RepoZipUrl -Destination $zipPath -Force
        } else {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
            Invoke-WebRequest -Uri $RepoZipUrl -OutFile $zipPath -UseBasicParsing
        }
        Expand-Archive -LiteralPath $zipPath -DestinationPath $extractDir -Force
        $repoRoot = Get-ChildItem -LiteralPath $extractDir -Directory | Select-Object -First 1
        if (-not $repoRoot) { throw "仓库压缩包为空。" }
        Copy-Item -Path (Join-Path $repoRoot.FullName "*") -Destination $AppDir -Recurse -Force
        Write-Host "项目文件下载完成。"
    } catch {
        Fail "下载项目文件失败：$($_.Exception.Message)"
    } finally {
        Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $extractDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if (-not (Test-Path -LiteralPath $ScriptPath)) { Fail "未在 Windows一键部署.ps1 同目录找到 digitalplat_renew.py（$AppDir）。" }
if (-not (Test-Path -LiteralPath $Requirements)) { Fail "未找到 requirements.txt（$Requirements）。" }

$isAdmin = Test-IsAdmin
if (-not $isAdmin) {
    Write-Host "[警告] 当前不是管理员权限；安装系统组件和注册计划任务可能失败。" -ForegroundColor Yellow
}

Write-Step "1/6 检查 Python"
$python = Find-Python
if (-not $python) {
    $python = Install-Python
}
if (-not $python) { Fail "未找到可用的 Python 3.10+，请安装 Python 3.12 或更高版本后重新运行本脚本。" }
Write-Host "Python 路径：$python"

Write-Step "2/6 检查 Chrome/Edge"
$chrome = Find-Chrome
if (-not $chrome) {
    $chrome = Install-Chrome
}
if (-not $chrome) { Fail "未找到 Chrome/Edge，请安装 Google Chrome 后重新运行本脚本。" }
Write-Host "浏览器：$chrome"

Write-Step "3/6 创建虚拟环境并安装依赖"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    & $python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) { Fail "创建虚拟环境失败：$VenvDir。" }
}
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { Write-Host "[警告] pip 升级失败，继续使用现有 pip。" -ForegroundColor Yellow }
& $VenvPython -m pip install -r $Requirements
if ($LASTEXITCODE -ne 0) {
    Write-Host "默认 pip 源安装失败，改用 https://pypi.org/simple 重试..." -ForegroundColor Yellow
    & $VenvPython -m pip install --index-url https://pypi.org/simple -r $Requirements
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "pypi.org 源安装失败，改用 https://mirrors.aliyun.com/pypi/simple/ 重试..." -ForegroundColor Yellow
    & $VenvPython -m pip install --index-url https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com -r $Requirements
}
if ($LASTEXITCODE -ne 0) { Fail "pip install -r requirements.txt 失败，请检查网络或代理，也可手动执行 pip 安装。" }

Write-Step "4/6 配置账号信息"
if (-not (Test-Path -LiteralPath $ConfigPath)) {
    if (Test-Path -LiteralPath $ExamplePath) {
        Copy-Item -LiteralPath $ExamplePath -Destination $ConfigPath -Force
    } else {
        [IO.File]::WriteAllText($ConfigPath, "{`n  `"email`": `"`",`n  `"password`": `"`",`n  `"base_url`": `"https://dashboard.digitalplat.org`",`n  `"schedule_time`": `"09:10`",`n  `"task_name`": `"DigitalPlatAutoRenew`",`n  `"data_dir`": `"data`",`n  `"log_dir`": `"logs`"`n}`n", (New-Object Text.UTF8Encoding($false)))
    }
}

$env:DP_CONFIG_PATH = $ConfigPath
$checkCode = @'
import json, os, pathlib
p = pathlib.Path(os.environ["DP_CONFIG_PATH"])
raw = {}
if p.exists():
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
e = str(raw.get("email") or os.environ.get("DIGITALPLAT_EMAIL") or "").strip()
pw = str(raw.get("password") or os.environ.get("DIGITALPLAT_PASSWORD") or "")
flags = ""
if not e or "example.com" in e.lower():
    flags += "M"
if not pw or pw == "***":
    flags += "P"
print(flags)
'@
$checkTmp = Join-Path $env:TEMP ("digitalplat_check_" + [guid]::NewGuid().ToString("N") + ".py")
try {
    [IO.File]::WriteAllText($checkTmp, $checkCode, (New-Object Text.UTF8Encoding($false)))
    $checkOut = & $VenvPython $checkTmp
    $checkRc = $LASTEXITCODE
} finally {
    Remove-Item $checkTmp -Force -ErrorAction SilentlyContinue
}
if ($checkRc -ne 0) { Fail "读取 config.json 失败。" }
$missing = (@($checkOut) | Select-Object -First 1).ToString().Trim()

if ($missing -ne "") {
    Write-Host "config.json 中账号信息不完整。" -ForegroundColor Yellow
    if ($missing -match "M") {
        $email = Read-Host "请输入 DigitalPlat 邮箱"
        if (-not $email) { Fail "邮箱不能为空。" }
        $env:DIGITALPLAT_EMAIL = $email
    }
    if ($missing -match "P") {
        $password = Read-PlainPassword
        if (-not $password) { Fail "密码不能为空。" }
        $env:DIGITALPLAT_PASSWORD = $password
    }
}

$saveCode = @'
import json, os, pathlib
p = pathlib.Path(os.environ["DP_CONFIG_PATH"])
try:
    raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
except Exception:
    raw = {}
raw.setdefault("base_url", "https://dashboard.digitalplat.org")
raw.setdefault("schedule_time", "09:10")
raw.setdefault("task_name", "DigitalPlatAutoRenew")
raw.setdefault("data_dir", "data")
raw.setdefault("log_dir", "logs")
if os.environ.get("DIGITALPLAT_EMAIL"):
    raw["email"] = os.environ["DIGITALPLAT_EMAIL"].strip()
if os.environ.get("DIGITALPLAT_PASSWORD"):
    raw["password"] = os.environ["DIGITALPLAT_PASSWORD"]
if os.environ.get("DIGITALPLAT_TASK_NAME"):
    raw["task_name"] = os.environ["DIGITALPLAT_TASK_NAME"]
p.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("config saved")
'@
$env:DIGITALPLAT_TASK_NAME = $TaskName
$saveRc = Run-PythonCode $VenvPython $saveCode
if ($saveRc -ne 0) { Fail "保存 config.json 失败。" }
Remove-Item Env:DIGITALPLAT_EMAIL -ErrorAction SilentlyContinue
Remove-Item Env:DIGITALPLAT_PASSWORD -ErrorAction SilentlyContinue
Remove-Item Env:DIGITALPLAT_TASK_NAME -ErrorAction SilentlyContinue
Remove-Item Env:DP_CONFIG_PATH -ErrorAction SilentlyContinue

foreach ($d in @("data", "logs")) {
    $p = Join-Path $AppDir $d
    if (-not (Test-Path -LiteralPath $p)) { New-Item -ItemType Directory -Path $p | Out-Null }
}

Write-Step "5/6 注册 Windows 计划任务"
if ($NoSchedule) {
    Write-Host "已跳过计划任务注册（-NoSchedule）。" -ForegroundColor Yellow
} else {
    $parsedTimes = @()
    foreach ($t in ($Times -split ",")) {
        $t = $t.Trim()
        if ($t -notmatch '^([01]?\d|2[0-3]):([0-5]\d)$') { Fail "时间格式无效：'$t'。应为 HH:mm，例如 09:10,21:10。" }
        $parts = $t.Split(":")
        $anchor = (Get-Date).Date.AddHours([int]$parts[0]).AddMinutes([int]$parts[1])
        $parsedTimes += $anchor
    }
    if ($parsedTimes.Count -eq 0) { Fail "未提供任何定时时间。" }

    $logFile = Join-Path $AppDir "logs\windows_task.log"
    $cmdArgs = "/c `"`"$VenvPython`" -u `"$ScriptPath`" --force-login --once >> `"$logFile`" 2>&1`""
    $action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmdArgs -WorkingDirectory $AppDir
    $triggers = @()
    foreach ($anchor in $parsedTimes) {
        $triggers += New-ScheduledTaskTrigger -Daily -At $anchor
    }
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20)
    $currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    try {
        $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Highest
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Force | Out-Null
        Write-Host "计划任务 '$TaskName' 已注册：每天 $Times（当前用户，需要交互式桌面环境）。"
        Write-Host "任务日志：$logFile"
    } catch {
        Write-Host "[警告] Register-ScheduledTask 注册失败：$($_.Exception.Message)" -ForegroundColor Yellow
        Write-Host "回退到 digitalplat_renew.py --install-task（仅首次）..." -ForegroundColor Yellow
        $firstTime = $Times.Split(",")[0].Trim()
        & $VenvPython $ScriptPath --install-task --at $firstTime
        if ($LASTEXITCODE -ne 0) { Fail "计划任务注册失败，请以管理员身份重试。" }
    }
}

Write-Step "6/6 验证"
if ($SkipTest) {
    Write-Host "已跳过浏览器登录验证（-SkipTest）。" -ForegroundColor Yellow
} else {
    Write-Host "正在执行浏览器登录验证（dry-run），可能会打开 Chrome，请等待约 1–2 分钟..."
    & $VenvPython -u $ScriptPath --force-login --dry-run
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[警告] 浏览器登录验证失败（退出码 $LASTEXITCODE）。" -ForegroundColor Yellow
        Write-Host "环境已安装，请查看 logs\renewal.log 后重试：" -ForegroundColor Yellow
        Write-Host "  `"$VenvPython`" -u `"$ScriptPath`" --force-login --dry-run -v"
        exit 3
    }
    Write-Host "浏览器登录验证成功。" -ForegroundColor Green
}

Write-Host ""
Write-Host "部署完成。" -ForegroundColor Green
Write-Host "  项目目录：$AppDir"
Write-Host "  Python  ：$VenvPython"
Write-Host "  浏览器  ：$chrome"
Write-Host "  配置文件：$ConfigPath"
Write-Host "  日志文件：$(Join-Path $AppDir 'logs\renewal.log')"
Write-Host ""
Write-Host "手动检查：`"$VenvPython`" -u `"$ScriptPath`" --force-login --dry-run"
Write-Host "手动续期：`"$VenvPython`" -u `"$ScriptPath`" --force-login --once"
Write-Host "删除任务：Unregister-ScheduledTask -TaskName `"$TaskName`" -Confirm:`$false"
exit 0
