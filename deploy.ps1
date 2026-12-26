param([string]$Repo = "tg-static-mirror")

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$gitExe = (Get-Command git -ErrorAction SilentlyContinue).Source
if (-not $gitExe) {
    $candidates = @(
        "$env:ProgramFiles\Git\cmd\git.exe",
        "$env:ProgramFiles\Git\bin\git.exe",
        "${env:ProgramFiles(x86)}\Git\cmd\git.exe",
        "$env:LOCALAPPDATA\Programs\Git\cmd\git.exe"
    )
    # WorkBuddy 自带 PortableGit，无需另装 Git for Windows
    foreach ($root in @("${env:ProgramFiles(x86)}\WorkBuddy", "$env:ProgramFiles\WorkBuddy", "D:\Program Files (x86)\WorkBuddy", "D:\Program Files\WorkBuddy")) {
        if (Test-Path "$root\versions") {
            Get-ChildItem "$root\versions" -Directory -ErrorAction SilentlyContinue | ForEach-Object {
                $candidates += "$($_.FullName)\resources\vendor\PortableGit\cmd\git.exe"
                $candidates += "$($_.FullName)\resources\vendor\PortableGit\mingw64\bin\git.exe"
            }
        }
    }
    $gitExe = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $gitExe) {
    throw "Git not found. Install Git for Windows (https://git-scm.com/download/win), or run deploy.sh in Git Bash."
}
function Invoke-Git([string[]]$GitArgs) { & $gitExe @GitArgs; if ($LASTEXITCODE -ne 0) { throw "git $($GitArgs -join ' ') failed" } }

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

$headers = @{ Authorization = "Bearer $token"; "User-Agent" = "tg-static-mirror"; Accept = "application/vnd.github+json" }
$login = (Invoke-RestMethod -Uri "https://api.github.com/user" -Headers $headers).login

try {
    Invoke-RestMethod -Uri "https://api.github.com/repos/$login/$Repo" -Headers $headers -Method Get | Out-Null
} catch {
    Write-Output "Creating public repo $login/$Repo ..."
    $body = @{ name = $Repo; public = $true; auto_init = $true } | ConvertTo-Json
    Invoke-RestMethod -Uri "https://api.github.com/user/repos" -Headers $headers -Method Post -Body $body | Out-Null
}

Invoke-Git @("init", "-q")
Invoke-Git @("checkout", "-q", "-B", "main")
Invoke-Git @("add", "-A")
& $gitExe -c "user.name=$login" -c "user.email=$login@users.noreply.github.com" commit -q -m "feat: static Telegram mirror via GitHub Actions"
if ($LASTEXITCODE -gt 1) { throw "git commit failed" }

$env:GIT_CONFIG_COUNT = "1"
$env:GIT_CONFIG_KEY_0 = "http.extraheader"
$env:GIT_CONFIG_VALUE_0 = "AUTHORIZATION: bearer $token"
$pushed = $false
for ($attempt = 1; $attempt -le 3; $attempt++) {
    & $gitExe push -q -u "https://github.com/$login/$Repo.git" main
    if ($LASTEXITCODE -eq 0) { $pushed = $true; break }
    Write-Output "push attempt $attempt failed, retrying ..."
}
if (-not $pushed) { throw "git push failed after 3 attempts (network reset)" }

Write-Output "Pushed: https://github.com/$login/$Repo"
Write-Output "Next: Settings -> Pages -> Deploy from a branch -> main /site -> Save"
