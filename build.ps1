#Requires -Version 5.1
<#
.SYNOPSIS
    Build the Windows onedir app, extension zip, and Inno Setup installer.

.EXAMPLE
    .\build.ps1

.EXAMPLE
    .\build.ps1 -SkipHelpers -SkipInstaller
#>
[CmdletBinding()]
param(
    [switch]$SkipHelpers,
    [switch]$SkipInstaller,
    [switch]$Clean
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$Bin = Join-Path $Root "bin"
$YtDlpDir = Join-Path $Bin "yt-dlp"

$versionMatch = Select-String -LiteralPath (Join-Path $Root "version.py") `
    -Pattern 'APP_VERSION\s*=\s*"([^"]+)"'
if (-not $versionMatch) {
    throw "Could not read APP_VERSION from version.py"
}
$Version = $versionMatch.Matches[0].Groups[1].Value

$required = @(
    (Join-Path $Root "engine\mdm-video-engine.exe"),
    (Join-Path $Bin "ffmpeg.exe"),
    (Join-Path $Bin "ffprobe.exe"),
    (Join-Path $YtDlpDir "yt-dlp.exe"),
    (Join-Path $YtDlpDir "deno.exe")
)
$missing = $required | Where-Object { -not (Test-Path -LiteralPath $_) }

if ($missing -and -not $SkipHelpers) {
    Write-Host "Missing runtime helpers; fetching them..."
    $ffmpegBin = $env:FFMPEG_BIN
    if (-not $ffmpegBin) {
        $candidate = "C:\Users\user\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.2-full_build\bin"
        if (Test-Path -LiteralPath $candidate) {
            $ffmpegBin = $candidate
        }
    }
    $fetchArgs = @{ BinDir = $Bin }
    if ($ffmpegBin) {
        $fetchArgs.FfmpegBin = $ffmpegBin
    }
    & (Join-Path $Root "tools\fetch-helpers.ps1") @fetchArgs
    $missing = $required | Where-Object { -not (Test-Path -LiteralPath $_) }
}
if ($missing) {
    throw "Missing required files:`n$($missing -join "`n")"
}

if ($Clean) {
    Remove-Item -LiteralPath (Join-Path $Root "build") -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $Root "dist") -Recurse -Force -ErrorAction SilentlyContinue
}

Push-Location $Root
try {
    Write-Host "Building YTPlaylistMDM $Version with PyInstaller..."
    py -m PyInstaller YTPlaylistMDM.spec --noconfirm --clean
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }

    $distDir = Join-Path $Root "dist\YTPlaylistMDM"
    $exe = Join-Path $distDir "YTPlaylistMDM.exe"
    if (-not (Test-Path -LiteralPath $exe)) {
        throw "PyInstaller did not produce $exe"
    }
    Copy-Item -LiteralPath (Join-Path $Root "README.md") -Destination $distDir -Force
    Copy-Item -LiteralPath (Join-Path $Root "THIRD-PARTY-NOTICES.txt") -Destination $distDir -Force
    Copy-Item -LiteralPath (Join-Path $Root "extension") -Destination $distDir -Recurse -Force

    $release = Join-Path $Root "release"
    New-Item -ItemType Directory -Force -Path $release | Out-Null
    $extensionZip = Join-Path $release "YTPlaylistMDM-extension-$Version.zip"
    if (Test-Path -LiteralPath $extensionZip) {
        Remove-Item -LiteralPath $extensionZip -Force
    }
    Compress-Archive -Path (Join-Path $Root "extension\*") -DestinationPath $extensionZip -Force
    Write-Host "Extension package: $extensionZip"

    if (-not $SkipInstaller) {
        $iscc = $env:ISCC
        if (-not $iscc) {
            $iscc = "C:\Users\user\AppData\Local\Programs\Inno Setup 6\ISCC.exe"
        }
        if (-not (Test-Path -LiteralPath $iscc)) {
            throw "ISCC.exe not found. Set the ISCC environment variable or install Inno Setup 6."
        }
        Write-Host "Building installer with $iscc..."
        & $iscc "/DMyAppVersion=$Version" "installer.iss"
        if ($LASTEXITCODE -ne 0) {
            throw "ISCC failed with exit code $LASTEXITCODE"
        }
        $installer = Join-Path $release "YTPlaylistMDM-Setup-$Version.exe"
        if (-not (Test-Path -LiteralPath $installer)) {
            throw "Installer was not produced: $installer"
        }
        Write-Host "Installer: $installer"
    }
}
finally {
    Pop-Location
}

Write-Host "Build complete."
