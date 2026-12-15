# GhostESP Web Build

Build GhostESP trên máy Ubuntu của mày bằng trình duyệt điện thoại — không cần chờ tao nữa.

## Máy cần có

- Ubuntu (máy Boxd 8 core của mày là đủ), RAM 4 GB trở lên, ổ trống ~5 GB cho ESP-IDF + source.
- Python 3 (Ubuntu có sẵn).

## Cài đặt 1 lần

```bash
# 1. Chép thư mục này lên máy Ubuntu, ví dụ:
#    scp -r ghostesp-web-build boxd@100.97.208.80:~/
#    (hoặc tải file ghostesp-web-build.tar.gz về rồi giải nén)

# 2. Cài ESP-IDF 6.1 (tải ~1 GB, mất 10-20 phút, chỉ làm 1 lần)
cd ~/ghostesp-web-build
chmod +x install-esp-idf.sh start.sh server.py
./install-esp-idf.sh
```

## Đưa source lên máy Ubuntu

Chọn 1 trong 2 cách:

**Cách A — chép trực tiếp (nhanh nhất nếu source đã ở máy khác):**
```bash
scp -r GhostESP-Gay-v43 boxd@100.97.208.80:~/ghostesp/
```
Thư mục đích mặc định là `~/ghostesp` (mỗi cây source là 1 thư mục con).

**Cách B — tải lên qua web:** mở web build (bước dưới), chọn file nén source rồi bấm
"Tải lên & giải nén". Xong cây source sẽ hiện trong danh sách.

Định dạng nén hỗ trợ: `.zip`, `.tar`, `.tar.gz` / `.tgz`, `.tar.xz` / `.txz`,
`.tar.bz2` / `.tbz2`, `.tar.zst`, `.7z` (`.7z` cần `p7zip-full`, `.tar.zst` cần `zstd`).
File nén chứa 1 thư mục gốc thì thư mục đó thành tên cây; file nằm trực tiếp ở gốc
archive thì tên cây lấy từ tên file nén. Upload lại cây trùng tên sẽ thay thế bản cũ.
File nén chứa đường dẫn tuyệt đối, `..` hay link trỏ ra ngoài sẽ bị từ chối.

### Cấu hình build nằm trong file nén

Đặt `ghostesp-build.json` ở thư mục gốc của cây source, bên trong file nén.
Web sẽ đọc cấu hình này, tự điền vào form và build theo nó — sửa tay trên web
(số core, clean, target) vẫn ghi đè được cấu hình trong file:

```json
{
  "name": "GhostESP-Gay-v43",
  "target": "esp32s3",
  "jobs": 8,
  "clean": false,
  "sdkconfig": "configs/sdkconfig.esp32s3",
  "sdkconfig_defaults": "sdkconfig.defaults.esp32s3",
  "merge_bin": true,
  "app_bin": "build/Ghost_ESP_IDF.bin"
}
```

| Khóa | Ý nghĩa |
|---|---|
| `name` | Tiền tố tên file output (`<name>-flash.bin`), mặc định = tên cây |
| `target` | Chip đích (`esp32`, `esp32s3`, `esp32c3`…); khác `sdkconfig` hiện tại thì server chạy `idf.py set-target` |
| `jobs` | Số core build (1–32) |
| `clean` | `true` = xóa thư mục `build/` trước khi build |
| `sdkconfig` | File cấu hình chép đè lên `sdkconfig` trước khi build (bản cũ giữ ở `sdkconfig.pre-ghostesp.bak`) |
| `sdkconfig_defaults` | File (hoặc danh sách file) truyền cho idf.py qua `-DSDKCONFIG_DEFAULTS=` |
| `sdkconfig_overrides` | Danh sách dòng `CONFIG_...=giá_trị`_ap dụng vào `sdkconfig` + `sdkconfig.defaults` sau khi copy cấu hình board (dùng để vá config board cũ thiếu option mà code hiện tại cần, vd `CONFIG_LV_USE_BAR=y`) |
| `merge_bin` | `false` = bỏ qua bước gộp file flash |
| `app_bin` | Đường dẫn file app `.bin` để tải xuống, mặc định `build/Ghost_ESP_IDF.bin` |
| `idf_version`, `description` | Chỉ ghi chú, hiện trong log |

Không có `ghostesp-build.json` thì server dùng `sdkconfig` sẵn có trong source
(nếu lỡ có nhiều `sdkconfig.<target>` / `sdkconfig.defaults.<target>` thì chọn
target trên web). Cấu hình sai JSON/sai giá trị sẽ bị báo ⚠️ trên web và trong log,
phần đúng vẫn được dùng.

Ngoài ra web tự liệt kê mọi cấu hình board `configs/sdkconfig.*` có trong source
(GhostESP có hàng chục board) vào mục chọn cấu hình — chọn board nào là build
theo đúng file đó, không cần `ghostesp-build.json`.

## Chạy web build

```bash
cd ~/ghostesp-web-build
./start.sh
```

Mở trên điện thoại (cùng mạng nhà hoặc cùng Tailscale):

```
http://<IP-máy-Ubuntu>:8000
```

Ví dụ máy Boxd qua Tailscale: `http://100.97.208.80:8000`

