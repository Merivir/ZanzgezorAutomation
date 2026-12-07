# Pulls the latest changes (rebase) for the backend, frontend, and admin-ui
# repos cloned inside this project (gitignored, tracked by their own git history).

$repos = @("backend", "frontend", "admin-ui")
$root = Split-Path -Parent $PSScriptRoot

foreach ($name in $repos) {
    $path = Join-Path $root $name
    if (-not (Test-Path $path)) {
        Write-Host "SKIP: $name not found at $path" -ForegroundColor Yellow
        continue
    }

    Write-Host "`n=== $name ===" -ForegroundColor Cyan
    Push-Location $path
    try {
        git fetch origin
        git pull --rebase
    } finally {
        Pop-Location
    }
}
