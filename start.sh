#!/bin/bash
# Chạy GhostESP Web Build.
# Mặc định: source ở ~/ghostesp, port 8000.
# Đổi thư mục source:  GHOSTESP_SOURCE_DIR=~/workspace/ghostesp ./start.sh
# Đổi port:            GHOSTESP_BUILD_PORT=8123 ./start.sh
cd "$(dirname "$0")"
exec python3 server.py "$@"
