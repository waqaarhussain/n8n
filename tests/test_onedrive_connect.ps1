# Real Windows download and executable check; never starts Microsoft sign-in.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../scripts/onedrive-connect.ps1" -TestOnly
$directory = Join-Path $env:TEMP ('onedrive-helper-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $directory | Out-Null
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $exe = Get-VerifiedRclone '1.60.1' $directory 'amd64'
    $version = (& $exe version) -join "`n"
    if ($LASTEXITCODE -ne 0 -or $version -notmatch 'rclone v1\.60\.1') { throw 'Verified executable did not run.' }
    $manifest = Get-Content (Join-Path $directory 'SHA256SUMS') -Raw -Encoding UTF8
    if ((Get-ReleaseHash $manifest 'rclone-v1.60.1-windows-amd64.zip') -ne 'e7edb375a27ed498dd02c9692a14138a00568436f6e954ec890302e7bdc735e9') {
        throw 'Actual release manifest regression.'
    }
    $hash = 'b' * 64
    if ((Get-ReleaseHash ("$hash  example.zip`r`n") 'example.zip') -ne $hash) { throw 'CRLF parse failed.' }
    $rejected = $false
    try { Get-ReleaseHash "$hash  other.zip" 'example.zip' } catch { $rejected = $true }
    if (-not $rejected) { throw 'Unrelated checksum accepted.' }
    $rejected = $false
    try { Get-VerifiedRclone '../invalid' $directory } catch { $rejected = $true }
    if (-not $rejected) { throw 'Invalid release accepted.' }
    $url = Get-PersonalAuthUrl 'person+test@example.net'
    if ($url -ne 'https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize?login_hint=person%2Btest%40example.net') { throw 'Personal account hint failed.' }
    $token = Get-ConnectionToken 'Paste ---> {"access_token":"fake","refresh_token":"fake-refresh"} <---'
    if (($token | ConvertFrom-Json).refresh_token -ne 'fake-refresh') { throw 'Token parse failed.' }
    $fakeLogin = Join-Path $directory 'fake-login.ps1'
    @'
[Console]::Error.WriteLine('Open browser and approve sign-in.')
[Console]::Out.WriteLine('{"access_token":"fake","refresh_token":"fake-refresh"}')
'@ | Set-Content -LiteralPath $fakeLogin -Encoding UTF8
    $privateOutput = Invoke-PrivateProcess 'powershell.exe' @('-NoProfile', '-NonInteractive', '-File', $fakeLogin)
    if ((Get-ConnectionToken $privateOutput | ConvertFrom-Json).access_token -ne 'fake') { throw 'Private stdout/stderr handling failed.' }
    Write-Host 'Actual Windows download, official checksum, executable version, token parsing and personal-account hint passed.'
} finally {
    Remove-Item -LiteralPath $directory -Recurse -Force -ErrorAction SilentlyContinue
}
