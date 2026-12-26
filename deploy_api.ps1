param([string]$Repo = "tg-static-mirror")

# 通过 GitHub REST API 上传全部文件，绕过 git push / 凭据管理器 / 网络重置
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$token = $env:GITHUB_TOKEN
if (-not $token -and (Test-Path "$PSScriptRoot\.token")) {
    $token = (Get-Content "$PSScriptRoot\.token" -Raw).Trim()
}
if (-not $token) {
    $secure = Read-Host "Paste ghp_ token" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}
if (-not $token) { throw "Token is empty" }

$headers = @{
    Authorization = "Bearer $token"
    "User-Agent" = "tg-static-mirror"
    Accept = "application/vnd.github+json"
    "X-GitHub-Api-Version" = "2022-11-28"
}
$login = (Invoke-RestMethod -Uri "https://api.github.com/user" -Headers $headers).login

try {
    Invoke-RestMethod -Uri "https://api.github.com/repos/$login/$Repo" -Headers $headers -Method Get | Out-Null
} catch {
    Write-Output "Creating public repo $login/$Repo ..."
    $body = @{ name = $Repo; public = $true; auto_init = $true } | ConvertTo-Json
    Invoke-RestMethod -Uri "https://api.github.com/user/repos" -Headers $headers -Method Post -Body $body | Out-Null
}

$files = Get-ChildItem -Path $PSScriptRoot -Recurse -File | Where-Object {
    $rel = $_.FullName.Substring($PSScriptRoot.Length).TrimStart('\')
    $rel -notmatch '(^|\\)(\.git|__pycache__)(\\|$)' -and $rel -ne '.token' -and $rel -notlike '*.pyc'
}

foreach ($file in $files) {
    $rel = $file.FullName.Substring($PSScriptRoot.Length).TrimStart('\').Replace('\', '/')
    $uri = "https://api.github.com/repos/$login/$Repo/contents/$rel"
    $sha = $null
    try {
        $existing = Invoke-RestMethod -Uri $uri -Headers $headers -Method Get
        $sha = $existing.sha
    } catch { }

    $bytes = [IO.File]::ReadAllBytes($file.FullName)
    $body = @{
        message = "chore: upload $rel"
        content = [Convert]::ToBase64String($bytes)
        branch = "main"
    }
    if ($sha) { $body["sha"] = $sha }

    Invoke-RestMethod -Uri $uri -Headers $headers -Method Put -Body ($body | ConvertTo-Json -Compress) | Out-Null
    Write-Output "Uploaded $rel"
}

Write-Output "DONE: https://github.com/$login/$Repo"
Write-Output "Next: Settings -> Pages -> Deploy from a branch -> main /site -> Save"
