#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GhostESP Build Bot — điều khiển web build (server.py ở thư mục cha) qua Discord.

Bot chỉ là giao diện chat: mọi thao tác build/upload/xóa/lịch sử đều gọi
HTTP API nội bộ của web server (http://127.0.0.1:8000), nên logic build
chỉ nằm ở một nơi. Cần web server chạy trước (./start.sh ở thư mục cha).

Token: đặt biến môi trường DISCORD_BOT_TOKEN hoặc ghi vào file .env cạnh
bot.py (định dạng: DISCORD_BOT_TOKEN=...). Xem README.md trong thư mục này
để tạo bot trên Discord Developer Portal.
"""

import asyncio
import io
import json
import os
import re
import shlex
import urllib.error
import urllib.parse
import urllib.request

import discord
from discord.ext import commands

API_BASE = os.environ.get("GHOSTESP_WEB_API", "http://127.0.0.1:8000")
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

intents = discord.Intents.default()
intents.message_content = True  # bắt buộc để đọc lệnh prefix, bật trong Developer Portal
bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None,  # dùng lệnh !help tự viết bằng tiếng Việt ở dưới
    description="Bot build GhostESP qua Discord — tải source lên, build ESP-IDF, "
                "tải file flash về ngay trong kênh chat. Gõ !help để xem lệnh.",
)


# ------------------------------------------------------------------ HTTP API
def _api(method, path, body=None):
    """Gọi API nội bộ của web server (đồng bộ, chạy trong thread riêng)."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(API_BASE + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "HTTP %d" % e.code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Không gọi được web server (%s): %s" % (API_BASE, e)}


async def api(method, path, body=None):
    return await asyncio.to_thread(_api, method, path, body)