Đổi port: `GHOSTESP_BUILD_PORT=8123 ./start.sh`
Đổi thư mục source: `GHOSTESP_SOURCE_DIR=~/workspace/ghostesp ./start.sh`

## Build sketch Arduino

Cây nào chứa sketch `.ino` (thư mục trùng tên file, sâu tối đa 2 cấp) và không
phải dự án ESP-IDF (`CMakeLists.txt` + `sdkconfig`) sẽ được tự nhận là
**Arduino**. Chọn cây đó trên web sẽ hiện ô chọn board **FQBN** (danh sách đọc từ
core esp32 đã cài bằng arduino-cli, ví dụ `esp32:esp32:esp32doit-devkit-v1`),
ẩn các ô target/board của ESP-IDF. Bấm Build, server gọi `arduino-cli compile`,
tự cài thư viện phổ biến còn thiếu (`TFT_eSPI`, `TJpg_Decoder` nếu sketch
#include), tự chép file `TFT_eSPI_User_Setup.h` đi kèm vào thư viện TFT_eSPI
(giữ bản gốc ở `User_Setup.h.orig`), rồi gộp flash bằng esptool cho board ESP32
thành `<cây>-<board>-flash.bin` để tải xuống như ESP-IDF. Đặt
`"fqbn": "esp32:esp32:esp32doit-devkit-v1"` trong `ghostesp-build.json` để chọn
board mặc định cho cây.

Máy build cần có `arduino-cli` và board package `esp32:esp32@2.0.17`:
```bash
arduino-cli core update-index
arduino-cli core install esp32:esp32@2.0.17   # thêm URL index của Espressif nếu thiếu
```

## Build (ESP-IDF)

1. Chọn cây source (ví dụ `GhostESP-Gay-v44`).
2. Chọn **cấu hình board** trong source (`configs/sdkconfig.<Board>`, ví dụ
   `CYD2USB`, `MarauderV8`…): web tự đặt target theo chip của board đó, copy file
   cấu hình vào `sdkconfig` + `sdkconfig.defaults` (giống hệt `build.py` của
   GhostESP), và chạy `set-target` nếu khác chip với lần build trước. Để trống
   thì dùng `sdkconfig` hiện tại / cấu hình trong `ghostesp-build.json`.
3. Số core: để **8** (máy 8 core). Máy yếu hơn thì giảm xuống.
4. Bấm **Build** — log chạy trực tiếp trên màn hình, đợi báo "Build xong!".
   Lỗi gửi lệnh (mạng, đăng nhập Sprite hết phiên…) sẽ hiện ❌ ngay trên nút
   trạng thái thay vì treo im lặng.
5. Bấm link **File flash gộp** để tải `*-flash.bin` về điện thoại. File của lần
   build trước vẫn tải lại được (link hiện sẵn khi chọn cây, không cần build lại).

Muốn build sạch từ đầu thì tick "Clean build" (lâu hơn, khoảng 4-6 phút trên máy 8 core;
build thường sau đó chỉ mất ~1 phút vì đã có sẵn file build cũ).

## Lịch sử build

Mọi lần build (thành công hay lỗi) đều được ghi vào mục **Lịch sử build** cuối trang:
thời gian, thời lượng, cây source, board, target, số core, dung lượng file flash.
Mỗi mục có link tải lại flash/app/log (nếu file còn), nút **Build lại** (điền lại
đúng cấu hình của lần đó rồi build), nút xóa từng mục hoặc **Xóa hết lịch sử**.
Lịch sử lưu bền ở `build-history.json` cạnh `server.py` (tối đa 100 mục, mới nhất
trước) — restart máy/server không mất. File flash đặt tên theo board
(`<cây>-<board>-flash.bin`) nên các lần build khác board không ghi đè nhau.
Các build có từ trước tính năng này được tự nhận từ file trong `output/`.

## Nạp file flash gộp lên ESP32

File `*-flash.bin` là file đã gộp bootloader + partition + app, nạp 1 lần ở địa chỉ 0x0:

```bash
pip install esptool
python3 -m esptool --chip esp32 -b 460800 write-flash 0x0 GhostESP-Gay-v43-flash.bin
```

(Cắm ESP32 vào máy Ubuntu bằng cáp USB, xem cổng là `/dev/ttyUSB0` hay `/dev/ttyACM0`,
thêm `-p /dev/ttyUSB0` vào lệnh trên nếu cần.)

## Ghi chú

- Web này **không có đăng nhập** — chỉ chạy trong mạng nhà / Tailscale, đừng mở port 8000 ra internet.
- Mỗi lần chỉ build 1 cây. Build xong mới build cây khác.
- Log build lưu ở `output/<tên-cây>-build.log`, file flash ở `output/<tên-cây>-flash.bin`.
- Lỗi `idf.py merge-bin` không ghi đè file cũ đã được xử lý trong `server.py`
  (xóa `build/merged-binary.bin` trước khi merge).
- Muốn thêm bài nhạc mới lên Cloudflare thì vẫn phải làm tay bằng Cloudflare API
  (upload MP3 + làm lại file `api/songs`) — web build này chỉ build firmware.
