#!/bin/bash
# 双击运行：打开管理面板，并自动填入本机已登录的 GitHub Token。
# 首次使用若有权限提示，执行一次：chmod +x scripts/start_manager.command
cd "$(dirname "$0")/.." || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "需要 python3，请先安装（Xcode 命令行工具或 brew install python）"
  read -r -p "按回车关闭…" _
  exit 1
fi

exec python3 scripts/manager_server.py "$@"