def _api_upload(filename, data_bytes):
    boundary = "----GhostEspBotBoundary7MA4YWxkTrZu0gW"
    head = ("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
            "filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"
            % (boundary, filename)).encode("utf-8", "replace")
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    req = urllib.request.Request(
        API_BASE + "/api/upload", data=head + data_bytes + tail,
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "HTTP %d" % e.code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Không gọi được web server: %s" % e}


def _api_download(name):
    url = API_BASE + "/download/" + urllib.parse.quote(name)
    with urllib.request.urlopen(url, timeout=180) as r:
        return r.read()


async def send_long(ctx, text):
    """Gửi văn bản dài, tự chia đoạn dưới giới hạn 2000 ký tự của Discord."""
    text = text or "(trống)"
    for i in range(0, len(text), 1900):
        await ctx.send(text[i:i + 1900])


def _tail_lines(text, n):
    lines = (text or "").splitlines()
    return lines[-n:] if n > 0 else lines


# ------------------------------------------------------------------ lệnh bot
@bot.command(brief="Chào bot", aliases=["kiemtra", "alive"])
async def ping(ctx):
    """Kiểm tra bot còn sống không."""
    await ctx.send("🏓 Bot đây, đang trực tuyến! Web build API: " + API_BASE)


@bot.command(brief="Xem hướng dẫn dùng bot", name="help")
async def help_cmd(ctx):
    """!help — liệt kê tất cả lệnh của bot."""
    lines = ["**🤖 Bot GhostESP Build — các lệnh có sẵn:**", ""]
    for cmd in sorted(bot.commands, key=lambda c: c.name):
        if cmd.name == "help":
            continue
        short = (cmd.help or cmd.brief or "").strip().splitlines()
        desc = short[0].strip() if short else ""
        alias = (" (bí danh: " + ", ".join("!" + a for a in cmd.aliases) + ")") \
            if getattr(cmd, "aliases", None) else ""
        lines.append("• `!%s`%s — %s" % (cmd.name, alias, desc))
    lines.append("")
    lines.append("Cây có dấu cách trong tên thì đặt trong nháy kép, "
                 "ví dụ: `!build \"Claude cu to\"`.")
    await send_long(ctx, "\n".join(lines))


@bot.event
async def on_command_error(ctx, error):
    """Báo lỗi lệnh bằng tiếng Việt thay vì tiếng Anh mặc định."""
    if isinstance(error, commands.CommandNotFound):
        await ctx.send("❓ Không có lệnh đó. Gõ `!help` để xem danh sách lệnh.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("❌ Thiếu đối số. Gõ `!help` để xem cách dùng lệnh.")
    elif isinstance(error, commands.BadArgument):
        await ctx.send("❌ Đối số không hợp lệ. Gõ `!help` để xem cách dùng lệnh.")
    elif isinstance(error, commands.CommandOnCooldown):
        await ctx.send("⏳ Thao tác quá nhanh, đợi vài giây rồi thử lại.")
    else:
        print("Lỗi lệnh %s: %r" % (ctx.command, error), flush=True)
        await ctx.send("❌ Có lỗi xảy ra khi chạy lệnh, thử lại sau hoặc xem log máy build.")


@bot.command(brief="Liệt kê cây source", aliases=["cay", "danhsach"])
async def trees(ctx):
    """!trees — liệt kê các cây source trên máy build (ESP-IDF)."""
    j = await api("GET", "/api/trees")
    items = j.get("trees") or []
    if not items:
        await ctx.send("Chưa có cây source nào. Dùng `!upload` kèm file .zip/.tar để tải lên.")
        return
    lines = ["**🌲 Cây source trên máy build:**"]
    for t in items:
        cfg = t.get("config") or {}
        mark = " (chưa hoàn chỉnh)" if t.get("kind") == "unknown" else ""
        ready = " 📦 đã có flash" if t.get("flash_ready") else ""
        tgt = cfg.get("detected_target") or cfg.get("target") or ""
        lines.append("• `%s`%s%s%s" % (t["name"], mark, ready,
                                       (" — target " + tgt) if tgt else ""))
    await send_long(ctx, "\n".join(lines))


@bot.command(brief="Trạng thái build hiện tại", aliases=["trangthai"])
async def status(ctx):
    """!status — xem build đang chạy/dừng ở đâu + vài dòng log cuối."""
    s = await api("GET", "/api/status")
    icon = {"running": "⏳", "success": "✅", "failed": "❌"}.get(s.get("status"), "💤")
    text = "%s **%s** %s" % (icon, s.get("status"), s.get("message") or "")
    if s.get("tree"):
        text += "\nCây: `%s` | bắt đầu: %s" % (s.get("tree"), s.get("started_at") or "?")
    j = await api("GET", "/api/log?offset=0")
    tail = _tail_lines(j.get("text", ""), 12)
    if tail:
        text += "\n```\n" + "\n".join(tail)[:1500] + "\n```"
    await ctx.send(text)


@bot.command(brief="Xem log build")
async def log(ctx, lines: int = 30):
    """!log [số dòng] — xem đoạn cuối log của lần build gần nhất."""
    j = await api("GET", "/api/log?offset=0")
    tail = _tail_lines(j.get("text", ""), max(1, min(lines, 200)))
    if not tail:
        await ctx.send("(Log trống — chưa build lần nào từ khi server khởi động "
                       "hoặc vừa bấm Xóa log.)")
        return
    await send_long(ctx, "```\n" + "\n".join(tail) + "\n```")


@bot.command(brief="Xem lịch sử build", aliases=["lichsu"])
async def history(ctx, n: int = 10):
    """!history [số mục] — các lần build gần nhất, kèm link tải trong web UI."""
    j = await api("GET", "/api/history")
    items = (j.get("history") or [])[:max(1, min(n, 30))]
    if not items:
        await ctx.send("Chưa có lịch sử build nào.")
        return
    lines = ["**📜 Lịch sử build (mới nhất trước):**"]
    for h in items:
        icon = "✅" if h.get("status") == "success" else "❌"
        dur = h.get("duration_sec")
        dur_txt = (" ⏱ %ds" % dur) if isinstance(dur, (int, float)) else ""
        lines.append("%s %s | `%s`%s — %s" % (
            icon, h.get("finished_at") or "?", h.get("tree") or "?",
            dur_txt, (h.get("message") or "")[:90]))
    await send_long(ctx, "\n".join(lines))


@bot.command(brief="Hủy build đang chạy", aliases=["huy"])
async def cancel(ctx):
    """!cancel — hủy lần build đang chạy dở."""
    r = await api("POST", "/api/build/cancel", {})
    if r.get("ok"):
        await ctx.send("🛑 Đã gửi lệnh hủy build.")
    else:
        await ctx.send("❌ " + (r.get("error") or "Không hủy được."))


@bot.command(brief="Xóa log trên màn hình", aliases=["xoalog"])
async def clearlog(ctx):
    """!clearlog — xóa log build trong bộ nhớ của web server."""
    r = await api("POST", "/api/log/clear", {})
    await ctx.send("🧹 Đã xóa log." if r.get("ok") else "❌ " + (r.get("error") or "Lỗi"))


@bot.command(brief="Xóa cây source", aliases=["xoa"])
async def delete(ctx, *, tree_name: str = ""):
    """!delete <tên cây> — xóa cây source (hỏi xác nhận trước khi xóa)."""
    tree = tree_name.strip().strip('"')
    if not tree:
        await ctx.send("Cần tên cây: `!delete <tên cây>` (xem `!trees`).")
        return
    j = await api("GET", "/api/trees")
    names = [t["name"] for t in (j.get("trees") or [])]
    match = next((x for x in names if x.lower() == tree.lower()), None)
    if not match:
        await ctx.send("❌ Không thấy cây `%s`. Danh sách: %s"
                       % (tree, ", ".join(names) or "(trống)"))
        return
    tree = match
    prompt = await ctx.send(
        "⚠️ Xóa toàn bộ source **%s** khỏi máy build?\n"
        "Hành động này không khôi phục được (file flash đã build vẫn còn trong "
        "lịch sử web). Gõ `xóa` trong 60 giây để xác nhận." % tree)

    def check(m):
        return (m.author == ctx.author and m.channel == ctx.channel
                and m.content.strip().lower() in ("xóa", "xoa", "yes", "ok",
                                                  "confirm", "delete"))

    try:
        await bot.wait_for("message", check=check, timeout=60)
    except asyncio.TimeoutError:
        await prompt.edit(content="⌛ Hủy xóa (hết thời gian xác nhận).")
        return
    r = await api("POST", "/api/tree/delete", {"tree": tree})
    if r.get("ok"):
        await ctx.send("🗑️ Đã xóa source `%s`." % tree)
    else:
        await ctx.send("❌ Xóa thất bại: " + (r.get("error") or "Lỗi"))


@bot.command(brief="Tải source lên từ file đính kèm", aliases=["tai", "up"])
async def upload(ctx):
    """!upload — đính kèm file .zip/.tar.* vào cùng tin nhắn để tải source lên máy build."""
    if not ctx.message.attachments:
        await ctx.send("Hãy đính kèm file nén source (.zip, .tar.gz, .tar.xz, "
                       ".tar.bz2, .tar.zst, .7z) vào cùng tin nhắn với lệnh `!upload`.")
        return
    att = ctx.message.attachments[0]
    if att.size > 600 * 1024 * 1024:
        await ctx.send("❌ File quá lớn (>600 MB).")
        return
    msg = await ctx.send("⏳ Đang nhận `%s` (%.1f MB)…" % (att.filename,
                                                           att.size / 1048576))
    data = await att.read()
    r = await asyncio.to_thread(_api_upload, att.filename, data)
    if r.get("ok"):
        await msg.edit(content="✅ Đã tải lên & giải nén cây `%s` (%s, %.2f MB). "
                               "Gõ `!build %s` để build."
                       % (r.get("tree"), r.get("format"), r.get("size_mb") or 0,
                          r.get("tree")))
    else:
        await msg.edit(content="❌ Tải lên thất bại: " + (r.get("error") or "Lỗi"))


@bot.command(brief="Build một cây source", aliases=["xay", "bd"])
async def build(ctx, *, args: str = ""):
    """!build <tên cây> [board] [jobs=N] [--clean]

    Ví dụ: !build GhostESP-Gay-v44 CYD2USB jobs=8
           !build "Claude cu to" --clean
    Cây có dấu cách thì đặt tên trong nháy kép. board là tên cấu hình trong
    configs/ của cây (vd CYD2USB) hoặc bỏ trống để dùng sdkconfig/cấu hình trong file.
    """
    jobs, clean, board, positional = 8, False, None, []
    for tok in shlex.split(args or ""):
        low = tok.lower()
        if low == "--clean":
            clean = True
        elif low.startswith("jobs="):
            try:
                jobs = max(1, min(32, int(tok.split("=", 1)[1])))
            except ValueError:
                await ctx.send("❌ jobs= phải là số.")
                return
        elif low.startswith("board="):
            board = tok.split("=", 1)[1]
        else:
            positional.append(tok)
    if not positional:
        await ctx.send("Cần tên cây: `!build <tên cây> [board] [jobs=N] [--clean]` "
                       "(xem `!trees`).")
        return
    j = await api("GET", "/api/trees")
    trees = {t["name"]: t for t in (j.get("trees") or [])}
    tree = next((n for n in trees if n.lower() == positional[0].lower()), None)
    board_toks = positional[1:]
    if tree is None or (len(positional) > 1 and not board and
                        " ".join(positional) in trees):
        joined = " ".join(positional)
        match = next((n for n in trees if n.lower() == joined.lower()), None)
        if match:
            tree, board_toks = match, []
    if tree is None:
        await ctx.send("❌ Không thấy cây `%s`. Danh sách: %s"
                       % (" ".join(positional), ", ".join(trees) or "(trống)"))
        return
    cfg = trees[tree].get("config") or {}
    sdkconfig = None
    if board and not board_toks:
        pass
    elif board_toks:
        want = board_toks[-1] if len(board_toks) == 1 else None
        rest = board_toks[:-1]
        if want is not None:
            hit = next((b for b in (cfg.get("board_configs") or [])
                        if b["board"].lower() == want.lower()
                        or b["path"].lower() == want.lower()), None)
            if hit:
                board = hit["path"]
                if rest:
                    # còn token thừa: ghép lại thành tên cây nếu khớp
                    cand = " ".join(positional[:-1])
                    if cand in trees:
                        tree = cand
            else:
                await ctx.send("❌ Không thấy board `%s` trong cây %s. "
                               "Các board: %s" % (want, tree, ", ".join(
                                   b["board"] for b in (cfg.get("board_configs") or [])[:20])))
                return
    if board and not board_toks:
        hit = next((b for b in (cfg.get("board_configs") or [])
                    if b["board"].lower() == board.lower()
                    or b["path"].lower() == board.lower()), None)
        if hit:
            board = hit["path"]
    r = await api("POST", "/api/build", {
        "tree": tree, "jobs": jobs, "clean": clean,
        "target": None, "sdkconfig": board,
    })
    if not r.get("ok"):
        await ctx.send("❌ Không bắt đầu được build: " + (r.get("error") or "Lỗi"))
        return
    msg = await ctx.send("⏳ Đang build **%s** (%d core%s)…" % (
        tree, jobs, ", clean" if clean else ""))
    offset, last_edit, lines = 0, 0.0, []
    status = {}
    while True:
        await asyncio.sleep(4)
        status = await api("GET", "/api/status")
        lj = await api("GET", "/api/log?offset=%d" % offset)
        if lj.get("text"):
            lines.extend(lj["text"].splitlines())
            lines = lines[-40:]
            offset = lj.get("offset", offset)
        if status.get("status") in ("success", "failed"):
            break
        now = asyncio.get_event_loop().time()
        if now - last_edit >= 10 and lines:
            last_edit = now
            body = "\n".join(lines[-14:])
            content = "⏳ Đang build **%s**…\n```\n%s\n```" % (tree, body[-1500:])
            try:
                await msg.edit(content=content)
            except discord.HTTPException:
                pass
    ok = status.get("status") == "success"
    tail = "\n".join(lines[-12:])
    final = ("%s **Build xong!** %s\n```\n%s\n```"
             % ("✅", status.get("message") or "", tail[-1200:]) if ok else
             "%s **Build lỗi** %s\n```\n%s\n```"
             % ("❌", status.get("message") or "", tail[-1200:]))
    try:
        await msg.edit(content=final[:1900])
    except discord.HTTPException:
        await send_long(ctx, final)
    files = []
    for d in status.get("downloads") or []:
        name = os.path.basename(urllib.parse.unquote(d.get("url", "")))
        try:
            data = await asyncio.to_thread(_api_download, name)
            files.append(discord.File(io.BytesIO(data), filename=name))
        except Exception:  # noqa: BLE001
            pass
    if files:
        await ctx.send("📦 File kết quả:", files=files)


# ------------------------------------------------------------------ khởi động
def load_token():
    tok = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if tok:
        return tok
    try:
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("DISCORD_BOT_TOKEN="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


@bot.event
async def on_ready():
    await bot.change_presence(activity=discord.Game(name="!help để xem lệnh"))
    print("Bot đã trực tuyến: %s (máy chủ: %s)" % (
        bot.user, ", ".join(g.name for g in bot.guilds) or "(chưa vào máy chủ nào)"),
        flush=True)


if __name__ == "__main__":
    token = load_token()
    if token.startswith("Bot "):
        token = token[4:].strip()
    if not token:
        print("Chưa có DISCORD_BOT_TOKEN. Đặt biến môi trường hoặc ghi vào file "
              ".env cạnh bot.py (DISCORD_BOT_TOKEN=...). Xem README.md.")
        raise SystemExit(2)
    bot.run(token)
