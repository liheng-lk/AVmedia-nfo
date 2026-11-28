#!/usr/bin/env bash
# 自动下载最新 StrmAssistant.dll（神医助手）到 Emby 插件目录
set -euo pipefail

EMBY_PLUGINS_DIR="${1:-./emby/config/plugins}"
mkdir -p "${EMBY_PLUGINS_DIR}"

echo "[+] 正在查询 sjtuross/StrmAssistant 最新 Release..."
DOWNLOAD_URL=$(
  curl -fsSL https://api.github.com/repos/sjtuross/StrmAssistant/releases/latest \
    | grep -Eo 'https://[^"]+/StrmAssistant\.dll' \
    | head -n 1
)

if [[ -z "${DOWNLOAD_URL}" ]]; then
  echo "[!] 未能自动解析下载链接，请手动从 https://github.com/sjtuross/StrmAssistant/releases 下载 StrmAssistant.dll 放入 ${EMBY_PLUGINS_DIR}"
  exit 1
fi

echo "[+] 正在下载: ${DOWNLOAD_URL}"
curl -fL "${DOWNLOAD_URL}" -o "${EMBY_PLUGINS_DIR}/StrmAssistant.dll"
chmod 644 "${EMBY_PLUGINS_DIR}/StrmAssistant.dll"

echo "[✓] StrmAssistant.dll 已安装至 ${EMBY_PLUGINS_DIR}/StrmAssistant.dll"
echo "    请执行 'docker compose restart emby' 重启 Emby 生效。"
