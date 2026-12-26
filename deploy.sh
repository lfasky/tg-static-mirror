#!/usr/bin/env bash
# 一键创建 GitHub 仓库并推送静态镜像项目（在 Git Bash / macOS / Linux 下运行）
# 用法: GITHUB_TOKEN=ghp_xxx bash deploy.sh [ repo-name ]
set -euo pipefail

REPO="${1:-tg-static-mirror}"
if [ -z "${GITHUB_TOKEN:-}" ] && [ -f "$(dirname "$0")/.token" ]; then
  export GITHUB_TOKEN="$(tr -d '\r\n' < "$(dirname "$0")/.token")"
fi
: "${GITHUB_TOKEN:?请先设置 GITHUB_TOKEN（Personal Access Token，勾选 repo 权限）}"

API="https://api.github.com"
LOGIN=$(curl -fsS -H "Authorization: Bearer $GITHUB_TOKEN" "$API/user" \
  | python -c "import sys,json;print(json.load(sys.stdin)['login'])")

if ! curl -fsS -o /dev/null -H "Authorization: Bearer $GITHUB_TOKEN" "$API/repos/$LOGIN/$REPO"; then
  echo "创建公开仓库 $LOGIN/$REPO ..."
  curl -fsS -X POST -H "Authorization: Bearer $GITHUB_TOKEN" \
    -H "Accept: application/vnd.github+json" \
    -d "{\"name\":\"$REPO\",\"public\":true,\"auto_init\":true}" \
    "$API/user/repos" >/dev/null
fi

cd "$(dirname "$0")"
git init -q
git checkout -q -B main
git add -A
git -c user.name="$LOGIN" -c user.email="$LOGIN@users.noreply.github.com" \
  commit -q -m "feat: static Telegram mirror via GitHub Actions" || true

# Token 只通过临时 header 传递，不写入 .git/config
git -c http.extraheader="AUTHORIZATION: bearer $GITHUB_TOKEN" \
  push -q -u "https://github.com/$LOGIN/$REPO.git" main

echo "推送完成: https://github.com/$LOGIN/$REPO"
echo "下一步: 仓库 Settings -> Pages -> Build and deployment -> Deploy from a branch -> main /site -> Save"
