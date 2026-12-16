# GhostESP Build Bot (Discord)

Điều khiển máy build GhostESP ngay trong Discord thay vì mở web UI:
liệt kê cây source, build (ESP-IDF) kèm theo dõi log trực tiếp, tải file
flash về, upload source từ file đính kèm, xóa cây, xem lịch sử. Bot chỉ
là lớp giao diện — mọi thao tác gọi HTTP API nội bộ của web server
(`http://127.0.0.1:8000`, đổi bằng biến môi trường `GHOSTESP_WEB_API`),
nên web server ở thư mục cha phải đang chạy (`./start.sh`).

## Tạo bot trên Discord (làm 1 lần)

1. Vào https://discord.com/developers/applications → **New Application**,
   đặt tên (vd `GhostESP Build`).
2. Mục **Bot** → **Reset Token** → chép token.
3. Mục **Bot** → bật **Message Content Intent** (bắt buộc để bot đọc lệnh `/`).
4. Mời bot vào server của bạn: mở
   `https://discord.com/api/oauth2/authorize?client_id=<CLIENT_ID>&permissions=110080&scope=bot`
   (thay `<CLIENT_ID>` bằng App ID ở trang General Information) rồi chọn
   server. Quyền 110080 gồm: View Channel, Send Messages, Read Message
   History, Attach Files.

## Cài đặt trên máy build

```bash
cd ghostesp-web-build/discord-bot
python3 -m venv ~/discord-bot-venv
~/discord-bot-venv/bin/pip install -r requirements.txt
cp .env.example .env   # rồi điền token: DISCORD_BOT_TOKEN=...
chmod 600 .env
~/discord-bot-venv/bin/python bot.py
```

Chạy như service của Sprite (tự sống lại khi máy wake/boot):

```bash
sprite-env services create ghostesp-bot --cmd ~/discord-bot-venv/bin/python \
  --args bot.py --dir ~/ghostesp-web-build/discord-bot \
  --env PYTHONUNBUFFERED=1 --no-stream
```

Token đặt bằng biến môi trường `DISCORD_BOT_TOKEN` cũng được (ưu tiên hơn
file `.env`). Token chỉ nằm trên máy build trong `.env` (đã chặn commit
bằng `.gitignore`) — tuyệt đối không push token lên GitHub; lộ token thì
vào Developer Portal bấm Reset Token.

## Lệnh trong Discord (slash `/` — gõ `!` cũ vẫn dùng được)

| Lệnh | Việc |
|---|---|
| `/ping` | Kiểm tra bot sống |
| `/trees` | Liệt kê cây source trên máy |
| `/build <cây> [board] [jobs=N] [--clean]` | Build cây (board là tên trong `configs/`, vd `CYD2USB`); log chảy trực tiếp trong kênh, xong tự gửi file flash/app/log đính kèm |
| `/status` | Trạng thái build hiện tại |
| `/log [số dòng]` | Xem đoạn cuối log build gần nhất |
| `/cancel` | Hủy build đang chạy |
| `/history [số mục]` | Lịch sử build gần nhất |
| `/upload` | Đính kèm file .zip/.tar vào cùng tin nhắn để tải source lên |
| `/delete <cây>` | Xóa cây source (bot hỏi xác nhận `xóa` trong 60 giây) |
| `/clearlog` | Xóa log trong bộ nhớ của web server |
| `/help` | Liệt kê lệnh |

Cây có dấu cách trong tên (vd `Claude cu to`) điền thẳng vào ô `tree` của `/build`.

Mỗi lần chỉ build 1 cây (server khóa chạy song song, giống web UI).
File >25 MB không gửi đính kèm qua Discord được (giới hạn Discord) —
lúc đó tải file từ web UI.
