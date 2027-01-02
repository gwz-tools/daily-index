# TELIK Cinema: run locally in Windows PowerShell. No app secret is needed.
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
function ConvertTo-Url64([byte[]]$Data) {
    return [Convert]::ToBase64String($Data).TrimEnd('=').Replace('+','-').Replace('/','_')
}
function Get-CinemaHash([string]$Text) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ,$sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text)) }
    finally { $sha.Dispose() }
}
function Connect-Cinema {
    $repo = 'gwz-tools/daily-index'
    $expected = '215daf9d98e140c1c38ea093951b87b28eb0c67050b91884e576f2af82eaf8f4'
    Write-Host 'Sign in as tv box. Select a Dropbox API app (Full Dropbox) with files.metadata.read and files.content.write enabled.'
    Write-Host 'If creating an app: Scoped access / Full Dropbox. Enable both permissions and press Submit.'
    Start-Process 'https://www.dropbox.com/developers/apps'
    $key = (Read-Host 'Settings > App key (not App secret)').Trim()
    if ($key -notmatch '^[A-Za-z0-9_-]{5,80}$') { throw 'Invalid app key.' }
    $bytes = New-Object byte[] 48
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $verifier = ConvertTo-Url64 $bytes
    $challenge = ConvertTo-Url64 (Get-CinemaHash $verifier)
    Start-Process "https://www.dropbox.com/oauth2/authorize?client_id=$key&response_type=code&token_access_type=offline&scope=files.metadata.read%20files.content.write&code_challenge=$challenge&code_challenge_method=S256"
    $secure = Read-Host 'Allow in tv box. Paste Dropbox code HERE ONLY and press Enter' -AsSecureString
    $code = [Net.NetworkCredential]::new('', $secure).Password.Trim()
    try {
        $auth = Invoke-RestMethod -Method Post -Uri 'https://api.dropboxapi.com/oauth2/token' -Body @{
            grant_type='authorization_code';client_id=$key;code=$code;code_verifier=$verifier
        } -ContentType 'application/x-www-form-urlencoded'
        if (!$auth.refresh_token) { throw 'Missing refresh token.' }
        $test = Invoke-RestMethod -Method Post -Uri 'https://api.dropboxapi.com/oauth2/token' -Body @{
            grant_type='refresh_token';client_id=$key;refresh_token=$auth.refresh_token
        } -ContentType 'application/x-www-form-urlencoded'
        $info = Invoke-RestMethod -Method Post -Uri 'https://api.dropboxapi.com/2/files/get_metadata' -Headers @{
            Authorization=('Bearer '+$test.access_token)
        } -Body '{"path":"/IPTV-GWZ/cinema/all.m3u"}' -ContentType 'application/json'
    } catch { throw 'Dropbox authorization or file check failed. Verify app permissions and tv box login.' }
    $hash = [BitConverter]::ToString((Get-CinemaHash $info.id)).Replace('-','').ToLowerInvariant()
    if ($hash -ne $expected) { throw 'Wrong account or playlist. Nothing saved.' }
    $value = $key + ':' + $auth.refresh_token
    if (Get-Command gh -CommandType Application -ErrorAction SilentlyContinue) {
        & gh auth status --hostname github.com *> $null
        if ($LASTEXITCODE -eq 0) {
            $value | & gh secret set CINEMA_DROPBOX --repo $repo
            if ($LASTEXITCODE -eq 0) { Write-Host 'CINEMA_DROPBOX saved. Ready.'; return }
        }
    }
    Start-Process "https://github.com/$repo/settings/secrets/actions/new"
    Write-Host 'Set Name to CINEMA_DROPBOX. Do not paste the secret into chat or into a repository file.'
    [void](Read-Host 'When the GitHub Secret field is ready, press Enter to copy the value')
    Set-Clipboard -Value $value
    try { [void](Read-Host 'Paste into Secret, click Add secret, then press Enter here to clear clipboard') }
    finally { if ((Get-Clipboard -Raw).Trim() -eq $value) { Set-Clipboard -Value ' ' } }
}
Connect-Cinema
