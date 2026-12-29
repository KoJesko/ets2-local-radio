# coach-mpris-bridge - "now playing" for the Windows builds of CoachNowPlaying and EtsNowPlaying (per user, no admin).
#   powershell -ExecutionPolicy Bypass -File linux\bridge\install-windows.ps1             install/refresh: start at logon + now
#   powershell -ExecutionPolicy Bypass -File linux\bridge\install-windows.ps1 -Uninstall  stop it, remove the logon start
#                                                                                         (the venv and YAMNet model are kept)
# -NoYamnet skips talk detection (onnxruntime + a 14 MB model). -SongOnly keeps a known song on screen instead of
# alternating with the station name every 15 s (sets CNP_ROTATE_SECONDS=0 for your user; -Rotate undoes it).
# Safe to run again (it restarts the bridge on the current files). The bridge runs from this folder, like the Linux
# service; its log: %LOCALAPPDATA%\coach-mpris-bridge\bridge.log
param([switch]$Uninstall, [switch]$NoYamnet, [switch]$SongOnly, [switch]$Rotate, [switch]$Help)
$ErrorActionPreference = 'Stop'

$Name = 'coach-mpris-bridge'
$Here = $PSScriptRoot
$Script = Join-Path $Here "$Name.py"
$Data = Join-Path $env:LOCALAPPDATA $Name
$Venv = Join-Path $Data 'venv'
$Lnk = Join-Path ([Environment]::GetFolderPath('Startup')) "$Name.lnk"

if ($Help) { Get-Content $PSCommandPath -TotalCount 8 | ForEach-Object { $_.TrimStart('# ') }; exit 0 }

function Stop-Bridge {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
        Where-Object { $_.CommandLine -like "*$Name.py*" } |
        ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -Confirm:$false -ErrorAction Stop } catch {} }
}

if ($Uninstall) {
    Stop-Bridge
    if (Test-Path $Lnk) { Remove-Item $Lnk -Force -Confirm:$false }
    Write-Host "Bridge removed (kept: $Data)."
    exit 0
}

function Test-Python([string]$exe) {
    if (-not $exe -or -not (Test-Path $exe)) { return $false }
    try {
        & $exe -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 else 1)" 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    } catch { return $false }
}

function Find-Python {
    $candidates = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        try { $p = & py -3 -c "import sys; print(sys.executable)" 2>$null; if ($LASTEXITCODE -eq 0 -and $p) { $candidates += "$p".Trim() } } catch {}
    }
    $candidates += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "$env:ProgramFiles\Python3*\python.exe" -ErrorAction SilentlyContinue |
        Sort-Object { [int]($_.Directory.Name -replace '\D', '') } -Descending | ForEach-Object { $_.FullName }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike '*WindowsApps*') { $candidates += $cmd.Source }  # not the Microsoft Store stub
    foreach ($p in $candidates) { if (Test-Python $p) { return $p } }
    return $null
}

$VenvPy = Join-Path $Venv 'Scripts\python.exe'
$VenvPyw = Join-Path $Venv 'Scripts\pythonw.exe'
if (-not (Test-Python $VenvPy)) {
    $Python = Find-Python
    if (-not $Python) {
        Write-Error "Python 3.9+ (64-bit) not found. Install it from https://www.python.org/downloads/windows/ and run this again."
    }
    Write-Host "==> Python environment in $Venv (from $Python)"
    New-Item -ItemType Directory -Force $Data | Out-Null
    & $Python -m venv $Venv
    if ($LASTEXITCODE -ne 0) { Write-Error "creating the venv failed" }
}

function Install-Packages([string[]]$packages) {
    & $VenvPy -m pip install -q --disable-pip-version-check @packages 2>&1 | Out-Null
    return $LASTEXITCODE -eq 0
}

Write-Host "==> media controls: winrt packages"
if (-not (Install-Packages @('winrt-runtime', 'winrt-Windows.Foundation', 'winrt-Windows.Foundation.Collections',
        'winrt-Windows.Media.Control', 'winrt-Windows.Storage.Streams', 'winrt-Windows.ApplicationModel'))) {
    Write-Error "pip install of the winrt packages failed (try: $VenvPy -m pip install winrt-Windows.Media.Control)"
}

Write-Host "==> song recognition: shazamio"
if (-not (Install-Packages @('shazamio'))) {
    Write-Host "    (pip install failed - only songs that stations send in their stream are shown)"
}

if (-not $NoYamnet) {
    Write-Host "==> talk detection: onnxruntime + YAMNet (-NoYamnet to skip)"
    if (Install-Packages @('onnxruntime', 'numpy')) {
        $Model = Join-Path $Data 'model'
        if (-not (Test-Path (Join-Path $Model 'yamnet-onnx-float\yamnet.onnx'))) {
            New-Item -ItemType Directory -Force $Model | Out-Null
            $Zip = Join-Path $Model 'y.zip'
            # Pinned: the model is loaded by onnxruntime, so only unpack the exact release archive.
            $Sha256 = 'CF08212C3B9C03160D3C343A5CF99DD53EDCB3176B49B6DD330D7D0480ABD309'
            try {
                [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
                Invoke-WebRequest -UseBasicParsing -OutFile $Zip `
                    'https://qaihub-public-assets.s3.us-west-2.amazonaws.com/qai-hub-models/models/yamnet/releases/v0.66.0/yamnet-onnx-float.zip'
                if ((Get-FileHash -Algorithm SHA256 $Zip).Hash -ne $Sha256) { throw "checksum mismatch" }
                Expand-Archive -Force $Zip $Model
            } catch {
                Write-Host "    (model download failed or checksum mismatch - talk detection by name only: $_)"
            } finally {
                Remove-Item $Zip -Force -Confirm:$false -ErrorAction SilentlyContinue
            }
        }
    } else {
        Write-Host "    (pip install failed - talk detection by name and Shazam misses only)"
    }
}

if ($SongOnly) {
    [Environment]::SetEnvironmentVariable('CNP_ROTATE_SECONDS', '0', 'User'); $env:CNP_ROTATE_SECONDS = '0'
    Write-Host "==> a known song stays on screen (CNP_ROTATE_SECONDS=0)"
} elseif ($Rotate) {
    [Environment]::SetEnvironmentVariable('CNP_ROTATE_SECONDS', $null, 'User'); Remove-Item Env:CNP_ROTATE_SECONDS -ErrorAction SilentlyContinue
    Write-Host "==> song and station name alternate every 15 s"
}

# Start at logon: a shortcut in the Startup folder, hidden (pythonw has no console window).
Stop-Bridge
$shell = New-Object -ComObject WScript.Shell
$s = $shell.CreateShortcut($Lnk)
$s.TargetPath = $VenvPyw
$s.Arguments = "`"$Script`""
$s.WorkingDirectory = $Here
$s.WindowStyle = 7
$s.Description = 'coach-mpris-bridge: now playing for CoachNowPlaying / EtsNowPlaying'
$s.Save()
Start-Process -FilePath $VenvPyw -ArgumentList "`"$Script`"" -WorkingDirectory $Here -WindowStyle Hidden

$port = if ($env:CNP_BRIDGE_PORT) { $env:CNP_BRIDGE_PORT } else { 8332 }
$ok = $false
for ($i = 0; $i -lt 20 -and -not $ok; $i++) {
    Start-Sleep -Milliseconds 500
    try { $ok = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$port/nowplaying").Content -match 'has=' } catch {}
}
if ($ok) {
    Write-Host "==> bridge running from $Here (starts at logon: $Lnk)"
} else {
    Write-Host "==> bridge did not answer on port $port - see $(Join-Path $Data 'bridge.log')"
}
