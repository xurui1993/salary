$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$hooksDir = Join-Path $root '.git\hooks'

if (-not (Test-Path $hooksDir)) {
  throw "Git hooks directory not found: $hooksDir"
}

$preCommitContent = @'
#!/bin/sh
python scripts/verify_no_rollback.py || exit 1
'@

$prePushContent = @'
#!/bin/sh
python scripts/verify_no_rollback.py || exit 1
remote="$1"
git fetch "$remote" main --quiet 2>/dev/null || true
if git rev-parse --verify "refs/remotes/$remote/main" >/dev/null 2>&1; then
  if ! git merge-base --is-ancestor "refs/remotes/$remote/main" HEAD; then
    echo "[防回滚拦截] 当前本地分支未包含远端 $remote/main 的最新提交，禁止非快进覆盖推送！请先执行 git pull --rebase。" >&2
    exit 1
  fi
fi
'@

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText(
  (Join-Path $hooksDir 'pre-commit'),
  ($preCommitContent -replace "`r`n", "`n"),
  $utf8NoBom
)
[System.IO.File]::WriteAllText(
  (Join-Path $hooksDir 'pre-push'),
  ($prePushContent -replace "`r`n", "`n"),
  $utf8NoBom
)

git -C $root config pull.ff only
git -C $root config push.default simple

Write-Host "Installed anti-rollback pre-commit & pre-push hooks and git ff-only protection in $hooksDir"
