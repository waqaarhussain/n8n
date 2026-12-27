# Run locally on Windows. Never send the connection token to chat or GitHub.
param([string]$RcloneVersion = '', [string]$AccountEmail = '', [switch]$TestOnly)
$ErrorActionPreference = 'Stop'

function Get-ConnectionToken([string]$OutputText) {
    $found = [regex]::Match($OutputText, '(?s)\{.*\}')
    if (-not $found.Success) { throw 'Microsoft sign-in did not return a connection token. Please retry.' }
    try { $token = $found.Value | ConvertFrom-Json }
    catch { throw 'Microsoft sign-in returned an invalid connection token. Please retry.' }
    if (-not $token.access_token -or -not $token.refresh_token) { throw 'Microsoft sign-in returned an incomplete token.' }
    return ($token | ConvertTo-Json -Compress -Depth 10)
}

function Get-ReleaseHash([string]$Manifest, [string]$FileName) {
    $escaped = [regex]::Escape($FileName)
    $found = [regex]::Match($Manifest, "(?m)^([0-9a-fA-F]{64})\s+\*?$escaped\r?$")
    if (-not $found.Success) { throw 'The official download checksum was not found. Nothing executed.' }
    return $found.Groups[1].Value.ToLowerInvariant()
}

function Get-VerifiedRclone([string]$Version, [string]$Directory, [string]$Architecture = 'amd64') {
    if ($Version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$' -or $Architecture -notin @('amd64', 'arm64')) {
        throw 'Invalid rclone release or architecture.'
    }
    $fileName = "rclone-v$Version-windows-$Architecture.zip"
    $baseUrl = "https://downloads.rclone.org/v$Version"
    $zip = Join-Path $Directory $fileName
    $checksumFile = Join-Path $Directory 'SHA256SUMS'
    Invoke-WebRequest "$baseUrl/$fileName" -OutFile $zip -UseBasicParsing
    # The server sends application/octet-stream. Windows PowerShell 5.1 exposes
    # .Content as byte[], whose [string] cast produces numbers instead of text.
    # Read the downloaded bytes as UTF-8 explicitly, preserving the actual file.
    Invoke-WebRequest "$baseUrl/SHA256SUMS" -OutFile $checksumFile -UseBasicParsing
    $manifest = Get-Content -LiteralPath $checksumFile -Raw -Encoding UTF8
    $expected = Get-ReleaseHash $manifest $fileName
    if ((Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) {
        throw 'Download verification failed. Nothing executed.'
    }
    Expand-Archive -Path $zip -DestinationPath $Directory
    return (Join-Path $Directory "rclone-v$Version-windows-$Architecture/rclone.exe")
}

function Get-PersonalAuthUrl([string]$Email = '') {
    $url = 'https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize'
    if ($Email) {
        if ($Email -notmatch '^[^\s@]+@[^\s@]+$') { throw 'Enter a valid personal Microsoft email address.' }
        $url += '?login_hint=' + [uri]::EscapeDataString($Email)
    }
    return $url
}

function Invoke-PrivateProcess([string]$Executable, [string[]]$Arguments) {
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $Executable
    # These values are trusted paths and the validated Microsoft URL, not shell
    # commands. UseShellExecute=false prevents cmd interpretation of URL '&'.
    $quoted = foreach ($value in $Arguments) {
        if ($value.Contains('"') -or $value.Contains("`r") -or $value.Contains("`n")) { throw 'Invalid process argument.' }
        '"' + $value + '"'
    }
    $start.Arguments = $quoted -join ' '
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.CreateNoWindow = $true
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $start
    $started = $false
    try {
        [void]$process.Start()
        $started = $true
        $outputTask = $process.StandardOutput.ReadToEndAsync()
        # rclone writes normal sign-in instructions to stderr. PowerShell 5.1
        # would otherwise treat them as NativeCommandError under Stop. Keep
        # private stdout separate and display only the non-secret instructions.
        while ($null -ne ($line = $process.StandardError.ReadLine())) { Write-Host $line }
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) { throw 'Microsoft sign-in did not finish. Please retry.' }
        return $outputTask.GetAwaiter().GetResult()
    } finally {
        if ($started -and -not $process.HasExited) { $process.Kill() }
        $process.Dispose()
    }
}

if ($TestOnly) { return }
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$downloadDir = Join-Path $env:TEMP ('onedrive-backup-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $downloadDir | Out-Null
try {
    if (-not $RcloneVersion) {
        $release = [string](Invoke-RestMethod 'https://downloads.rclone.org/version.txt')
        $match = [regex]::Match($release, 'v([0-9]+\.[0-9]+\.[0-9]+)')
        if (-not $match.Success) { throw 'Cannot identify the official rclone release.' }
        $RcloneVersion = $match.Groups[1].Value
    }
    $architecture = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'amd64' }
    Write-Host 'Downloading and verifying the official portable sign-in helper. No admin installation needed.'
    $exe = Get-VerifiedRclone $RcloneVersion $downloadDir $architecture
    Write-Host 'Sign in with your PERSONAL Microsoft account in the browser and approve MFA.'
    # Capture stdout so bearer tokens are never printed. Login instructions stay
    # on stderr; the browser opens automatically on this Windows PC.
    if ($AccountEmail) { Write-Host ('Choose your personal account: ' + $AccountEmail) }
    $authUrl = Get-PersonalAuthUrl $AccountEmail
    $privateOutput = Invoke-PrivateProcess $exe @('authorize', 'onedrive', '--config', (Join-Path $downloadDir 'rclone.conf'), '--onedrive-auth-url', $authUrl)
    $connection = Get-ConnectionToken $privateOutput
    Set-Clipboard -Value $connection
    Write-Host 'Connected. Token copied to your clipboard.'
    Write-Host 'Paste it into the HIDDEN OneDrive token prompt on your VPS, or the masked token field in the private hosted site's settings.'
    Write-Host 'Do not paste it into chat. Clear your clipboard afterwards.'
} finally {
    Remove-Item -LiteralPath $downloadDir -Recurse -Force -ErrorAction SilentlyContinue
}
