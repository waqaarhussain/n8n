# Run locally on Windows. Never send the connection token to chat or GitHub.
param([string]$RcloneVersion = '', [switch]$TestOnly)
$ErrorActionPreference = 'Stop'

function Get-ConnectionToken([string]$OutputText) {
    $found = [regex]::Match($OutputText, '(?s)\{.*\}')
    if (-not $found.Success) { throw 'Microsoft sign-in did not return a connection token. Please retry.' }
    $token = $found.Value | ConvertFrom-Json
    if (-not $token.access_token -or -not $token.refresh_token) { throw 'Microsoft sign-in returned an incomplete token.' }
    return ($token | ConvertTo-Json -Compress -Depth 10)
}

function Get-ReleaseHash([string]$Manifest, [string]$FileName) {
    $escaped = [regex]::Escape($FileName)
    $found = [regex]::Match($Manifest, "(?m)^([0-9a-fA-F]{64})\s+\*?$escaped\r?$")
    if (-not $found.Success) { throw 'The official download checksum was not found. Nothing executed.' }
    return $found.Groups[1].Value.ToLowerInvariant()
}

if ($TestOnly) { return }
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$downloadDir = Join-Path $env:TEMP ('n8n-onedrive-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $downloadDir | Out-Null
try {
    if (-not $RcloneVersion) {
        $release = [string](Invoke-RestMethod 'https://downloads.rclone.org/version.txt')
        $match = [regex]::Match($release, 'v([0-9]+\.[0-9]+\.[0-9]+)')
        if (-not $match.Success) { throw 'Cannot identify the official rclone release.' }
        $RcloneVersion = $match.Groups[1].Value
    }
    if ($RcloneVersion -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$') { throw 'Invalid rclone release.' }
    $architecture = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'amd64' }
    $fileName = "rclone-v$RcloneVersion-windows-$architecture.zip"
    $baseUrl = "https://downloads.rclone.org/v$RcloneVersion"
    Write-Host 'Downloading the official portable sign-in helper. No admin installation needed.'
    $zip = Join-Path $downloadDir $fileName
    Invoke-WebRequest "$baseUrl/$fileName" -OutFile $zip -UseBasicParsing
    $manifest = [string](Invoke-WebRequest "$baseUrl/SHA256SUMS" -UseBasicParsing).Content
    $expected = Get-ReleaseHash $manifest $fileName
    if ((Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) {
        throw 'Download verification failed. Nothing executed.'
    }
    Expand-Archive -Path $zip -DestinationPath $downloadDir
    $exe = Join-Path $downloadDir "rclone-v$RcloneVersion-windows-$architecture/rclone.exe"
    Write-Host 'Sign in with your PERSONAL Microsoft account in the browser and approve MFA.'
    # Capture stdout so bearer tokens are never printed. Login instructions stay
    # on stderr; the browser opens automatically on this Windows PC.
    $outputLines = & $exe authorize onedrive --config (Join-Path $downloadDir 'rclone.conf')
    if ($LASTEXITCODE -ne 0) { throw 'Microsoft sign-in did not finish. Please retry.' }
    $connection = Get-ConnectionToken ($outputLines -join "`n")
    Set-Clipboard -Value $connection
    Write-Host 'Connected. Token copied to your clipboard.'
    Write-Host 'Paste it into the HIDDEN token prompt on your VPS, then press Enter.'
    Write-Host 'Do not paste it into chat. Clear your clipboard afterwards.'
} finally {
    Remove-Item -LiteralPath $downloadDir -Recurse -Force -ErrorAction SilentlyContinue
}
