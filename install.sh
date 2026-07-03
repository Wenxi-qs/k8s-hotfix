#!/usr/bin/env bash
# k8s-hotfix 安装脚本
# 用法: bash install.sh

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "=== k8s-hotfix 安装 ==="

echo "[1/2] 安装 Python 依赖..."
pip install paramiko pyyaml mcp

CONFIG_FILE="$SCRIPT_DIR/config.yaml"
if [ ! -f "$CONFIG_FILE" ]; then
  echo "[2/2] 创建配置模板 → $CONFIG_FILE"
  cp "$SCRIPT_DIR/config.yaml.example" "$CONFIG_FILE"
  echo "  📝 请编辑 $CONFIG_FILE 填入跳板机和 K8s 信息"
else
  echo "[2/2] 配置已存在，跳过"
fi

echo ""
echo "✅ 安装完成！请将以下内容加入 ~/.config/opencode/opencode.jsonc 的 mcp 段："
echo ""
echo '    "k8s-hotfix": {'
echo '      "type": "local",'
echo "      \"command\": [\"python3\", \"$SCRIPT_DIR/server.py\"],"
echo '      "enabled": true'
echo '    }'
echo ""
