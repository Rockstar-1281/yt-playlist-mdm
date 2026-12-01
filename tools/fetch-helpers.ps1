#Requires -Version 5.1
<#
.SYNOPSIS
    Download the runtime helpers that are bundled next to the app.

.DESCRIPTION
    Places yt-dlp.exe and deno.exe in bin\yt-dlp\, and ffmpeg.exe/ffprobe.exe
    plus any shared FFmpeg DLLs in bin\.  Existing files are kept unless
    -Force is used.

.PARAMETER BinDir
    Destination folder. Defaults to ..\bin relative to this script.

.PARAMETER FfmpegBin
    Folder (or ffmpeg.exe path) to copy instead of downloading ffmpeg.

.PARAMETER Force
    Replace files that already exist.
#>
[CmdletBinding()]
param(
    [string]$BinDir = (Join-Path $PSScriptRoot "..\bin"),
    [string]$FfmpegBin = "",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$BinDir = [IO.Path]::GetFullPath($BinDir)
$YtDlpDir = Join-Path $BinDir "yt-dlp"
New-Item -ItemType Directory -Force -Path $BinDir, $YtDlpDir | Out-Null

function Get-RemoteFile {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$Path
    )
    if ((Test-Path -LiteralPath $Path) -and -not $Force) {
        Write-Host "Keeping existing $Path"
        return
    }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path) | Out-Null
    Write-Host "Downloading $Url"
    try {
        Invoke-WebRequest -Uri $Url -OutFile $Path -UseBasicParsing
    }
    catch {
        Write-Warning "Invoke-WebRequest failed; trying curl.exe"
        & curl.exe -L --fail --output $Path $Url
        if ($LASTEXITCODE -ne 0) {
            throw "Could not download $Url"
        }
    }
}

$ytDlp = Join-Path $YtDlpDir "yt-dlp.exe"
Get-RemoteFile `
    -Url "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe" `
    -Path $ytDlp

$denoZip = Join-Path $env:TEMP "ytplmdm-deno.zip"
Get-RemoteFile `
    -Url "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip" `
    -Path $denoZip

$denoDir = Join-Path $env:TEMP "ytplmdm-deno"
if (Test-Path -LiteralPath $denoDir) {
    Remove-Item -LiteralPath $denoDir -Recurse -Force
}
Expand-Archive -LiteralPath $denoZip -DestinationPath $denoDir -Force
$deno = Get-ChildItem -LiteralPath $denoDir -Recurse -Filter "deno.exe" | Select-Object -First 1
if (-not $deno) {
    throw "deno.exe was not found in the downloaded archive"
}
Copy-Item -LiteralPath $deno.FullName -Destination (Join-Path $YtDlpDir "deno.exe") -Force

if ($FfmpegBin) {
    $ffmpegSource = if (Test-Path -LiteralPath $FfmpegBin -PathType Leaf) {
        $FfmpegBin
    } else {
        Join-Path $FfmpegBin "ffmpeg.exe"
    }
    if (-not (Test-Path -LiteralPath $ffmpegSource)) {
        throw "ffmpeg.exe was not found at $ffmpegSource"
    }
    Copy-Item -LiteralPath $ffmpegSource -Destination (Join-Path $BinDir "ffmpeg.exe") -Force
    $ffmpegSourceDir = Split-Path -Parent $ffmpegSource
    $ffprobeSource = Join-Path $ffmpegSourceDir "ffprobe.exe"
    if (Test-Path -LiteralPath $ffprobeSource) {
        Copy-Item -LiteralPath $ffprobeSource -Destination (Join-Path $BinDir "ffprobe.exe") -Force
    }
    Get-ChildItem -LiteralPath $ffmpegSourceDir -Filter "*.dll" -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $BinDir $_.Name) -Force
    }
}
else {
    $ffmpegZip = Join-Path $env:TEMP "ytplmdm-ffmpeg.zip"
    Get-RemoteFile `
        -Url "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl-shared.zip" `
        -Path $ffmpegZip

    $ffmpegDir = Join-Path $env:TEMP "ytplmdm-ffmpeg"
    if (Test-Path -LiteralPath $ffmpegDir) {
        Remove-Item -LiteralPath $ffmpegDir -Recurse -Force
    }
    Expand-Archive -LiteralPath $ffmpegZip -DestinationPath $ffmpegDir -Force
    $ffmpeg = Get-ChildItem -LiteralPath $ffmpegDir -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
    if (-not $ffmpeg) {
        throw "ffmpeg.exe was not found in the downloaded archive"
    }
    Copy-Item -LiteralPath $ffmpeg.FullName -Destination (Join-Path $BinDir "ffmpeg.exe") -Force
    $ffprobe = Get-ChildItem -LiteralPath $ffmpeg.DirectoryName -Filter "ffprobe.exe" | Select-Object -First 1
    if ($ffprobe) {
        Copy-Item -LiteralPath $ffprobe.FullName -Destination (Join-Path $BinDir "ffprobe.exe") -Force
    }
    Get-ChildItem -LiteralPath $ffmpeg.DirectoryName -Filter "*.dll" -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $BinDir $_.Name) -Force
    }
}

Write-Host ""
Write-Host "Bundled helpers:"
Get-ChildItem -LiteralPath $BinDir, $YtDlpDir -File |
    Select-Object Name, Length, DirectoryName |
    Format-Table -AutoSize
