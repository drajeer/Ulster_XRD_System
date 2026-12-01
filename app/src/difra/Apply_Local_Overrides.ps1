# Copy local_overrides code into app\src\difra after git reset --hard.
param(
    [Parameter(Mandatory = $true)][string]$InstallRoot
)

$ErrorActionPreference = "Stop"
$srcRoot = Join-Path $InstallRoot "local_overrides"
$dstRoot = Join-Path $InstallRoot "app\src\difra"

if (-not (Test-Path -LiteralPath $srcRoot)) {
    Write-Warning "No local_overrides folder; skipping code overlay."
    exit 0
}

$map = @(
    @{ Rel = "gui"; Dest = "gui" },
    @{ Rel = "hardware"; Dest = "hardware" },
    @{ Rel = "grpc_server"; Dest = "grpc_server" },
    @{ Rel = "resources"; Dest = "resources" },
    @{ Rel = "scripts"; Dest = "scripts" }
)

$copied = 0
foreach ($entry in $map) {
    $from = Join-Path $srcRoot $entry.Rel
    if (-not (Test-Path -LiteralPath $from)) { continue }
    $to = Join-Path $dstRoot $entry.Dest
    Get-ChildItem -LiteralPath $from -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($from.Length).TrimStart("\", "/")
        $target = Join-Path $to $rel
        $parent = Split-Path -Parent $target
        if (-not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
        Copy-Item -LiteralPath $_.FullName -Destination $target -Force
        $copied += 1
    }
}

# Keep Setup launcher at install root
$keepBat = Join-Path $srcRoot "Start_Diffra_Keep_Setup.bat"
if (Test-Path -LiteralPath $keepBat) {
    Copy-Item -LiteralPath $keepBat -Destination (Join-Path $InstallRoot "Start_Diffra_Keep_Setup.bat") -Force -ErrorAction SilentlyContinue
}

Write-Host ("[OK] Applied {0} local_overrides file(s) into app\src\difra." -f $copied)
