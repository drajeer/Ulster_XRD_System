# Install Operator, Keep Setup, and Data Viewer from this download.
# Machine settings are never replaced:
#   deployment_config.bat
#   app\src\difra\resources\config
#   local_overrides\config
#   local_overrides\resources\config
param(
    [string]$InstallRoot = ""
)

$ErrorActionPreference = "Stop"

function Copy-CodeTree {
    param([string]$From, [string]$Dest, [string]$SkipPrefix)
    if (-not (Test-Path -LiteralPath $From)) {
        throw "Missing source folder: $From"
    }
    $root = (Resolve-Path -LiteralPath $From).Path.TrimEnd('\')
    New-Item -ItemType Directory -Force -Path $Dest | Out-Null
    Get-ChildItem -LiteralPath $root -Recurse -File -Force | ForEach-Object {
        $rel = $_.FullName.Substring($root.Length).TrimStart('\')
        if ($SkipPrefix -and $rel.StartsWith($SkipPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            return
        }
        $target = Join-Path $Dest $rel
        $parent = Split-Path -Parent $target
        if (-not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Force -Path $parent | Out-Null
        }
        Copy-Item -LiteralPath $_.FullName -Destination $target -Force
    }
}

function Copy-One {
    param([string]$From, [string]$Dest)
    if (-not (Test-Path -LiteralPath $From)) { return }
    $parent = Split-Path -Parent $Dest
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    Copy-Item -LiteralPath $From -Destination $Dest -Force
}

$here = $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($InstallRoot)) {
    if (Test-Path -LiteralPath (Join-Path $here "deployment_config.bat")) {
        $InstallRoot = $here
    } else {
        throw "Pass -InstallRoot. Example: -InstallRoot C:\ProgramData\Diffra\Ulster_XRD_System"
    }
}
$InstallRoot = (Resolve-Path -LiteralPath $InstallRoot).Path

$sourceRoot = $here
if (Test-Path -LiteralPath (Join-Path $here "deployment_config.bat")) {
    $clone = Join-Path $env:TEMP ("ulster_xrd_gui_" + [guid]::NewGuid().ToString("N"))
    Write-Host "[INFO] Fetching https://github.com/drajeer/Ulster_XRD_System.git"
    $git = "git"
    $bundled = "C:\Program Files\Git\cmd\git.exe"
    if (Test-Path -LiteralPath $bundled) { $git = $bundled }
    & $git clone --depth 1 "https://github.com/drajeer/Ulster_XRD_System.git" $clone
    if ($LASTEXITCODE -ne 0) {
        throw "git clone failed. This PC was not changed."
    }
    $sourceRoot = $clone
}

$incoming = Join-Path $sourceRoot "app\src"
if (-not (Test-Path -LiteralPath $incoming)) {
    throw "The download has no app\src. Nothing was replaced."
}

Write-Host "[INFO] Updating program code. Machine settings are left in place."
Copy-CodeTree -From $incoming -Dest (Join-Path $InstallRoot "app\src") -SkipPrefix "difra\resources\config\"

$fresh = Join-Path $InstallRoot "app\src\difra"
$overrides = Join-Path $InstallRoot "local_overrides"
if (Test-Path -LiteralPath $overrides) {
    foreach ($name in @("gui", "hardware", "grpc_server", "scripts")) {
        $from = Join-Path $fresh $name
        if (Test-Path -LiteralPath $from) {
            Copy-CodeTree -From $from -Dest (Join-Path $overrides $name) -SkipPrefix ""
        }
    }
    Write-Host "[OK] Operator code refreshed. Setup JSON was not replaced."
}

foreach ($name in @(
    "Start_Diffra_Operator.bat",
    "Start_Diffra_Keep_Setup.bat",
    "Data_Viewer.bat",
    "data_viewer.py"
)) {
    Copy-One (Join-Path $sourceRoot $name) (Join-Path $InstallRoot $name)
}

Copy-One $PSCommandPath (Join-Path $InstallRoot "Update_From_GitHub.ps1")
Copy-One $PSCommandPath (Join-Path $InstallRoot "Update_GUI.ps1")
$bat = Join-Path $InstallRoot "Update_GUI.bat"
if (-not (Test-Path -LiteralPath $bat)) {
    @(
        "@echo off",
        "powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File `"%~dp0Update_GUI.ps1`"",
        "echo.",
        "if errorlevel 1 (echo [FAILED] Update did not finish.) else (echo [OK] Update finished.)",
        "echo.",
        "pause"
    ) | Set-Content -LiteralPath $bat -Encoding ASCII
}

$icon = Join-Path $InstallRoot "app\src\difra\resources\images\rick_final.ico"
$desktop = [Environment]::GetFolderPath("Desktop")
$shell = New-Object -ComObject WScript.Shell
$shortcuts = @(
    @{ Name = "Diffra Operator"; Target = "Start_Diffra_Operator.bat"; Description = "Diffra Operator" },
    @{ Name = "Diffra (Keep Setup)"; Target = "Start_Diffra_Keep_Setup.bat"; Description = "Diffra (Keep Setup)" },
    @{ Name = "Data Viewer"; Target = "Data_Viewer.bat"; Description = "Data Viewer" }
)
foreach ($item in $shortcuts) {
    $target = Join-Path $InstallRoot $item.Target
    if (-not (Test-Path -LiteralPath $target)) { continue }
    $link = $shell.CreateShortcut((Join-Path $desktop ($item.Name + ".lnk")))
    $link.TargetPath = $target
    $link.WorkingDirectory = $InstallRoot
    $link.WindowStyle = 1
    $link.Description = $item.Description
    if (Test-Path -LiteralPath $icon) { $link.IconLocation = "$icon,0" }
    $link.Save()
    Write-Host ("[OK] Shortcut: " + $item.Name)
}

if ($sourceRoot -ne $here) {
    Remove-Item -LiteralPath $sourceRoot -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host "[OK] Updated Operator, Keep Setup, and Data Viewer."
Write-Host "[OK] Kept deployment_config.bat, resources\config, and local_overrides config."
exit 0
