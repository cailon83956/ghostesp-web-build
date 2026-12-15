#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GhostESP Web Build — build GhostESP trên Ubuntu bằng trình duyệt điện thoại.

Chạy trên máy Ubuntu (VD: máy Boxd 8 core của Gay):
    python3 server.py
    # hoặc: python3 server.py --source ~/ghostesp --port 8000 --jobs 8

Mở trên điện thoại (cùng mạng / cùng Tailscale):
    http://<IP-may-Ubuntu>:8000

Chức năng:
  - Chọn cây source GhostESP -> Build (idf.py build, dùng N core)
  - Tự động gộp file flash (idf.py merge-bin) -> tải file *-flash.bin về
  - Upload file source .tar.xz / .tar.gz lên máy rồi build luôn
  - Xem log build trực tiếp trên web

Chỉ dùng thư viện chuẩn của Python (+ lệnh hệ thống 7z/tar nếu có,
cho định dạng .7z / .tar.zst). Không cần cài thêm gì.

File nén upload được: .zip, .tar, .tar.gz/.tgz, .tar.xz/.txz,
.tar.bz2/.tbz2, .tar.zst, .7z. Trong file nén, đặt ghostesp-build.json
ở thư mục gốc của cây source để server tự build theo cấu hình đó
(xem README). File không có cấu hình thì dùng sdkconfig sẵn có.

