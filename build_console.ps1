<#
.SYNOPSIS
    Builds the console-only OpenCode Bypass launcher (OpenCodeBypass.exe).

    Usage:
        powershell -ExecutionPolicy Bypass -File .\build_console.ps1

    Output: OpenCodeBypass.exe next to this script.
#>
[CmdletBinding()]
param(
    [string]$Dist = ""
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
if (-not $Root) { $Root = (Get-Location).Path }
$SrcDir = Join-Path $Root "src"
$DistDir = if ($Dist) { [System.IO.Path]::GetFullPath($Dist) } else { $Root }
if (-not (Test-Path $SrcDir)) { throw "Source folder not found: $SrcDir" }
if (-not (Test-Path $DistDir)) { New-Item -ItemType Directory -Force -Path $DistDir | Out-Null }

$SpecWork = Join-Path $env:TEMP "opencode-bypass-build"
if (Test-Path $SpecWork) { Remove-Item $SpecWork -Recurse -Force -ErrorAction SilentlyContinue }
New-Item -ItemType Directory -Force -Path $SpecWork | Out-Null

$PyInstaller = Get-Command pyinstaller.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
$PyPrefix = @()
if (-not $PyInstaller) {
    & python -m PyInstaller --version *> $null
    if ($LASTEXITCODE -eq 0) {
        $PyInstaller = "python"
        $PyPrefix = @("-m", "PyInstaller")
    } else {
        throw "PyInstaller is not installed. Install it with:  python -m pip install pyinstaller"
    }
}

$IconPath = Join-Path $SrcDir "assets\opencodebypass.ico"

# File properties (Explorer / antivirus): name the app "OpenCodeBypass by Unkn0Wms1337".
$AppVersion = "1.0.0"
$VParts = @(($AppVersion -split '\.') + @("0", "0", "0", "0"))[0..3] | ForEach-Object { [int]$_ }
$VTuple = $VParts -join ", "
$VersionFile = Join-Path $SpecWork "version_info.txt"
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($VTuple), prodvers=($VTuple), mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable(u'040904B0', [
      StringStruct(u'CompanyName', u'Unkn0Wms1337'),
      StringStruct(u'FileDescription', u'OpenCodeBypass by Unkn0Wms1337'),
      StringStruct(u'FileVersion', u'$AppVersion'),
      StringStruct(u'InternalName', u'OpenCodeBypass'),
      StringStruct(u'LegalCopyright', u'Unkn0Wms1337'),
      StringStruct(u'OriginalFilename', u'OpenCodeBypass.exe'),
      StringStruct(u'ProductName', u'OpenCodeBypass by Unkn0Wms1337'),
      StringStruct(u'ProductVersion', u'$AppVersion')])]),
    VarFileInfo([VarStruct(u'Translation', [1033, 1200])])
  ]
)
"@ | Set-Content -Path $VersionFile -Encoding UTF8

$ArgsList = @(
    "--noconfirm",
    "--clean",
    "--onefile",
    "--console",
    "--version-file", $VersionFile,
    "--name", "OpenCodeBypass",
    "--distpath", $DistDir,
    "--workpath", (Join-Path $SpecWork "work"),
    "--specpath", $SpecWork,
    "--paths", $SrcDir,
    "--add-data", ($IconPath + ";assets"),
    "--add-data", ((Join-Path $SrcDir "assets\opencodebypass.png") + ";assets"),
    "--hidden-import", "psutil",
    "--hidden-import", "pystray",
    "--hidden-import", "pystray._win32",
    "--hidden-import", "PIL.Image",
    "--hidden-import", "PIL.ImageDraw",
    "--hidden-import", "desktop_brand",
    "--hidden-import", "ouc_common",
    "--hidden-import", "opencode_extras_js",
    "--hidden-import", "warp_keeper",
    "--hidden-import", "zen_guard",
    "--hidden-import", "zen_proxy",
    "--hidden-import", "fichas",
    "--hidden-import", "turbo",
    "--hidden-import", "auto_resume",
    "--hidden-import", "proxy_chain",
    "--hidden-import", "tor_manager",
    "--hidden-import", "vpn_detect",
    "--hidden-import", "wg_manager",
    "--hidden-import", "chat_handoff",
    "--hidden-import", "ip_probe",
    "--hidden-import", "ip_race",
    "--hidden-import", "opencode_extras",
    "--hidden-import", "usage_stats",
    "--hidden-import", "ouc_firewall",
    "--hidden-import", "notices",
    "--hidden-import", "clean_endpoint",
    "--hidden-import", "context_guard",
    "--hidden-import", "context_guard_js",
    (Join-Path $SrcDir "console_app.py")
)
if (Test-Path $IconPath) {
    $ArgsList = @("--icon", $IconPath) + $ArgsList
}

Write-Host "Building OpenCodeBypass.exe (console)..." -ForegroundColor Cyan
& $PyInstaller @PyPrefix @ArgsList
if ($LASTEXITCODE -ne 0) { throw "PyInstaller exited with code $LASTEXITCODE" }

$OutExe = Join-Path $DistDir "OpenCodeBypass.exe"
if (-not (Test-Path $OutExe)) { throw "Expected output missing: $OutExe" }
Remove-Item $SpecWork -Recurse -Force -ErrorAction SilentlyContinue
$SizeMB = [math]::Round((Get-Item $OutExe).Length / 1MB, 2)
Write-Host "Successfully built: $OutExe ($SizeMB MB)" -ForegroundColor Green
