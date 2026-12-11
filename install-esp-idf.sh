#!/bin/bash
# Cài ESP-IDF 6.1 trên Ubuntu — chỉ chạy 1 lần.
# Tải toolchain ~1 GB, mất khoảng 10-20 phút tùy mạng.
set -e

echo "=== 1. Cài gói hệ thống ==="
sudo apt-get update
sudo apt-get install -y git wget flex bison gperf python3 python3-pip python3-venv \
    cmake ninja-build ccache libffi-dev libssl-dev dfu-util libusb-1.0-0 \
    unzip tar xz-utils

echo "=== 2. Tải ESP-IDF 6.1 ==="
if [ -d "$HOME/esp-idf-v6.1" ]; then
    echo "Đã có $HOME/esp-idf-v6.1, bỏ qua bước clone."
else
    git clone --branch v6.1 --depth 1 --recursive --shallow-submodules https://github.com/espressif/esp-idf.git "$HOME/esp-idf-v6.1"
fi

echo "=== 3. Cài toolchain ESP32 ==="
cd "$HOME/esp-idf-v6.1"
./install.sh esp32

echo ""
echo "=== XONG ==="
echo "Mỗi lần mở terminal mới để build, chạy 1 lệnh này trước:"
echo "  source ~/esp-idf-v6.1/export.sh"
echo "Web build (server.py) tự làm bước này, không cần chạy tay."
echo "Giờ chạy:  ./start.sh"