Bảo mật: KHÔNG có đăng nhập — chỉ chạy trong mạng nhà / Tailscale,
đừng mở port này ra internet.
"""

import argparse
import glob
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SOURCE_DIR = os.environ.get("GHOSTESP_SOURCE_DIR", os.path.expanduser("~/ghostesp"))
IDF_EXPORT = os.environ.get("GHOSTESP_IDF_EXPORT", os.path.expanduser("~/esp-idf-v6.1/export.sh"))
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "output")
UPLOAD_DIR = os.path.join(SCRIPT_DIR, "uploads")
DEFAULT_PORT = int(os.environ.get("GHOSTESP_BUILD_PORT", "8000"))
MAX_LOG_LINES = 30000
MAX_UPLOAD_BYTES = 600 * 1024 * 1024  # 600 MB
MAX_EXTRACTED_BYTES = 5 * 1024 * 1024 * 1024  # 5 GB sau giải nén

# Định dạng nén nhận được khi upload (map đuôi file -> nhãn định dạng)
ARCHIVE_FORMATS = (
    ".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst", ".tar.zstd",
    ".tgz", ".txz", ".tbz2", ".tar", ".zip", ".7z",
)
# File cấu hình build đặt trong file nén (ở thư mục gốc cây source)
BUILD_CONFIG_FILES = ["ghostesp-build.json", "build-config.json", "ghostesp.json"]
BUILD_CONFIG_KEYS = {
    "jobs", "clean", "target", "sdkconfig", "sdkconfig_defaults",
    "sdkconfig_overrides", "merge_bin", "app_bin", "name", "fqbn",
    "idf_version", "description",
}
VALID_TARGETS = {
    "esp32", "esp32s2", "esp32s3", "esp32c2", "esp32c3", "esp32c6",
    "esp32h2", "esp32c5", "esp32p4", "linux",
}

os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(SOURCE_DIR, exist_ok=True)

# ---------------------------------------------------------------- trạng thái
state_lock = threading.Lock()
log_lock = threading.Lock()
state = {
    "status": "idle",        # idle | running | success | failed
    "tree": None,
    "exit_code": None,
    "message": "",
    "downloads": [],         # [{label, url}]
    "started_at": None,
    "finished_at": None,
}
log_lines = []
build_thread = None

# Lịch sử build: lưu bền ở build-history.json cạnh server.py (mới nhất trước)
HISTORY_FILE = os.path.join(SCRIPT_DIR, "build-history.json")
MAX_HISTORY = 100
history_lock = threading.Lock()
_build_history = []


def set_state(**kw):
    with state_lock:
        state.update(kw)


def append_log(line):
    with log_lock:
        log_lines.append(line)
        del log_lines[: -MAX_LOG_LINES]


def clear_log():
    with log_lock:
        log_lines.clear()


# ---------------------------------------------------------------- lịch sử build
def _now_iso(ts=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or time.time()))


def _save_history_locked():
    # File tạm riêng theo tiến trình+luồng: restart có thể có 2 tiến trình
    # cùng ghi, dùng chung một .tmp sẽ làm hỏng JSON. Định dạng mới bọc
    # trong {"version":1,"entries":[...]} để phân biệt "xóa hết" với hỏng file.
    tmp = "%s.tmp%d.%d" % (HISTORY_FILE, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "entries": _build_history}, f,
                  ensure_ascii=False, indent=1)
    os.replace(tmp, HISTORY_FILE)


def _backfill_history():
    """Nhận các build cũ từ file trong output/ (trước khi có tính năng này)."""
    entries = []
    try:
        known_trees = sorted(d for d in os.listdir(SOURCE_DIR)
                             if os.path.isdir(os.path.join(SOURCE_DIR, d))
                             and not d.startswith("."))
    except OSError:
        known_trees = []
    try:
        out_files = sorted(os.listdir(OUTPUT_DIR))
    except OSError:
        out_files = []
    for fname in out_files:
        if not fname.endswith("-flash.bin"):
            continue
        stem = fname[: -len("-flash.bin")]
        tree = ""
        for cand in sorted(known_trees, key=len, reverse=True):
            if stem == cand or stem.startswith(cand + "-"):
                tree = cand
                break
        if not tree:
            continue
        board = stem[len(tree) + 1:] if stem != tree else ""
        fpath = os.path.join(OUTPUT_DIR, fname)
        try:
            mtime = os.path.getmtime(fpath)
            size = os.path.getsize(fpath)
        except OSError:
            continue
        app_file = stem + "-app.bin"
        log_name = tree + "-build.log"
        log_file = ""
        log_path = os.path.join(OUTPUT_DIR, log_name)
        if log_name in out_files and os.path.isfile(log_path) \
                and abs(os.path.getmtime(log_path) - mtime) < 180:
            log_file = log_name
        entries.append({
            "id": "backfill-" + str(int(mtime * 1000)),
            "tree": tree, "board": board,
            "sdkconfig": ("configs/sdkconfig." + board if board else ""),
            "target": "", "jobs": None, "clean": False,
            "status": "success", "exit_code": 0,
            "message": "Build trước khi có lịch sử (nhận từ file output)",
            "started_at": _now_iso(mtime), "finished_at": _now_iso(mtime),
            "finished_ts": mtime, "duration_sec": None,
            "flash_file": fname, "flash_size": size,
            "app_file": app_file if app_file in out_files else "",
            "log_file": log_file, "config_file": "", "backfilled": True,
        })
    entries.sort(key=lambda e: e["finished_ts"], reverse=True)
    return entries


def load_history():
    global _build_history
    with history_lock:
        data = None
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:  # noqa: BLE001
                data = None
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            _build_history = data["entries"]  # định dạng mới: [] = chủ ý xóa hết
        elif isinstance(data, list) and data:
            _build_history = data  # định dạng cũ không rỗng: giữ nguyên
        else:
            # Chưa có file / file hỏng / list rỗng định dạng cũ: khôi phục từ
            # các file flash còn trong output/ thay vì mất sạch lịch sử.
            _build_history = _backfill_history()
            try:
                _save_history_locked()
            except OSError:
                pass


def record_history(entry):
    with history_lock:
        _build_history.insert(0, entry)
        del _build_history[MAX_HISTORY:]
        try:
            _save_history_locked()
        except OSError:
            pass


def get_history():
    with history_lock:
        out = []
        for e in _build_history:
            c = dict(e)
            c.setdefault("kind", "espidf")
            c.setdefault("fqbn", "")
            for key, fk in (("flash_exists", "flash_file"),
                            ("app_exists", "app_file"),
                            ("log_exists", "log_file")):
                fn = os.path.basename(c.get(fk) or "")
                c[key] = bool(fn) and os.path.isfile(os.path.join(OUTPUT_DIR, fn))
            out.append(c)
        return out


def delete_history(hid):
    global _build_history
    with history_lock:
        before = len(_build_history)
        _build_history = [e for e in _build_history if e.get("id") != hid]
        if len(_build_history) == before:
            return False
        try:
            _save_history_locked()
        except OSError:
            pass
        return True


def clear_history():
    global _build_history
    with history_lock:
        _build_history = []
        try:
            _save_history_locked()
        except OSError:
            pass


def delete_source_tree(tree):
    """Xóa một cây source trong SOURCE_DIR. Trả (ok, error, http_code).

    Chỉ xóa thư mục con trực tiếp của SOURCE_DIR: chặn tên chứa '/', '..',
    tên ẩn (gồm thư mục staging khi upload), và cây đang build dở.
    File output (flash/app/log đã build) không bị đụng tới."""
    if not tree or "/" in tree or "\\" in tree or tree in (".", "..") \
            or tree.startswith("."):
        return False, "Tên cây source không hợp lệ.", 400
    with state_lock:
        running = state.get("status") == "running" and state.get("tree") == tree
    if running:
        return False, "Cây này đang được build, đợi build xong rồi hãy xóa.", 409
    target = _safe_join(SOURCE_DIR, tree)
    if not target or target == os.path.abspath(SOURCE_DIR):
        return False, "Tên cây source không hợp lệ.", 400
    if os.path.islink(target):
        os.unlink(target)
        return True, "", 200
    if not os.path.isdir(target):
        return False, "Không thấy cây source: " + tree, 404
    shutil.rmtree(target)
    return True, "", 200


load_history()


# ---------------------------------------------------------------- cây source
def _safe_join(base, name):
    """Đường dẫn tuyệt đối của name trong base, hoặc None nếu thoát ra ngoài."""
    base_abs = os.path.abspath(base)
    target = os.path.abspath(os.path.join(base_abs, name))
    if target != base_abs and not target.startswith(base_abs + os.sep):
        return None
    return target


def _valid_rel_path(value):
    """Chuỗi đường dẫn tương đối an toàn trong cây source, hoặc None."""
    if not isinstance(value, str) or not value.strip():
        return None
    rel = value.strip().replace("\\", "/")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _parse_target_file(path):
    """CONFIG_IDF_TARGET trong một file sdkconfig bất kỳ, hoặc None."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r'CONFIG_IDF_TARGET="([^"]+)"', line.strip())
                if m:
                    return m.group(1)
    except OSError:
        pass
    return None


def _parse_sdkconfig_target(tree_path):
    return _parse_target_file(os.path.join(tree_path, "sdkconfig"))


def _board_configs(tree_path):
    """Các cấu hình board có sẵn trong source: configs/sdkconfig.* (GhostESP)
    và sdkconfig.<target> ở thư mục gốc. Mỗi mục kèm target đọc từ file."""
    out = []
    candidates = []
    configs_dir = os.path.join(tree_path, "configs")
    if os.path.isdir(configs_dir):
        for name in sorted(os.listdir(configs_dir)):
            if name.startswith("sdkconfig.") and \
                    os.path.isfile(os.path.join(configs_dir, name)):
                candidates.append("configs/" + name)
    try:
        root_names = sorted(os.listdir(tree_path))
    except OSError:
        root_names = []
    for name in root_names:
        if re.fullmatch(r"sdkconfig\.(?!defaults$|ci$).+", name) and \
                os.path.isfile(os.path.join(tree_path, name)):
            candidates.append(name)
    for rel in candidates:
        board = os.path.basename(rel)[len("sdkconfig."):]
        out.append({
            "path": rel,
            "board": board,
            "target": _parse_target_file(os.path.join(tree_path, rel)),
        })
    return out


def find_arduino_sketch(tree_path):
    """Tìm sketch Arduino trong cây: ưu tiên thư mục trùng tên file .ino
    (đúng chuẩn Arduino), tối đa sâu 2 cấp. Trả dict dir/file/name hoặc None."""
    exact, any_ino = [], []
    skip = {".git", "build", "ard-build-out", "__pycache__"}
    for root, dirs, files in os.walk(tree_path):
        rel = os.path.relpath(root, tree_path)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > 2:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
        for fn in files:
            if fn.endswith(".ino"):
                item = (os.path.join(root, fn), depth)
                any_ino.append(item)
                if os.path.basename(root) == fn[: -len(".ino")]:
                    exact.append(item)
    pool = exact or any_ino
    if not pool:
        return None
    pool.sort(key=lambda x: (x[1], x[0]))
    fpath = pool[0][0]
    sdir = os.path.dirname(fpath)
    return {
        "dir": os.path.relpath(sdir, tree_path),
        "file": os.path.relpath(fpath, tree_path),
        "name": os.path.basename(sdir) if os.path.basename(sdir) else os.path.basename(fpath)[: -len(".ino")],
        "stem": os.path.basename(fpath)[: -len(".ino")],
    }


_ARDUINO_FQBNS = None


def arduino_fqbn_list():
    """Danh sách board esp32:* đọc từ boards.txt của core đã cài (mới nhất),
    dự phòng bằng vài board phổ biến nếu không đọc được."""
    global _ARDUINO_FQBNS
    if _ARDUINO_FQBNS is not None:
        return _ARDUINO_FQBNS
    out, seen = [], set()
    files = sorted(glob.glob(os.path.expanduser(
        "~/.arduino15/packages/esp32/hardware/esp32/*/boards.txt")))
    if files:
        try:
            with open(files[-1], encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.match(r"^([A-Za-z0-9_\-]+)\.name=(.+)$", line.strip())
                    if m and m.group(1) not in seen:
                        seen.add(m.group(1))
                        out.append({"fqbn": "esp32:esp32:" + m.group(1),
                                    "label": m.group(2).strip(),
                                    "board": m.group(1)})
        except OSError:
            out = []
    if not out:
        out = [
            {"fqbn": "esp32:esp32:esp32doit-devkit-v1", "label": "ESP32 Dev Module", "board": "esp32doit-devkit-v1"},
            {"fqbn": "esp32:esp32:nodemcu-32s", "label": "NodeMCU-32S", "board": "nodemcu-32s"},
            {"fqbn": "esp32:esp32:esp32-s3-devkitc-1", "label": "ESP32-S3 DevKitC-1", "board": "esp32-s3-devkitc-1"},
            {"fqbn": "esp32:esp32:esp32c3dev", "label": "ESP32C3 Dev Module", "board": "esp32c3dev"},
        ]
    _ARDUINO_FQBNS = out
    return out


def default_arduino_fqbn():
    lst = arduino_fqbn_list()
    for x in lst:
        if x["board"] == "esp32doit-devkit-v1":
            return x["fqbn"]
    return lst[0]["fqbn"] if lst else "esp32:esp32:esp32doit-devkit-v1"


def _apply_sdkconfig_overrides(tree_path, overrides):
    """Áp dòng CONFIG_... vào sdkconfig + sdkconfig.defaults: bỏ dòng cũ của
    cùng khóa rồi thêm dòng mới ở cuối (tránh trùng khóa). Trả số file đã sửa."""
    if not overrides:
        return 0
    keys = set()
    for ov in overrides:
        m = re.match(r"#?\s*(CONFIG_[A-Za-z0-9_]+)", ov)
        if m:
            keys.add(m.group(1))
    changed = 0
    for fname in ("sdkconfig", "sdkconfig.defaults"):
        path = os.path.join(tree_path, fname)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        kept = []
        for ln in lines:
            hit = None
            for key in keys:
                if ln.startswith(key + "=") or ln.startswith("# " + key + " is not set"):
                    hit = key
                    break
            if not hit:
                kept.append(ln)
        kept.extend(overrides)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + "\n")
        changed += 1
    return changed


def _detect_from_tree(tree_path):
    targets, sdkconfigs = set(), []
    try:
        names = sorted(os.listdir(tree_path))
    except OSError:
        names = []
    for name in names:
        if not os.path.isfile(os.path.join(tree_path, name)):
            continue
        if name == "sdkconfig" or name.startswith("sdkconfig.defaults"):
            sdkconfigs.append(name)
            if name.startswith("sdkconfig.defaults."):
                targets.add(name[len("sdkconfig.defaults."):])
        elif re.fullmatch(r"sdkconfig\.(esp32\w*|linux)", name):
            sdkconfigs.append(name)
            targets.add(name[len("sdkconfig."):])
    return sorted(t for t in targets if t in VALID_TARGETS), sdkconfigs


def load_build_config(tree_path):
    """Đọc ghostesp-build.json (nếu có) ở gốc cây source + phát hiện ESP-IDF.

    Giá trị lỗi/không hợp lệ bị bỏ qua kèm config_error để báo lên web,
    chứ không làm hỏng cả cây source.
    """
    cfg = {
        "config_file": None, "config_error": None, "unknown_keys": [],
        "jobs": None, "clean": False, "target": None, "sdkconfig": None,
        "sdkconfig_defaults": None, "sdkconfig_overrides": [],
        "merge_bin": True, "app_bin": None, "fqbn": None,
        "name": None, "idf_version": None, "description": None,
        "kind": None, "sketch": "", "sketch_dir": "", "available_fqbns": [],
        "detected_target": _parse_sdkconfig_target(tree_path),
        "detected_targets": [], "available_sdkconfigs": [],
        "board_configs": _board_configs(tree_path),
    }
    cfg["detected_targets"], cfg["available_sdkconfigs"] = _detect_from_tree(tree_path)
    for fname in BUILD_CONFIG_FILES:
        fpath = os.path.join(tree_path, fname)
        if not os.path.isfile(fpath):
            continue
        cfg["config_file"] = fname
        try:
            with open(fpath, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:  # noqa: BLE001
            cfg["config_error"] = "%s lỗi JSON: %s" % (fname, e)
            return cfg
        if not isinstance(data, dict):
            cfg["config_error"] = "%s phải chứa một object JSON { ... }" % fname
            return cfg
        errors = []
        for key, val in data.items():
            if key not in BUILD_CONFIG_KEYS:
                cfg["unknown_keys"].append(key)
            elif key == "jobs":
                if isinstance(val, int) and not isinstance(val, bool) and 1 <= val <= 32:
                    cfg["jobs"] = val
                else:
                    errors.append("jobs phải là số nguyên 1-32")
            elif key in ("clean", "merge_bin"):
                if isinstance(val, bool):
                    cfg[key] = val
                else:
                    errors.append("%s phải là true/false" % key)
            elif key == "target":
                if isinstance(val, str) and val in VALID_TARGETS:
                    cfg["target"] = val
                else:
                    errors.append("target không hợp lệ: %r (hợp lệ: %s)"
                                  % (val, ", ".join(sorted(VALID_TARGETS))))
            elif key in ("sdkconfig", "app_bin"):
                rel = _valid_rel_path(val)
                if rel:
                    cfg[key] = rel
                else:
                    errors.append("%s phải là đường dẫn tương đối trong cây source" % key)
            elif key == "sdkconfig_defaults":
                vals = val if isinstance(val, list) else [val]
                rels = [_valid_rel_path(v) for v in vals]
                if vals and all(rels):
                    cfg[key] = rels if isinstance(val, list) else rels[0]
                else:
                    errors.append("sdkconfig_defaults phải là đường dẫn tương đối "
                                  "(hoặc danh sách các đường dẫn)")
            elif key == "sdkconfig_overrides":
                vals = val if isinstance(val, list) else [val]
                ok = all(isinstance(v, str) and re.fullmatch(
                    r"CONFIG_[A-Za-z0-9_]+=\S+|# CONFIG_[A-Za-z0-9_]+ is not set",
                    v.strip()) for v in vals)
                if vals and ok:
                    cfg[key] = [v.strip() for v in vals]
                else:
                    errors.append("sdkconfig_overrides phải là danh sách dòng "
                                  "CONFIG_...=giá_trị")
            elif key == "fqbn":
                if isinstance(val, str) and re.fullmatch(
                        r"[a-z0-9_]+:[a-z0-9_]+:[A-Za-z0-9_\-\.,=]+", val.strip()):
                    cfg[key] = val.strip()
                else:
                    errors.append("fqbn không hợp lệ (định dạng package:core:board)")
            elif key == "name":
                if isinstance(val, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", val) and ".." not in val:
                    cfg["name"] = val
                else:
                    errors.append("name chỉ được chứa chữ/số/dấu . - _")
            else:  # idf_version, description: chuỗi tự do, chỉ để ghi log
                cfg[key] = str(val) if val is not None else None
        if errors:
            cfg["config_error"] = "; ".join(errors)
        break
    return cfg


def list_trees():
    trees = []
    if not os.path.isdir(SOURCE_DIR):
        return trees
    for name in sorted(os.listdir(SOURCE_DIR)):
        if name.startswith("."):
            continue
        path = os.path.join(SOURCE_DIR, name)
        if not os.path.isdir(path):
            continue
        has_cmake = os.path.exists(os.path.join(path, "CMakeLists.txt"))
        cfg = load_build_config(path)
        has_sdk = bool(cfg["available_sdkconfigs"] or cfg["detected_target"]
                       or cfg["config_file"])
        sketch = find_arduino_sketch(path)
        if has_cmake and has_sdk:
            kind = "espidf"
        elif sketch:
            kind = "arduino"
        else:
            continue
        cfg["kind"] = kind
        cfg["sketch"] = sketch["file"] if sketch else ""
        cfg["sketch_dir"] = sketch["dir"] if sketch else ""
        cfg["available_fqbns"] = arduino_fqbn_list() if kind == "arduino" else []
        if kind == "arduino" and not cfg.get("fqbn"):
            cfg["fqbn"] = default_arduino_fqbn()
        out_name = cfg.get("name") or name
        try:
            out_files = sorted(os.listdir(OUTPUT_DIR))
        except OSError:
            out_files = []
        flash_files = [f for f in out_files if f.endswith("-flash.bin")
                       and (f.startswith(name + "-") or f.startswith(out_name + "-"))]
        app_files = [f for f in out_files if f.endswith("-app.bin")
                     and (f.startswith(name + "-") or f.startswith(out_name + "-"))]
        trees.append({
            "name": name,
            "kind": kind,
            "has_build": os.path.isdir(os.path.join(path, "build")),
            "flash_ready": bool(flash_files),
            "app_ready": bool(app_files),
            "log_ready": (name + "-build.log") in out_files,
            "flash_files": flash_files,
            "app_files": app_files,
            "config": cfg,
        })
    return trees


# ---------------------------------------------------------------- build
def run_cmd(cmd, cwd, jobs, log_path):
    """Chạy 1 lệnh bash, ghi log theo từng dòng, trả về exit code."""
    env = dict(os.environ)
    env["CMAKE_BUILD_PARALLEL_LEVEL"] = str(jobs)
    proc = subprocess.Popen(
        ["bash", "-c", cmd],
        cwd=cwd, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, errors="replace",
    )
    with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
        for line in proc.stdout:
            line = line.rstrip("\n")
            append_log(line)
            lf.write(line + "\n")
            lf.flush()
    proc.wait()
    return proc.returncode


def _arduino_cli_bin():
    p = shutil.which("arduino-cli")
    if p:
        return p
    bundled = ("/opt/arduino-ide_2.3.11_Linux_64bit/resources/app/lib/"
               "backend/resources/arduino-cli")
    return bundled if os.path.exists(bundled) else "arduino-cli"


def _find_tft_setup(tree_path):
    cand = os.path.join(tree_path, "TFT_eSPI_User_Setup.h")
    if os.path.isfile(cand):
        return cand
    skip = {".git", "build", "ard-build-out", "__pycache__"}
    for root, dirs, files in os.walk(tree_path):
        rel = os.path.relpath(root, tree_path)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > 2:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
        if "TFT_eSPI_User_Setup.h" in files:
            return os.path.join(root, "TFT_eSPI_User_Setup.h")
    return None


def _find_esptool_py():
    cands = sorted(glob.glob(os.path.expanduser(
        "~/.arduino15/packages/esp32/tools/esptool_py/*/esptool.py")))
    return cands[-1] if cands else None


def run_arduino_build(tree, jobs, clean, fqbn_override=None):
    """Build một sketch Arduino bằng arduino-cli, gộp flash cho ESP32 nếu có thể."""
    set_state(status="running", tree=tree, exit_code=None, message="Đang build...",
              downloads=[], started_at=time.strftime("%H:%M:%S"), finished_at=None)
    clear_log()
    tree_path = os.path.join(SOURCE_DIR, tree)
    log_path = os.path.join(OUTPUT_DIR, tree + "-build.log")
    if os.path.exists(log_path):
        os.remove(log_path)
    started_ts = time.time()
    hist = {"id": uuid.uuid4().hex[:12], "tree": tree, "kind": "arduino",
            "fqbn": fqbn_override or "", "sdkconfig": "", "target": "",
            "board": "", "jobs": jobs, "clean": bool(clean), "config_file": ""}
    downloaded = {"flash_file": "", "app_file": "", "log_file": tree + "-build.log"}

    def set_downloaded(dls):
        for d in dls or []:
            fn = os.path.basename(d.get("url", ""))
            if fn.endswith("-flash.bin") or fn.endswith("-flash.hex"):
                downloaded["flash_file"] = fn
            elif fn.endswith("-app.bin"):
                downloaded["app_file"] = fn
            elif fn.endswith("-build.log"):
                downloaded["log_file"] = fn

    def record(status, code, msg):
        entry = dict(hist)
        ff = downloaded.get("flash_file") or ""
        fpath = os.path.join(OUTPUT_DIR, ff) if ff else ""
        entry.update({
            "status": status, "exit_code": code, "message": msg,
            "started_at": _now_iso(started_ts), "finished_at": _now_iso(),
            "finished_ts": time.time(),
            "duration_sec": round(time.time() - started_ts),
            "flash_size": os.path.getsize(fpath) if fpath and os.path.isfile(fpath) else 0,
            "backfilled": False,
        })
        entry.update(downloaded)
        record_history(entry)

    def fail(msg, code):
        set_state(status="failed", exit_code=code, message=msg,
                  finished_at=time.strftime("%H:%M:%S"))
        append_log("=== " + msg + " ===")
        record("failed", code, msg)

    try:
        if not os.path.isdir(tree_path):
            fail("Không thấy cây source: " + tree, 1)
            return
        sketch = find_arduino_sketch(tree_path)
        if not sketch:
            fail("Không thấy file sketch .ino trong cây " + tree, 1)
            return
        cfg = load_build_config(tree_path)
        hist["config_file"] = cfg["config_file"] or ""
        if cfg["config_error"]:
            append_log("⚠️ Cấu hình trong file bị lỗi, bỏ qua phần lỗi: "
                       + cfg["config_error"])
        cli = _arduino_cli_bin()
        if not shutil.which(cli) and not os.path.exists(cli):
            fail("Không tìm thấy arduino-cli trên máy (đã cài cùng Arduino IDE).", 1)
            return
        avail = {x["fqbn"] for x in arduino_fqbn_list()}
        fqbn = fqbn_override or cfg.get("fqbn") or default_arduino_fqbn()
        if fqbn not in avail and not re.fullmatch(
                r"(esp32|arduino):[a-z0-9_]+:[A-Za-z0-9_\-\.,=]+", fqbn or ""):
            fail("FQBN không hợp lệ: %r" % fqbn, 1)
            return
        board_id = fqbn.split(":")[2].split(",")[0]
        hist["fqbn"] = fqbn
        hist["board"] = board_id
        out_name = "%s-%s" % (cfg.get("name") or tree,
                              re.sub(r"[^A-Za-z0-9_.-]+", "-", board_id).strip("-."))
        sketch_dir_abs = (tree_path if sketch["dir"] in (".", "")
                          else os.path.join(tree_path, sketch["dir"]))
        append_log("=== Arduino sketch %s — FQBN %s ===" % (sketch["file"], fqbn))
        # Thư viện phổ biến mà sketch hay cần: tự cài nếu thiếu (lệnh idempotent)
        text = ""
        try:
            for fn in sorted(os.listdir(sketch_dir_abs)):
                if fn.endswith((".ino", ".h", ".cpp", ".c")):
                    with open(os.path.join(sketch_dir_abs, fn),
                              encoding="utf-8", errors="replace") as f:
                        text += f.read() + "\n"
        except OSError:
            pass
        known_libs = {"TFT_eSPI.h": "TFT_eSPI", "TJpg_Decoder.h": "TJpg_Decoder"}
        needed = sorted({lib for hdr, lib in known_libs.items() if hdr in text})
        if needed:
            append_log("=== Cài đặt thư viện Arduino cần thiết: %s ==="
                       % ", ".join(needed))
            rc = run_cmd("%s lib install %s" % (
                shlex.quote(cli), " ".join(shlex.quote(x) for x in needed)),
                tree_path, jobs, log_path)
            if rc != 0:
                fail("Cài thư viện %s lỗi (exit %d)." % (", ".join(needed), rc), rc)
                return
        # Chép TFT_eSPI_User_Setup.h đi kèm đè vào thư viện (đúng README của sketch)
        setup_src = _find_tft_setup(tree_path)
        if setup_src:
            lib_setup = None
            for cand in (os.path.expanduser("~/Arduino/libraries/TFT_eSPI/User_Setup.h"),
                         os.path.expanduser("~/.local/share/arduino/libraries/TFT_eSPI/User_Setup.h")):
                if os.path.isdir(os.path.dirname(cand)):
                    lib_setup = cand
                    break
            if lib_setup:
                if not os.path.exists(lib_setup + ".orig"):
                    shutil.copyfile(lib_setup, lib_setup + ".orig")
                shutil.copyfile(setup_src, lib_setup)
                append_log("=== Đã áp TFT_eSPI_User_Setup.h vào thư viện TFT_eSPI "
                           "(bản gốc giữ ở User_Setup.h.orig) ===")
            else:
                append_log("⚠️ Thấy TFT_eSPI_User_Setup.h trong source nhưng chưa "
                           "cài thư viện TFT_eSPI, bỏ qua bước chép đè.")
        ard_out = os.path.join(tree_path, "ard-build-out")
        if clean:
            append_log("=== Xóa thư mục build Arduino cũ (clean build) ===")
            shutil.rmtree(ard_out, ignore_errors=True)
        os.makedirs(ard_out, exist_ok=True)
        append_log("=== Bắt đầu biên dịch Arduino... ===")
        # arduino-cli goi esptool.py bang python3 trong PATH; PATH cua service
        # co the thieu pyserial. Uu tien python cua venv ESP-IDF (da co san
        # esptool+pyserial) bang cach dua bin cua no len dau PATH.
        py_prefix = ""
        for cand in sorted(glob.glob(os.path.expanduser(
                "~/.espressif/python_env/*/bin")), reverse=True):
            if os.path.exists(os.path.join(cand, "python")) \
                    or os.path.exists(os.path.join(cand, "python3")):
                py_prefix = cand + ":"
                break
        rc = run_cmd("%s%s compile --fqbn %s --output-dir %s %s" % (
            ("export PATH=%s:$PATH; " % shlex.quote(py_prefix.rstrip(":")))
            if py_prefix else "",
            shlex.quote(cli), shlex.quote(fqbn), shlex.quote(ard_out),
            shlex.quote(sketch_dir_abs)), tree_path, jobs, log_path)
        if rc != 0:
            fail("Build Arduino lỗi (exit %d) — xem log phía trên." % rc, rc)
            return
        stem = sketch["stem"]
        app_bin = os.path.join(ard_out, stem + ".ino.bin")
        bootloader = os.path.join(ard_out, stem + ".ino.bootloader.bin")
        partitions = os.path.join(ard_out, stem + ".ino.partitions.bin")
        hex_file = os.path.join(ard_out, stem + ".ino.hex")
        downloads = []
        if os.path.isfile(app_bin):
            shutil.copyfile(app_bin, os.path.join(OUTPUT_DIR, out_name + "-app.bin"))
            downloads.append({"label": "File app (%s-app.bin)" % out_name,
                              "url": "/download/" + out_name + "-app.bin"})
            merged = False
            if fqbn.startswith("esp32:") and os.path.isfile(bootloader) \
                    and os.path.isfile(partitions):
                esp = _find_esptool_py()
                py_cands = sorted(glob.glob(os.path.expanduser(
                    "~/.espressif/python_env/*/bin/python")))
                py = py_cands[-1] if py_cands else "python3"
                if esp:
                    merged_path = os.path.join(OUTPUT_DIR, out_name + "-flash.bin")
                    rc = run_cmd(
                        "%s %s --chip esp32 merge_bin -o %s --flash_mode dio "
                        "--flash_freq 40m --flash_size 4MB 0x1000 %s 0x8000 %s "
                        "0x10000 %s" % (shlex.quote(py), shlex.quote(esp),
                                       shlex.quote(merged_path), shlex.quote(bootloader),
                                       shlex.quote(partitions), shlex.quote(app_bin)),
                        tree_path, jobs, log_path)
                    if rc == 0 and os.path.isfile(merged_path):
                        merged = True
                        downloads.insert(0, {
                            "label": "File flash gộp (%s-flash.bin)" % out_name,
                            "url": "/download/" + out_name + "-flash.bin"})
                    else:
                        append_log("⚠️ Gộp flash bằng esptool lỗi, chỉ tải file app.")
                else:
                    append_log("⚠️ Không tìm thấy esptool trong core esp32, "
                               "chỉ tải file app.")
            downloads.append({"label": "Log build (%s-build.log)" % tree,
                              "url": "/download/" + tree + "-build.log"})
            set_downloaded(downloads)
            if merged:
                msg = "Build xong! File flash gộp: %.2f MB." % (
                    os.path.getsize(os.path.join(OUTPUT_DIR, out_name + "-flash.bin"))
                    / (1024 * 1024))
            else:
                msg = "Build xong! File app (%s-app.bin)." % out_name
            record("success", 0, msg)
            set_state(status="success", exit_code=0, message=msg,
                      downloads=downloads, finished_at=time.strftime("%H:%M:%S"))
            append_log("=== XONG ===")
            return
        if os.path.isfile(hex_file):
            shutil.copyfile(hex_file, os.path.join(OUTPUT_DIR, out_name + "-flash.hex"))
            downloads = [{"label": "File flash (%s-flash.hex)" % out_name,
                          "url": "/download/" + out_name + "-flash.hex"},
                         {"label": "Log build (%s-build.log)" % tree,
                          "url": "/download/" + tree + "-build.log"}]
            msg = "Build xong! File flash (%s-flash.hex)." % out_name
            set_downloaded(downloads)
            record("success", 0, msg)
            set_state(status="success", exit_code=0, message=msg,
                      downloads=downloads, finished_at=time.strftime("%H:%M:%S"))
            append_log("=== XONG ===")
            return
        fail("Biên dịch xong nhưng không thấy file .bin/.hex đầu ra trong "
             + ard_out, 1)
    except Exception as e:  # noqa: BLE001
        fail("Lỗi ngoài dự kiến: %s" % e, 1)


def run_build(tree, jobs, clean, target_override=None, sdkconfig_override=None):
    set_state(status="running", tree=tree, exit_code=None, message="Đang build...",
              downloads=[], started_at=time.strftime("%H:%M:%S"), finished_at=None)
    clear_log()
    tree_path = os.path.join(SOURCE_DIR, tree)
    log_path = os.path.join(OUTPUT_DIR, tree + "-build.log")
    if os.path.exists(log_path):
        os.remove(log_path)

    # Ngữ cảnh để ghi lịch sử build (cập nhật dần khi biết board/target/out)
    started_ts = time.time()
    hist = {"id": uuid.uuid4().hex[:12], "tree": tree, "kind": "espidf", "fqbn": "",
            "sdkconfig": sdkconfig_override or "", "target": target_override or "",
            "board": "", "jobs": jobs, "clean": bool(clean), "config_file": ""}
    downloaded = {"flash_file": "", "app_file": "", "log_file": tree + "-build.log"}

    def set_downloaded(dls):
        for d in dls or []:
            fn = os.path.basename(d.get("url", ""))
            if fn.endswith("-flash.bin"):
                downloaded["flash_file"] = fn
            elif fn.endswith("-app.bin"):
                downloaded["app_file"] = fn
            elif fn.endswith("-build.log"):
                downloaded["log_file"] = fn

    def record(status, code, msg):
        entry = dict(hist)
        ff = downloaded.get("flash_file") or ""
        fpath = os.path.join(OUTPUT_DIR, ff) if ff else ""
        entry.update({
            "status": status, "exit_code": code, "message": msg,
            "started_at": _now_iso(started_ts), "finished_at": _now_iso(),
            "finished_ts": time.time(),
            "duration_sec": round(time.time() - started_ts),
            "flash_size": os.path.getsize(fpath) if fpath and os.path.isfile(fpath) else 0,
            "backfilled": False,
        })
        entry.update(downloaded)
        record_history(entry)

    def fail(msg, code):
        set_state(status="failed", exit_code=code, message=msg,
                  finished_at=time.strftime("%H:%M:%S"))
        append_log("=== " + msg + " ===")
        record("failed", code, msg)

    idf_src = "source %s >/dev/null 2>&1" % shlex.quote(IDF_EXPORT)
    try:
        if not os.path.isdir(tree_path):
            fail("Không thấy cây source: " + tree, 1)
            return
        if not os.path.exists(IDF_EXPORT):
            fail("Không thấy ESP-IDF: " + IDF_EXPORT +
                 " — chạy install-esp-idf.sh trước.", 1)
            return

        # --- Cấu hình bên trong file nén (ghostesp-build.json) ---
        cfg = load_build_config(tree_path)
        out_name = cfg["name"] or tree
        hist["config_file"] = cfg["config_file"] or ""
        if cfg["sdkconfig"] and not hist["sdkconfig"]:
            hist["sdkconfig"] = cfg["sdkconfig"]
        if cfg["config_error"]:
            append_log("⚠️ Cấu hình trong file bị lỗi, bỏ qua phần lỗi: "
                       + cfg["config_error"])
        if cfg["unknown_keys"]:
            append_log("⚠️ Cấu hình có khóa không rõ, bỏ qua: "
                       + ", ".join(cfg["unknown_keys"]))
        if cfg["config_file"]:
            append_log("=== Cấu hình từ %s: target=%s, jobs=%s, clean=%s, "
                       "merge_bin=%s ===" % (
                           cfg["config_file"], cfg["target"] or "(theo sdkconfig)",
                           cfg["jobs"] or jobs, cfg["clean"], cfg["merge_bin"]))
        else:
            append_log("=== Không có %s — dùng sdkconfig sẵn có trong source ==="
                       % BUILD_CONFIG_FILES[0])
        if cfg["idf_version"]:
            append_log("=== Cấu hình ghi chú ESP-IDF %s (máy đang dùng 6.1) ==="
                       % cfg["idf_version"])

        # --- sdkconfig chỉ định trong cấu hình / trên web (kể cả board configs/) ---
        # Xác định target mong muốn TRƯỚC khi copy đè: web chọn > manifest >
        # target đọc ngay trong file sdkconfig được chọn. Nhờ vậy chọn board
        # khác chip sẽ chạy set-target (đúng cách build.py của GhostESP làm).
        sdk_rel = _valid_rel_path(sdkconfig_override) if sdkconfig_override else cfg["sdkconfig"]
        sdk_src = _safe_join(tree_path, sdk_rel) if sdk_rel else None
        target = ((_valid_rel_path(target_override) if target_override else None)
                  or cfg["target"]
                  or (_parse_target_file(sdk_src)
                      if sdk_src and os.path.isfile(sdk_src) else None))
        current = _parse_sdkconfig_target(tree_path)  # target trước khi copy đè
        hist["target"] = target or hist["target"]
        hist["sdkconfig"] = sdk_rel or hist["sdkconfig"]
        if sdk_rel:
            if not sdk_src or not os.path.isfile(sdk_src):
                fail("Cấu hình chỉ định sdkconfig '%s' nhưng không thấy file đó "
                     "trong cây source." % sdk_rel, 1)
                return
            # Copy cả vào sdkconfig lẫn sdkconfig.defaults như build.py của
            # GhostESP: defaults cũ của board trước không được rò sang build này.
            for dst_name in ("sdkconfig", "sdkconfig.defaults"):
                dst = os.path.join(tree_path, dst_name)
                if os.path.abspath(sdk_src) != os.path.abspath(dst):
                    if os.path.exists(dst):
                        shutil.copyfile(dst, dst + ".pre-ghostesp.bak")
                    shutil.copyfile(sdk_src, dst)
            append_log("=== Dùng cấu hình %s (copy vào sdkconfig + "
                       "sdkconfig.defaults; bản cũ giữ ở *.pre-ghostesp.bak) ==="
                       % sdk_rel)
            # Đặt tên output theo board để các board không ghi đè file của nhau
            board_label = os.path.basename(sdk_rel)
            if board_label.startswith("sdkconfig."):
                board_label = board_label[len("sdkconfig."):]
            board_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", board_label).strip("-.")
            hist["board"] = board_label
            if board_label and board_label not in out_name:
                out_name = "%s-%s" % (out_name, board_label)

        # --- Overrides trong cấu hình (vd CONFIG_LV_USE_BAR=y cho board cũ) ---
        if cfg["sdkconfig_overrides"]:
            n = _apply_sdkconfig_overrides(tree_path, cfg["sdkconfig_overrides"])
            append_log("=== Áp dụng sdkconfig_overrides vào %d file: %s ==="
                       % (n, ", ".join(cfg["sdkconfig_overrides"])))

        if clean:
            append_log("=== Xóa thư mục build cũ (clean build) ===")
            shutil.rmtree(os.path.join(tree_path, "build"), ignore_errors=True)

        # --- Target lệch với sdkconfig trước khi copy thì set-target ---
        # (set-target chạy sau khi đã copy defaults nên sdkconfig sinh ra
        #  sẽ theo đúng cấu hình board đã chọn.)
        if target:
            if target not in VALID_TARGETS:
                fail("Target không hợp lệ: %r" % target, 1)
                return
            if current == target:
                append_log("=== Target đã là %s, không cần set-target ===" % target)
            else:
                append_log("=== Đặt target %s (hiện tại: %s) ==="
                           % (target, current or "chưa có sdkconfig"))
                rc = run_cmd("%s; idf.py set-target %s" % (idf_src, shlex.quote(target)),
                             tree_path, jobs, log_path)
                if rc != 0:
                    fail("set-target %s lỗi (exit %d)." % (target, rc), rc)
                    return

        # --- sdkconfig_defaults truyền qua -D cho idf.py ---
        extra = ""
        defs = cfg["sdkconfig_defaults"]
        if defs:
            def_list = defs if isinstance(defs, list) else [defs]
            abs_defs = []
            for rel in def_list:
                p = _safe_join(tree_path, rel)
                if not p or not os.path.isfile(p):
                    fail("Cấu hình chỉ định sdkconfig_defaults '%s' nhưng không "
                         "thấy file đó trong cây source." % rel, 1)
                    return
                abs_defs.append(p)
            extra = " -DSDKCONFIG_DEFAULTS=" + shlex.quote(";".join(abs_defs))
            append_log("=== sdkconfig_defaults: %s ===" % ", ".join(def_list))

        append_log("=== Build %s — %d core ===" % (tree, jobs))
        rc = run_cmd("%s; idf.py%s build" % (idf_src, extra),
                     tree_path, jobs, log_path)
        if rc != 0:
            fail("Build lỗi (exit %d) — xem log phía trên." % rc, rc)
            return

        downloads = []
        app_rel = cfg["app_bin"] or "build/Ghost_ESP_IDF.bin"
        app_bin = _safe_join(tree_path, app_rel)
        if app_bin and os.path.exists(app_bin):
            shutil.copyfile(app_bin, os.path.join(OUTPUT_DIR, out_name + "-app.bin"))
            downloads.append({"label": "File app (%s-app.bin)" % out_name,
                              "url": "/download/" + out_name + "-app.bin"})
        elif cfg["app_bin"]:
            append_log("⚠️ Cấu hình chỉ định app_bin '%s' nhưng không thấy sau "
                       "build, chỉ tải log/flash." % cfg["app_bin"])
        downloads.append({"label": "Log build (%s-build.log)" % tree,
                          "url": "/download/" + tree + "-build.log"})

        if cfg["merge_bin"] is False:
            append_log("=== Bỏ qua gộp flash (merge_bin=false trong cấu hình) ===")
            set_downloaded(downloads)
            record("success", 0, "Build xong (không gộp flash theo cấu hình)!")
            set_state(status="success", exit_code=0,
                      message="Build xong (không gộp flash theo cấu hình)!",
                      downloads=downloads, finished_at=time.strftime("%H:%M:%S"))
            append_log("=== XONG (không có file flash gộp) ===")
            return

        # Gộp file flash. Lưu ý: idf.py merge-bin không ghi đè file cũ
        # đáng tin cậy, nên xóa merged-binary.bin cũ trước.
        append_log("=== Gộp file flash (merge-bin) ===")
        rc = run_cmd("%s; rm -f build/merged-binary.bin; idf.py merge-bin" % idf_src,
                     tree_path, jobs, log_path)
        if rc != 0:
            fail("Gộp file flash lỗi (exit %d)." % rc, rc)
            return

        merged = os.path.join(tree_path, "build", "merged-binary.bin")
        if not os.path.exists(merged):
            fail("Không thấy build/merged-binary.bin sau khi merge.", 1)
            return
        out_flash = os.path.join(OUTPUT_DIR, out_name + "-flash.bin")
        shutil.copyfile(merged, out_flash)
        downloads.insert(0, {"label": "File flash gộp (%s-flash.bin)" % out_name,
                             "url": "/download/" + out_name + "-flash.bin"})

        size_mb = os.path.getsize(out_flash) / (1024 * 1024)
        set_downloaded(downloads)
        record("success", 0, "Build xong! File flash gộp: %.2f MB." % size_mb)
        set_state(status="success", exit_code=0,
                  message="Build xong! File flash gộp: %.2f MB." % size_mb,
                  downloads=downloads, finished_at=time.strftime("%H:%M:%S"))
        append_log("=== XONG — file flash: %s (%.2f MB) ===" % (out_flash, size_mb))
    except Exception as e:  # noqa: BLE001
        fail("Lỗi ngoài dự kiến: %s" % e, 1)


# ---------------------------------------------------------------- upload
def parse_multipart(body, boundary):
    """Trả về (filename, data) của part file đầu tiên, hoặc (None, None)."""
    parts = body.split(b"--" + boundary)
    for part in parts:
        if b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        m = re.search(rb'filename="([^"]+)"', head)
        if m:
            return m.group(1).decode("utf-8", "replace"), data
    return None, None


def detect_archive_format(filename):
    """Định dạng theo đuôi file: zip / 7z / tar / tar.gz / tar.xz / tar.bz2 / tar.zst."""
    f = filename.lower()
    for suf, fmt in ((".tar.gz", "tar.gz"), (".tgz", "tar.gz"),
                     (".tar.xz", "tar.xz"), (".txz", "tar.xz"),
                     (".tar.bz2", "tar.bz2"), (".tbz2", "tar.bz2"),
                     (".tar.zst", "tar.zst"), (".tar.zstd", "tar.zst"),
                     (".tar", "tar"), (".zip", "zip"), (".7z", "7z")):
        if f.endswith(suf):
            return fmt
    return None


def archive_stem(filename):
    """Tên thư mục gợi ý từ tên file nén, đã lọc ký tự nguy hiểm."""
    f = os.path.basename(filename.replace("\\", "/"))
    low = f.lower()
    for suf in ARCHIVE_FORMATS:
        if low.endswith(suf):
            f = f[: -len(suf)]
            break
    f = re.sub(r"[^A-Za-z0-9_.-]+", "-", f).strip("-.")
    return f or "source"


def _validate_member_name(name):
    """Tên entry trong file nén -> đường dẫn tương đối POSIX an toàn.

    Chặn đường dẫn tuyệt đối và '..' (zip/tar slip ra ngoài thư mục đích).
    """
    n = name.replace("\\", "/").strip()
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n):
        raise ValueError("File nén chứa đường dẫn tuyệt đối: %s" % name)
    parts = [p for p in n.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("File nén chứa đường dẫn '..' nguy hiểm: %s" % name)
    return "/".join(parts)


def _check_link_inside(staging, member_rel, linkname):
    """Chỉ cho phép symlink trỏ vào trong thư mục staging."""
    base = os.path.dirname(os.path.join(staging, member_rel))
    target = os.path.abspath(os.path.join(base, linkname.replace("\\", "/")))
    root = os.path.abspath(staging)
    if target != root and not target.startswith(root + os.sep):
        raise ValueError("File nén chứa link trỏ ra ngoài thư mục: %s -> %s"
                         % (member_rel, linkname))


def _extract_zip(path, staging):
    total = 0
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        for info in infos:  # kiểm tra trước, chưa ghi gì cả
            _validate_member_name(info.filename)
            total += info.file_size
            if total > MAX_EXTRACTED_BYTES:
                raise ValueError("File nén giải nén quá lớn (>5 GB).")
        for info in infos:
            rel = _validate_member_name(info.filename)
            if not rel:
                continue
            dest = _safe_join(staging, rel)
            if dest is None:
                raise ValueError("Đường dẫn nguy hiểm trong file zip: %s" % info.filename)
            mode = (info.external_attr >> 16) & 0xFFFF
            if info.is_dir():
                os.makedirs(dest, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if stat.S_ISLNK(mode):  # symlink lưu nội dung là đường dẫn đích
                linkname = zf.read(info).decode("utf-8", "replace")
                _check_link_inside(staging, rel, linkname)
                if os.path.lexists(dest):
                    os.remove(dest)
                os.symlink(linkname, dest)
                continue
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            if mode & 0o777:
                os.chmod(dest, mode & 0o777)


def _extract_tar_stdlib(path, staging):
    total = 0
    with tarfile.open(path, "r:*") as tf:
        members = tf.getmembers()
        for m in members:  # kiểm tra trước, chưa ghi gì cả
            _validate_member_name(m.name)
            if m.ischr() or m.isblk() or m.isfifo():
                raise ValueError("File nén chứa thiết bị/FIFO nguy hiểm: %s" % m.name)
            total += m.size
            if total > MAX_EXTRACTED_BYTES:
                raise ValueError("File nén giải nén quá lớn (>5 GB).")
        for m in members:
            rel = _validate_member_name(m.name)
            if not rel:
                continue
            dest = _safe_join(staging, rel)
            if dest is None:
                raise ValueError("Đường dẫn nguy hiểm trong file tar: %s" % m.name)
            if m.isdir():
                os.makedirs(dest, exist_ok=True)
            elif m.issym() or m.islnk():
                _check_link_inside(staging, rel, m.linkname)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.lexists(dest):
                    os.remove(dest)
                if m.issym():
                    os.symlink(m.linkname, dest)
                else:  # hard link: copy nội dung từ file đích trong staging
                    src = _safe_join(staging, _validate_member_name(m.linkname))
                    if src and os.path.isfile(src):
                        shutil.copyfile(src, dest)
            elif m.isfile():
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                srcf = tf.extractfile(m)
                if srcf is None:
                    continue
                with srcf, open(dest, "wb") as out:
                    shutil.copyfileobj(srcf, out, 1024 * 1024)
                if m.mode & 0o777:
                    os.chmod(dest, m.mode & 0o777)


def _list_and_validate_with(cmd_list, cmd_extract, staging, path, label):
    """Định dạng cần lệnh hệ thống (7z / tar.zst): liệt kê + chặn tên nguy
    hiểm trước, rồi mới cho lệnh giải nén vào staging."""
    r = subprocess.run(cmd_list(path), capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise ValueError("Không đọc được file %s: %s" % (label, (r.stderr or r.stdout)[:200]))
    if "7z" in label:
        names = [ln[6:].strip() for ln in r.stdout.splitlines()
                 if ln.startswith("Path = ")]
        names = names[1:] if names else []  # block đầu là thuộc tính của archive
    else:
        names = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    if not names:
        raise ValueError("File %s rỗng hoặc không có file nào bên trong." % label)
    for n in names:
        _validate_member_name(n)
    r = subprocess.run(cmd_extract(path, staging), capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise ValueError("Giải nén %s lỗi: %s" % (label, (r.stderr or r.stdout)[:300]))


def _extract_external(path, staging, fmt):
    if fmt == "7z":
        exe = shutil.which("7z") or shutil.which("7za") or shutil.which("7zr")
        if not exe:
            raise ValueError("Máy chưa có 7z để mở file .7z — cài bằng: "
                             "sudo apt install p7zip-full")
        _list_and_validate_with(
            lambda p: [exe, "l", "-ba", "-slt", p],
            lambda p, d: [exe, "x", "-y", "-o" + d, p],
            staging, path, "7z")
    elif fmt == "tar.zst":
        tar_exe, zstd_exe = shutil.which("tar"), shutil.which("zstd")
        if not tar_exe or not zstd_exe:
            raise ValueError("Máy chưa có tar/zstd để mở file .tar.zst — cài "
                             "bằng: sudo apt install zstd")
        _list_and_validate_with(
            lambda p: [tar_exe, "--zstd", "-tf", p],
            lambda p, d: [tar_exe, "--zstd", "-xf", p, "-C", d],
            staging, path, "tar.zst")
    else:
        raise ValueError("Định dạng chưa hỗ trợ: " + fmt)


def extract_archive(save_path, filename, fmt):
    """Giải nén vào thư mục tạm trong SOURCE_DIR rồi chuyển thành cây source.

    - File nén có 1 thư mục gốc -> lấy tên thư mục đó làm tên cây.
    - File ở trực tiếp gốc archive -> đặt tên cây theo tên file nén.
    Cây trùng tên được thay thế (retorna overwritten=True).
    """
    staging = tempfile.mkdtemp(prefix=".staging-", dir=SOURCE_DIR)
    try:
        if fmt == "zip":
            _extract_zip(save_path, staging)
        elif fmt == "tar.gz" or fmt == "tar.xz" or fmt == "tar.bz2" or fmt == "tar":
            try:
                _extract_tar_stdlib(save_path, staging)
            except tarfile.TarError as e:
                raise ValueError("File tar không đọc được hoặc sai định dạng: %s" % e)
        else:
            _extract_external(save_path, staging, fmt)

        entries = sorted(os.listdir(staging))
        if not entries:
            raise ValueError("File nén không chứa file nào.")
        overwritten = False
        if len(entries) == 1 and os.path.isdir(os.path.join(staging, entries[0])) \
                and not os.path.islink(os.path.join(staging, entries[0])):
            tree = entries[0]
            if tree in (".", "..") or "/" in tree:
                raise ValueError("Tên thư mục gốc trong file nén không hợp lệ: %s" % tree)
            dest = os.path.join(SOURCE_DIR, tree)
            if os.path.exists(dest):
                shutil.rmtree(dest)
                overwritten = True
            shutil.move(os.path.join(staging, tree), dest)
        else:
            tree = archive_stem(filename)
            dest = os.path.join(SOURCE_DIR, tree)
            if os.path.exists(dest):
                shutil.rmtree(dest)
                overwritten = True
            os.makedirs(dest)
            for entry in entries:
                shutil.move(os.path.join(staging, entry), os.path.join(dest, entry))
        return tree, overwritten
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def handle_upload(body, content_type):
    m = re.search(r"boundary=([^;]+)", content_type or "")
    if not m:
        return {"ok": False, "error": "Không đọc được boundary của form upload."}
    boundary = m.group(1).strip().strip('"').encode()
    filename, data = parse_multipart(body, boundary)
    if not filename or data is None:
        return {"ok": False, "error": "Không thấy file trong form upload."}
    filename = os.path.basename(filename.replace("\\", "/"))
    fmt = detect_archive_format(filename)
    if not fmt:
        return {"ok": False,
                "error": "Định dạng chưa hỗ trợ. Chỉ nhận: .zip, .tar, .tar.gz, "
                         ".tgz, .tar.xz, .txz, .tar.bz2, .tbz2, .tar.zst, .7z."}
    if len(data) == 0:
        return {"ok": False, "error": "File rỗng."}
    if len(data) > MAX_UPLOAD_BYTES:
        return {"ok": False, "error": "File quá lớn (>600 MB)."}
    save_path = os.path.join(UPLOAD_DIR, filename)
    with open(save_path, "wb") as f:
        f.write(data)
    try:
        tree, overwritten = extract_archive(save_path, filename, fmt)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:500], "format": fmt}
    cfg = load_build_config(os.path.join(SOURCE_DIR, tree))
    return {"ok": True, "tree": tree, "file": filename, "format": fmt,
            "overwritten": overwritten, "config": cfg,
            "size_mb": round(len(data) / (1024 * 1024), 2)}


# ---------------------------------------------------------------- HTTP
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GhostESP Web Build</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 16px;
         background: #111827; color: #f3f4f6; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .sub { color: #9ca3af; font-size: 13px; margin-bottom: 16px; }
  .card { background: #1f2937; border: 1px solid #374151; border-radius: 12px;
          padding: 14px; margin-bottom: 12px; }
  label { display: block; font-size: 13px; color: #d1d5db; margin: 10px 0 4px; }
  select, input[type=number], input[type=file] {
    width: 100%; padding: 10px; border-radius: 8px; border: 1px solid #4b5563;
    background: #111827; color: #f3f4f6; font-size: 15px; }
  .row { display: flex; gap: 10px; align-items: end; }
  .row > div { flex: 1; }
  button { width: 100%; padding: 12px; margin-top: 14px; border: 0; border-radius: 10px;
           font-size: 16px; font-weight: 700; cursor: pointer; }
  #buildBtn { background: #2563eb; color: #fff; }
  #buildBtn:disabled { background: #374151; color: #9ca3af; cursor: default; }
  #uploadBtn { background: #059669; color: #fff; }
  #status { font-weight: 700; padding: 10px; border-radius: 8px; margin-top: 10px;
            background: #111827; border: 1px solid #374151; }
  #status.running { color: #fbbf24; }
  #status.success { color: #34d399; }
  #status.failed { color: #f87171; }
  #log { background: #000; color: #a7f3d0; font-family: monospace; font-size: 12px;
         white-space: pre-wrap; word-break: break-all; height: 320px; overflow-y: auto;
         padding: 10px; border-radius: 8px; margin-top: 10px; }
  a.dl { display: block; background: #065f46; color: #d1fae5; text-decoration: none;
         padding: 12px; border-radius: 10px; margin-top: 8px; font-weight: 600; }
  .hist-item { background: #111827; border: 1px solid #374151; border-radius: 10px;
               padding: 10px 12px; margin-top: 10px; }
  .hist-title { font-weight: 700; }
  .hist-title.ok { color: #34d399; }
  .hist-title.bad { color: #f87171; }
  .hist-meta { color: #9ca3af; font-size: 12px; margin-top: 4px; word-break: break-all; }
  .hist-item a { color: #60a5fa; margin-right: 12px; }
  .hbtn { width: auto; padding: 6px 12px; margin: 8px 8px 0 0; font-size: 13px;
          background: #374151; color: #f3f4f6; }
  .hbtn.danger { background: #7f1d1d; }
  .hbtn:disabled { opacity: .5; cursor: default; }
  .hint { font-size: 12px; color: #9ca3af; margin-top: 8px; line-height: 1.5; }
  .check { font-size: 14px; margin-top: 12px; }
</style>
</head>
<body>
<h1>GhostESP Web Build</h1>
<div class="sub">Build GhostESP trên máy Ubuntu này, tải file flash gộp về điện thoại.</div>

<div class="card">
  <label for="tree">Cây source</label>
  <div class="row">
    <div><select id="tree"></select></div>
    <div style="flex:0 0 118px;display:flex;gap:6px">
      <button id="refreshBtn" style="margin-top:0;background:#374151;color:#fff;flex:0 0 40px" title="Làm mới danh sách cây">↻</button>
      <button id="deleteTreeBtn" style="margin-top:0;background:#7f1d1d;color:#fff;flex:1" title="Xóa cây source đang chọn khỏi máy">🗑️</button>
    </div>
  </div>
  <div class="row">
    <div>
      <label for="jobs">Số core build</label>
      <input type="number" id="jobs" value="8" min="1" max="32">
    </div>
    <div>
      <label>&nbsp;</label>
      <label class="check"><input type="checkbox" id="clean"> Clean build (xóa build cũ)</label>
    </div>
  </div>
  <div id="espidfOpts" style="margin-top:10px">
    <label for="target">Target (mặc định theo cấu hình trong file)</label>
    <select id="target"><option value="">Theo cấu hình trong file / sdkconfig</option></select>
    <label for="boardcfg" style="margin-top:8px">Cấu hình board trong source (configs/…, vd CYD2USB)</label>
    <select id="boardcfg"><option value="">Dùng sdkconfig hiện tại của cây</option></select>
  </div>
  <div id="arduinoOpts" style="margin-top:10px;display:none">
    <label for="fqbnSel">Board Arduino (FQBN)</label>
    <select id="fqbnSel"></select>
  </div>
  <div style="margin-top:10px">
    <div class="hint" id="configInfo">Chưa chọn cây source.</div>
  </div>
  <button id="buildBtn">Build</button>
  <div id="status">Chưa build.</div>
  <div id="downloads"></div>
  <div>
    <span class="hint">Log build trực tiếp:</span>
    <button id="clearLogBtn" class="hbtn">🧹 Xóa log</button>
  </div>
  <div id="log"></div>
</div>

<div class="card">
  <label for="file">Tải source lên (.zip, .tar.gz, .tar.xz, .tar.bz2, .tar.zst, .7z…)</label>
  <input type="file" id="file" accept=".zip,.tar,.tar.gz,.tgz,.tar.xz,.txz,.tar.bz2,.tbz2,.tar.zst,.7z">
  <button id="uploadBtn">Tải lên &amp; giải nén</button>
  <div class="hint" id="uploadMsg"></div>
  <div class="hint">Đặt file <code>ghostesp-build.json</code> ở thư mục gốc trong file nén
  thì web sẽ tự build theo cấu hình đó (target, số core, sdkconfig…). Không có file
  cấu hình thì build theo sdkconfig sẵn có trong source.</div>
</div>

<div class="card">
  <label>Lịch sử build</label>
  <div>
    <button id="histRefreshBtn" class="hbtn">↻ Làm mới</button>
    <button id="histClearBtn" class="hbtn danger">Xóa hết lịch sử</button>
  </div>
  <div id="historyList"><div class="hint">Đang tải lịch sử…</div></div>
</div>

<div class="card">
  <div class="hint">
    <b>Nạp file flash gộp:</b><br>
    <code>python3 -m esptool --chip esp32 -b 460800 write-flash 0x0 &lt;tên&gt;-flash.bin</code><br>
    (cần esptool: <code>pip install esptool</code>)<br><br>
    <b>Lưu ý:</b> trang này không có đăng nhập — chỉ mở trong mạng nhà / Tailscale,
    đừng mở port ra internet.
  </div>
</div>

<script>
let logOffset = 0, polling = null;
let treesData = [];

async function fetchJson(url, opts) {
  opts = opts || {};
  opts.credentials = 'same-origin';
  const r = await fetch(url, opts);
  const text = await r.text();
  try {
    return JSON.parse(text);
  } catch (e) {
    if (text.includes('sprites.dev/auth') || (r.url || '').includes('sprites.dev/auth'))
      throw new Error('Server chuyển về trang đăng nhập Sprite — hãy mở lại link '
                      + 'web build bằng trình duyệt, đăng nhập xong rồi thử lại.');
    throw new Error('Server trả về dữ liệu không hợp lệ (HTTP ' + r.status + '). '
                    + 'Có thể web vừa khởi động lại, thử lại sau vài giây.');
  }
}

function showExistingDownloads(t) {
  const links = [];
  (t.flash_files && t.flash_files.length ? t.flash_files : []).forEach(f =>
    links.push({label: 'File flash gộp (' + f + ')', url: '/download/' + f}));
  (t.app_files && t.app_files.length ? t.app_files : []).forEach(f =>
    links.push({label: 'File app (' + f + ')', url: '/download/' + f}));
  if (t.log_ready) links.push({label: 'Log build (' + t.name + '-build.log)',
                               url: '/download/' + t.name + '-build.log'});
  if (links.length) {
    showDownloads(links);
    setStatus('Đã có file từ lần build trước (tải ở dưới) — hoặc bấm Build để build lại.', '');
  } else {
    document.getElementById('downloads').innerHTML = '';
  }
}

function applyTreeConfig(treeName) {
  const info = document.getElementById('configInfo');
  const tsel = document.getElementById('target');
  const bsel = document.getElementById('boardcfg');
  const t = treesData.find(x => x.name === treeName);
  tsel.innerHTML = '';
  const defOpt = document.createElement('option');
  defOpt.value = ''; defOpt.textContent = 'Theo cấu hình trong file / sdkconfig';
  tsel.appendChild(defOpt);
  bsel.innerHTML = '';
  const bDef = document.createElement('option');
  bDef.value = ''; bDef.textContent = 'Dùng sdkconfig hiện tại của cây';
  bsel.appendChild(bDef);
  if (!t || !t.config) {
    document.getElementById('espidfOpts').style.display = '';
    document.getElementById('arduinoOpts').style.display = 'none';
    info.textContent = t ? '' : 'Chưa có cây source nào — tải file nén lên trước.';
    return;
  }
  const cfg = t.config;
  // Cây Arduino: hiện ô chọn FQBN, ẩn ô target/board ESP-IDF (và ngược lại)
  const isArduino = (t.kind === 'arduino') || cfg.kind === 'arduino';
  document.getElementById('espidfOpts').style.display = isArduino ? 'none' : '';
  document.getElementById('arduinoOpts').style.display = isArduino ? '' : 'none';
  if (isArduino) {
    const fsel = document.getElementById('fqbnSel');
    fsel.innerHTML = '';
    (cfg.available_fqbns || []).forEach(b => {
      const o = document.createElement('option');
      o.value = b.fqbn; o.textContent = b.label + ' (' + b.fqbn + ')';
      fsel.appendChild(o);
    });
    if (cfg.fqbn) {
      if (![...fsel.options].some(o => o.value === cfg.fqbn)) {
        const o = document.createElement('option');
        o.value = cfg.fqbn; o.textContent = cfg.fqbn; fsel.appendChild(o);
      }
      fsel.value = cfg.fqbn;
    }
  }
  // Tự điền form theo cấu hình trong file; người dùng vẫn sửa tay được.
  if (cfg.jobs) document.getElementById('jobs').value = cfg.jobs;
  if (typeof cfg.clean === 'boolean') document.getElementById('clean').checked = cfg.clean;
  const targets = [...new Set([cfg.target, cfg.detected_target,
                               ...(cfg.detected_targets || []),
                               ...((cfg.board_configs || []).map(b => b.target))].filter(Boolean))];
  targets.forEach(x => {
    const o = document.createElement('option');
    o.value = x; o.textContent = x + (x === cfg.target ? ' (theo cấu hình trong file)' : '');
    tsel.appendChild(o);
  });
  if (cfg.target) tsel.value = cfg.target;
  (cfg.board_configs || []).forEach(b => {
    const o = document.createElement('option');
    o.value = b.path;
    o.textContent = b.board + '  →  ' + b.path + (b.target ? ' (' + b.target + ')' : '');
    bsel.appendChild(o);
  });
  if (cfg.sdkconfig && (cfg.board_configs || []).some(b => b.path === cfg.sdkconfig))
    bsel.value = cfg.sdkconfig;
  const parts = [];
  if (isArduino) {
    parts.push('Sketch Arduino: ' + (cfg.sketch || ''));
    if (cfg.fqbn) parts.push('FQBN: ' + cfg.fqbn);
    if (cfg.jobs) parts.push('số core: ' + cfg.jobs);
    if (cfg.config_error) parts.push('⚠️ ' + cfg.config_error);
  } else {
    parts.push(cfg.config_file ? ('Có ' + cfg.config_file + ' trong file')
                               : 'Không có ghostesp-build.json — dùng sdkconfig trong source');
    if (cfg.target || cfg.detected_target)
      parts.push('target: ' + (cfg.target || cfg.detected_target));
    if (cfg.sdkconfig) parts.push('sdkconfig: ' + cfg.sdkconfig);
    const defs = cfg.sdkconfig_defaults;
    if (defs) parts.push('sdkconfig_defaults: ' + (Array.isArray(defs) ? defs.join(', ') : defs));
    if (cfg.jobs) parts.push('số core: ' + cfg.jobs);
    if (cfg.merge_bin === false) parts.push('không gộp file flash');
    if (cfg.config_error) parts.push('⚠️ ' + cfg.config_error);
  }
  info.textContent = parts.join(' • ');
  showExistingDownloads(t);
}

async function loadTrees() {
  try {
    const j = await fetchJson('/api/trees');
    treesData = j.trees || [];
  } catch (e) {
    document.getElementById('configInfo').textContent = '❌ ' + e.message;
    return;
  }
  const sel = document.getElementById('tree');
  const cur = sel.value;
  sel.innerHTML = '';
  treesData.forEach(t => {
    const o = document.createElement('option');
    o.value = t.name;
    o.textContent = t.name + (t.kind === 'arduino' ? ' (Arduino)' : '')
                    + (t.flash_ready ? ' (đã có flash)' : '');
    sel.appendChild(o);
  });
  if (cur) sel.value = cur;
  if (!sel.value && treesData.length) sel.value = treesData[treesData.length - 1].name;
  applyTreeConfig(sel.value);
}

function setStatus(text, cls) {
  const s = document.getElementById('status');
  s.textContent = text;
  s.className = cls || '';
}

async function poll() {
  let j, s;
  try {
    j = await fetchJson('/api/log?offset=' + logOffset);
    s = await fetchJson('/api/status');
  } catch (e) {
    return;  // mất mạng/máy đang wake: giữ nguyên màn hình, lần poll sau thử lại
  }
  if (j.text) {
    const el = document.getElementById('log');
    el.textContent += j.text;
    el.scrollTop = el.scrollHeight;
    logOffset = j.offset;
  }
  if (s.status === 'running') {
    setStatus('Đang build ' + (s.tree || '') + '... (' + (s.started_at || '') + ')', 'running');
  } else if (s.status === 'success') {
    setStatus('✅ ' + s.message, 'success');
    showDownloads(s.downloads || []);
    stopPolling();
    loadHistory();
  } else if (s.status === 'failed') {
    setStatus('❌ ' + s.message, 'failed');
    stopPolling();
    loadHistory();
  }
  document.getElementById('buildBtn').disabled = (s.status === 'running');
  document.getElementById('clearLogBtn').disabled = (s.status === 'running');
  document.getElementById('deleteTreeBtn').disabled = (s.status === 'running');
}

function showDownloads(dls) {
  const box = document.getElementById('downloads');
  box.innerHTML = '';
  dls.forEach(d => {
    const a = document.createElement('a');
    a.className = 'dl'; a.href = d.url; a.textContent = '⬇ ' + d.label;
    box.appendChild(a);
  });
}

function startPolling() {
  if (polling) return;
  polling = setInterval(poll, 1000);
}
function stopPolling() {
  if (polling) { clearInterval(polling); polling = null; }
}

document.getElementById('tree').onchange = (e) => applyTreeConfig(e.target.value);

document.getElementById('boardcfg').onchange = (e) => {
  // Chọn board thì tự đặt target theo đúng chip trong file cấu hình board đó.
  const t = treesData.find(x => x.name === document.getElementById('tree').value);
  const b = t && (t.config.board_configs || []).find(x => x.path === e.target.value);
  if (b && b.target) {
    const tsel = document.getElementById('target');
    if (![...tsel.options].some(o => o.value === b.target)) {
      const o = document.createElement('option');
      o.value = b.target; o.textContent = b.target; tsel.appendChild(o);
    }
    tsel.value = b.target;
  }
};

document.getElementById('buildBtn').onclick = async () => {
  const tree = document.getElementById('tree').value;
  if (!tree) { alert('Chưa có cây source nào. Tải source lên trước.'); return; }
  const jobs = parseInt(document.getElementById('jobs').value) || 8;
  const clean = document.getElementById('clean').checked;
  const target = document.getElementById('target').value || null;
  const sdkconfig = document.getElementById('boardcfg').value || null;
  const tObj = treesData.find(x => x.name === tree);
  const kind = (tObj && tObj.kind) || 'espidf';
  const fqbn = kind === 'arduino'
    ? (document.getElementById('fqbnSel').value || null) : null;
  const btn = document.getElementById('buildBtn');
  btn.disabled = true;
  logOffset = 0;
  document.getElementById('log').textContent = '';
  document.getElementById('downloads').innerHTML = '';
  setStatus('Đang gửi lệnh build...', 'running');
  try {
    const j = await fetchJson('/api/build', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({tree, jobs, clean, target, sdkconfig, kind, fqbn})
    });
    if (!j.ok) { setStatus('❌ ' + (j.error || 'Lỗi.'), 'failed'); return; }
    startPolling();
  } catch (e) {
    setStatus('❌ Gửi lệnh build thất bại: ' + e.message, 'failed');
  } finally {
    btn.disabled = false;
  }
};

document.getElementById('uploadBtn').onclick = async () => {
  const f = document.getElementById('file').files[0];
  if (!f) { alert('Chọn file .zip / .tar.* / .7z trước.'); return; }
  const msg = document.getElementById('uploadMsg');
  msg.textContent = 'Đang tải lên ' + f.name + ' (' + (f.size / 1048576).toFixed(1) + ' MB)...';
  const fd = new FormData();
  fd.append('file', f);
  let j;
  try {
    j = await fetchJson('/api/upload', {method: 'POST', body: fd});
  } catch (e) {
    msg.textContent = '❌ Tải lên thất bại: ' + e.message;
    return;
  }
  if (j.ok) {
    let extra = '';
    if (j.config && j.config.config_file) extra = ' Cấu hình: ' + j.config.config_file + '.';
    else extra = ' Không có ghostesp-build.json — sẽ build theo sdkconfig trong source.';
    msg.textContent = '✅ Đã giải nén cây ' + j.tree + ' (' + j.format + ', ' +
                      j.size_mb + ' MB).' + extra;
    await loadTrees();
    document.getElementById('tree').value = j.tree;
    applyTreeConfig(j.tree);
  } else {
    msg.textContent = '❌ ' + (j.error || 'Tải lên lỗi.');
  }
};

function fmtDuration(sec) {
  if (sec === null || sec === undefined) return '—';
  sec = Math.round(sec);
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? (m + 'm ' + String(s).padStart(2, '0') + 's') : (s + 's');
}
function fmtSize(n) { return n ? (n / 1048576).toFixed(2) + ' MB' : ''; }

async function loadHistory() {
  const box = document.getElementById('historyList');
  if (!box) return;
  let j;
  try { j = await fetchJson('/api/history'); }
  catch (e) { box.textContent = '❌ ' + e.message; return; }
  const items = j.history || [];
  box.innerHTML = '';
  if (!items.length) {
    const d = document.createElement('div');
    d.className = 'hint';
    d.textContent = 'Chưa có lần build nào. Bấm Build để bắt đầu — lịch sử sẽ hiện ở đây.';
    box.appendChild(d);
    return;
  }
  items.forEach(h => {
    const item = document.createElement('div');
    item.className = 'hist-item';
    const title = document.createElement('div');
    title.className = 'hist-title ' + (h.status === 'success' ? 'ok' : 'bad');
    title.textContent = (h.status === 'success' ? '✅ ' : '❌ ') + (h.message || h.status);
    const meta = document.createElement('div');
    meta.className = 'hist-meta';
    const parts = [];
    if (h.finished_at) parts.push(h.finished_at);
    if (h.duration_sec !== null && h.duration_sec !== undefined)
      parts.push('⏱ ' + fmtDuration(h.duration_sec));
    if (h.tree) parts.push('🌲 ' + h.tree);
    if (h.board) parts.push('board: ' + h.board);
    else if (h.sdkconfig) parts.push(h.sdkconfig);
    if (h.target) parts.push('target: ' + h.target);
    if (h.kind === 'arduino') parts.push('Arduino');
    if (h.fqbn) parts.push('FQBN: ' + h.fqbn);
    if (h.jobs) parts.push(h.jobs + ' core');
    if (h.clean) parts.push('clean');
    if (h.flash_size) parts.push(fmtSize(h.flash_size));
    if (h.backfilled) parts.push('(build cũ, nhận từ file output)');
    meta.textContent = parts.join(' • ');
    item.appendChild(title);
    item.appendChild(meta);
    const addLink = (label, file, exists) => {
      if (!file || !exists) return;
      const a = document.createElement('a');
      a.href = '/download/' + encodeURIComponent(file);
      a.textContent = label;
      item.appendChild(a);
    };
    addLink('⬇ flash', h.flash_file, h.flash_exists);
    addLink('⬇ app', h.app_file, h.app_exists);
    addLink('⬇ log', h.log_file, h.log_exists);
    const div = document.createElement('div');
    const rb = document.createElement('button');
    rb.className = 'hbtn'; rb.textContent = '↻ Build lại';
    rb.onclick = () => {
      const sel = document.getElementById('tree');
      if (![...sel.options].some(o => o.value === h.tree)) {
        setStatus('❌ Cây ' + h.tree + ' không còn trên máy, không build lại được.', 'failed');
        return;
      }
      sel.value = h.tree;
      applyTreeConfig(h.tree);
      if (h.kind === 'arduino') {
        const fsel = document.getElementById('fqbnSel');
        if (h.fqbn) {
          if (![...fsel.options].some(o => o.value === h.fqbn)) {
            const o = document.createElement('option');
            o.value = h.fqbn; o.textContent = h.fqbn; fsel.appendChild(o);
          }
          fsel.value = h.fqbn;
        }
      } else {
        const bsel = document.getElementById('boardcfg');
        if (h.sdkconfig && [...bsel.options].some(o => o.value === h.sdkconfig)) {
          bsel.value = h.sdkconfig;
          bsel.dispatchEvent(new Event('change'));
        }
      }
      if (h.jobs) document.getElementById('jobs').value = h.jobs;
      if (h.target) document.getElementById('target').value = h.target;
      document.getElementById('clean').checked = !!h.clean;
      window.scrollTo(0, 0);
      document.getElementById('buildBtn').click();
    };
    const del = document.createElement('button');
    del.className = 'hbtn danger'; del.textContent = 'Xóa mục này';
    del.onclick = async () => {
      try {
        const r = await fetchJson('/api/history/delete', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({id: h.id})});
        if (!r.ok) throw new Error(r.error || 'Xóa thất bại');
        loadHistory();
      } catch (e) { setStatus('❌ ' + e.message, 'failed'); }
    };
    div.appendChild(rb);
    div.appendChild(del);
    item.appendChild(div);
    box.appendChild(item);
  });
}

document.getElementById('histRefreshBtn').onclick = loadHistory;
document.getElementById('histClearBtn').onclick = async () => {
  if (!confirm('Xóa toàn bộ lịch sử build? (File output không bị xóa.)')) return;
  try {
    await fetchJson('/api/history/clear', {method: 'POST'});
    loadHistory();
  } catch (e) { setStatus('❌ ' + e.message, 'failed'); }
};

document.getElementById('clearLogBtn').onclick = async () => {
  const btn = document.getElementById('clearLogBtn');
  btn.disabled = true;
  try {
    const j = await fetchJson('/api/log/clear', {method: 'POST'});
    if (!j.ok) throw new Error(j.error || 'Xóa log thất bại');
    logOffset = 0;
    document.getElementById('log').textContent = '';
    setStatus('Đã xóa log trên màn hình.', '');
  } catch (e) {
    setStatus('❌ Xóa log thất bại: ' + e.message, 'failed');
  } finally {
    btn.disabled = false;
  }
};

document.getElementById('deleteTreeBtn').onclick = async () => {
  const tree = document.getElementById('tree').value;
  if (!tree) { alert('Chưa có cây source nào để xóa.'); return; }
  if (!confirm('Xóa toàn bộ source "' + tree + '" khỏi máy build?\n'
               + 'Thao tác này không khôi phục được.\n'
               + 'File flash đã build vẫn còn tải được trong mục Lịch sử build.')) return;
  const btn = document.getElementById('deleteTreeBtn');
  btn.disabled = true;
  try {
    const j = await fetchJson('/api/tree/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({tree})});
    if (!j.ok) throw new Error(j.error || 'Xóa source thất bại');
    document.getElementById('downloads').innerHTML = '';
    await loadTrees();  // loadTrees có thể đặt lại status theo cây mới chọn...
    setStatus('Đã xóa source ' + tree + '.', '');  // ...nên báo xóa sau cùng
  } catch (e) {
    setStatus('❌ Xóa source thất bại: ' + e.message, 'failed');
  } finally {
    btn.disabled = false;
  }
};

document.getElementById('refreshBtn').onclick = loadTrees;
loadTrees();
loadHistory();
poll();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # tắt log request ra console
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, body, ctype="text/html; charset=utf-8", code=200):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            self._send_text(HTML_PAGE)
        elif u.path == "/api/trees":
            self._send_json({"trees": list_trees()})
        elif u.path == "/api/status":
            with state_lock:
                self._send_json(dict(state))
        elif u.path == "/api/history":
            self._send_json({"history": get_history()})
        elif u.path == "/api/log":
            q = parse_qs(u.query)
            offset = int(q.get("offset", ["0"])[0])
            with log_lock:
                lines = log_lines[offset:]
            text = "".join(l + "\n" for l in lines)
            self._send_json({"text": text, "offset": offset + len(lines)})
        elif u.path.startswith("/download/"):
            name = unquote(u.path[len("/download/"):])
            if "/" in name or ".." in name:
                self._send_json({"error": "Tên file không hợp lệ."}, 400)
                return
            path = os.path.join(OUTPUT_DIR, name)
            if not os.path.exists(path):
                self._send_json({"error": "Không thấy file."}, 404)
                return
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % name)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self._send_json({"error": "Không tìm thấy."}, 404)

    def do_POST(self):
        global build_thread
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if u.path == "/api/build":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send_json({"ok": False, "error": "JSON không hợp lệ."}, 400)
                return
            tree = str(body.get("tree") or "").strip()
            if not tree or "/" in tree or ".." in tree:
                self._send_json({"ok": False, "error": "Chưa chọn cây source."}, 400)
                return
            # Ưu tiên: giá trị gửi lên > cấu hình trong file (ghostesp-build.json)
            # > mặc định của máy. Web luôn gửi jobs/clean/target đã tự điền
            # theo cấu hình trong file, nên sửa tay trên web vẫn ghi đè được.
            tree_path = os.path.join(SOURCE_DIR, tree)
            file_cfg = load_build_config(tree_path) if os.path.isdir(tree_path) else {}
            try:
                jobs = int(body["jobs"]) if body.get("jobs") is not None \
                    else int(file_cfg.get("jobs") or os.cpu_count() or 4)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "Số core (jobs) không hợp lệ."}, 400)
                return
            clean = bool(body["clean"]) if body.get("clean") is not None \
                else bool(file_cfg.get("clean"))
            target = body.get("target") or None
            if target is not None and not isinstance(target, str):
                self._send_json({"ok": False, "error": "Target không hợp lệ."}, 400)
                return
            sdkconfig = body.get("sdkconfig") or None
            if sdkconfig is not None and not isinstance(sdkconfig, str):
                self._send_json({"ok": False, "error": "sdkconfig không hợp lệ."}, 400)
                return
            # Loại cây: web gửi kèm kind thì theo web, không thì tự nhận diện
            # (ESP-IDF khi có CMakeLists+sdkconfig, Arduino khi có sketch .ino)
            kind_req = body.get("kind") if body.get("kind") in ("espidf", "arduino") else None
            fqbn = body.get("fqbn") or None
            if fqbn is not None and not isinstance(fqbn, str):
                self._send_json({"ok": False, "error": "FQBN không hợp lệ."}, 400)
                return
            is_espidf = os.path.isdir(tree_path) and \
                os.path.exists(os.path.join(tree_path, "CMakeLists.txt")) and bool(
                    file_cfg.get("available_sdkconfigs") or file_cfg.get("detected_target")
                    or file_cfg.get("config_file"))
            sketch_found = find_arduino_sketch(tree_path) if os.path.isdir(tree_path) else None
            kind = kind_req or ("espidf" if is_espidf else
                                ("arduino" if sketch_found else "espidf"))
            with state_lock:
                if state["status"] == "running":
                    self._send_json({"ok": False,
                                     "error": "Đang build cây khác, đợi xong đã."}, 409)
                    return
            jobs = max(1, min(32, jobs))
            if kind == "arduino":
                build_thread = threading.Thread(
                    target=run_arduino_build, args=(tree, jobs, clean, fqbn),
                    daemon=True)
            else:
                build_thread = threading.Thread(
                    target=run_build, args=(tree, jobs, clean, target, sdkconfig),
                    daemon=True)
            build_thread.start()
            self._send_json({"ok": True, "tree": tree})
        elif u.path == "/api/upload":
            if length > MAX_UPLOAD_BYTES:
                self._send_json({"ok": False, "error": "File quá lớn (>600 MB)."}, 413)
                return
            body = self.rfile.read(length)
            result = handle_upload(body, self.headers.get("Content-Type") or "")
            self._send_json(result, 200 if result.get("ok") else 400)
        elif u.path == "/api/tree/delete":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send_json({"ok": False, "error": "JSON không hợp lệ."}, 400)
                return
            ok, err, code = delete_source_tree(str(body.get("tree") or "").strip())
            if ok:
                self._send_json({"ok": True, "tree": str(body.get("tree") or "").strip()})
            else:
                self._send_json({"ok": False, "error": err}, code)
        elif u.path == "/api/log/clear":
            self.rfile.read(length)
            with log_lock:
                log_lines.clear()
            self._send_json({"ok": True})
        elif u.path == "/api/history/clear":
            self.rfile.read(length)
            clear_history()
            self._send_json({"ok": True})
        elif u.path == "/api/history/delete":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send_json({"ok": False, "error": "JSON không hợp lệ."}, 400)
                return
            hid = str(body.get("id") or "")
            if delete_history(hid):
                self._send_json({"ok": True})
            else:
                self._send_json({"ok": False, "error": "Không thấy mục lịch sử này."}, 404)
        else:
            self._send_json({"error": "Không tìm thấy."}, 404)


def local_ips():
    ips = []
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True)
        for ip in out.stdout.split():
            if ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips or ["127.0.0.1"]


def main():
    global SOURCE_DIR, IDF_EXPORT
    ap = argparse.ArgumentParser(description="GhostESP Web Build")
    ap.add_argument("--source", default=SOURCE_DIR,
                    help="Thư mục chứa các cây source (mặc định ~/ghostesp)")
    ap.add_argument("--idf", default=IDF_EXPORT,
                    help="File export.sh của ESP-IDF (mặc định ~/esp-idf-v6.1/export.sh)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()

    SOURCE_DIR = os.path.abspath(os.path.expanduser(args.source))
    IDF_EXPORT = os.path.abspath(os.path.expanduser(args.idf))
    os.makedirs(SOURCE_DIR, exist_ok=True)

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print("=" * 60)
    print("GhostESP Web Build đang chạy")
    print("  Source:  %s" % SOURCE_DIR)
    print("  ESP-IDF: %s  (%s)" % (IDF_EXPORT,
                                    "có" if os.path.exists(IDF_EXPORT) else "CHƯA CÓ — chạy install-esp-idf.sh"))
    print("  Cây source tìm thấy: %s" % ([t["name"] for t in list_trees()] or "chưa có"))
    print("  Mở trên điện thoại:")
    for ip in local_ips():
        print("    http://%s:%d" % (ip, args.port))
    print("  Dừng: Ctrl+C")
    print("=" * 60)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã dừng.")


if __name__ == "__main__":
    main()
