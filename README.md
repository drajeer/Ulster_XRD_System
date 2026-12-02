# Ulster XRD System

Update another PC from this repository. Close Diffra first, then paste this in PowerShell:

```powershell
$clone = Join-Path $env:TEMP "ulster_xrd_update"
if (Test-Path $clone) { Remove-Item $clone -Recurse -Force }
git clone --depth 1 https://github.com/drajeer/Ulster_XRD_System.git $clone
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "$clone\Update_From_GitHub.ps1" -InstallRoot "C:\ProgramData\Diffra\Ulster_XRD_System"
Remove-Item $clone -Recurse -Force
```

That installs **Diffra Operator**, **Diffra Admin**, and **Data Viewer** on the desktop. Diffra Admin asks for the password `admin`. The PC’s setup, COM ports, and data folder are left as they are.
