import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from collections import deque
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from threading import Lock
from urllib.parse import parse_qs, quote, unquote, urlsplit

from archive_agent import ARCHIVE_FOLDER, ArchiveWorker
from photo_analysis import AutoAnalysis
from photo_library import ARCHIVE_TOPICS, ASSET_STATES, BACKUP_FOLDER, PHOTO_FROM, STORAGE_FIELDS, STORAGE_JOIN, UNKNOWN_DEVICE, UNKNOWN_DEVICE_NAME, VISIBLE, PhotoLibrary, clean_folder, recognize_text, record_source


ROOT = Path(__file__).resolve().parent
MAX_BYTES = 64 * 1024 * 1024
CHUNK_BYTES = 256 * 1024
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif", ".heic", ".heif", ".avif", ".dng"}
WEB_FILES = {
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
HTML = "text/html; charset=utf-8"
JAVASCRIPT = "text/javascript; charset=utf-8"
CONSOLE_FILES = {"/receive.js": ("receive.js", JAVASCRIPT), "/library": ("library.html", HTML), "/library.js": ("library.js", JAVASCRIPT)}
PHOTO_ROUTE = re.compile(r"/api/photo/([0-9a-f]{64})(?:/(thumbnail|original|state|ocr|verify|category))?")
INLINE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jfif": "image/jpeg", ".png": "image/png",
                ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif"}


class UploadError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


def safe_photo_name(encoded_name):
    name = unquote(encoded_name, errors="strict").replace("\\", "/").rsplit("/", 1)[-1]
    stem, extension = os.path.splitext(name)
    extension = extension.lower()
    if extension not in IMAGE_EXTENSIONS:
        raise UploadError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "这个文件格式暂不支持。")

    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem)[:90].strip(" .") or "photo"
    name = stem + extension
    if PureWindowsPath(name).is_reserved():
        name = "_" + name
    return name


def matches_image_header(header, extension):
    if extension in {".jpg", ".jpeg", ".jfif"}:
        return header.startswith(b"\xff\xd8\xff")
    if extension == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == ".gif":
        return header.startswith((b"GIF87a", b"GIF89a"))
    if extension == ".webp":
        return header.startswith(b"RIFF") and header[8:12] == b"WEBP"
    if extension == ".dng":
        return header.startswith((b"II*\x00", b"MM\x00*"))

    if header[4:8] != b"ftyp":
        return False
    box_size = int.from_bytes(header[:4], "big")
    brands = {header[8:12]}
    brands.update(header[offset:offset + 4] for offset in range(16, min(box_size, len(header)) - 3, 4))
    if extension == ".avif":
        return bool(brands & {b"avif", b"avis"})
    return bool(brands & {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"})


def same_file(path, size, digest):
    if path.is_symlink() or not path.is_file() or (size is not None and path.stat().st_size != size):
        return False
    with path.open("rb") as photo:
        existing = hashlib.sha256()
        for chunk in iter(lambda: photo.read(CHUNK_BYTES), b""):
            existing.update(chunk)
    return existing.hexdigest() == digest


def available_file(folder, name, size, digest):
    target = folder / name
    stem, extension = os.path.splitext(name)
    suffix = 1
    while target.is_symlink() or (target.exists() and not same_file(target, size, digest)):
        suffix += 1
        target = folder / f"{stem} ({suffix}){extension}"
    return target


def publish_file(source, target):
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target)


class PhotoStore:
    def __init__(self, output):
        self.output = output
        self.staging = output / ".lifeos"
        self.staging.mkdir(parents=True, exist_ok=True)
        self.index = self.staging / "index.sqlite3"
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS photos (digest TEXT PRIMARY KEY, name TEXT NOT NULL)")
        self.library = PhotoLibrary(self.index, self.output)

    def status(self):
        with self.library.connect() as db, db:
            db.execute("BEGIN")
            total = db.execute(f"SELECT COUNT(*) {PHOTO_FROM} WHERE {VISIBLE}").fetchone()[0]
            recent = db.execute(f"SELECT p.name, {STORAGE_FIELDS} {PHOTO_FROM} WHERE {VISIBLE} ORDER BY p.rowid DESC LIMIT 20").fetchall()

        photos = []
        for row in recent:
            photo = {"name": row["name"], "device": row["device_name"]}
            try:
                info = self.library.original_path(row).stat()
                photo.update(size=info.st_size, modified=info.st_mtime)
            except OSError:
                pass
            photos.append(photo)
        return {"total": total, "photos": photos, "folder": str(self.output)}

    def receive(self, source, size, name, device=UNKNOWN_DEVICE, label=""):
        digest = hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=self.staging, suffix=".part", delete=False) as temp:
            staged_path = Path(temp.name)
            try:
                header = source.read(min(size, CHUNK_BYTES))
                if not matches_image_header(header, Path(name).suffix):
                    raise UploadError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "文件内容与图片格式不匹配。")

                remaining = size
                chunk = header
                while remaining:
                    if not chunk:
                        raise UploadError(HTTPStatus.BAD_REQUEST, "图片还没传完，请重试。")
                    temp.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                    if remaining:
                        chunk = source.read(min(remaining, CHUNK_BYTES))

                temp.flush()
                os.fsync(temp.fileno())
                temp.close()
                return self.publish(staged_path, size, name, digest.hexdigest(), device, label)
            finally:
                temp.close()
                staged_path.unlink(missing_ok=True)

    def device_folder(self, db, device, label):
        stored = db.execute("SELECT folder FROM devices WHERE id = ?", (device,)).fetchone()
        if stored:
            if device != UNKNOWN_DEVICE and label:
                db.execute("UPDATE devices SET label = ? WHERE id = ?", (label, device))
            return stored[0]
        label = label or f"设备 {device[-6:]}"
        segment = clean_folder(label, "设备")[:22].rstrip(" .")
        folder = f"{segment} ({device[-8:]})"
        suffix = 1
        while db.execute("SELECT 1 FROM devices WHERE folder = ?", (folder,)).fetchone():
            suffix += 1
            folder = f"{segment} ({device[-8:]}-{suffix})"
        db.execute("INSERT INTO devices VALUES (?, ?, ?)", (device, label, folder))
        return folder

    def backup_folder(self, folder):
        directory = self.output / BACKUP_FOLDER / folder
        if not directory.resolve().is_relative_to(self.output.resolve() / BACKUP_FOLDER):
            raise OSError("Backup folder points outside the backup directory")
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def migrate_legacy_backups(self):
        with self.library.connect() as db:
            pending = db.execute("""SELECT p.digest, p.name FROM photos p LEFT JOIN photo_storage s USING(digest)
                WHERE s.digest IS NULL""").fetchall()
        if not pending:
            return

        folder = self.backup_folder(UNKNOWN_DEVICE_NAME)
        for row in pending:
            name, checksum = row["name"], row["digest"]
            if Path(name).name != name:
                raise OSError("Invalid legacy backup name")
            with self.library.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM photo_storage WHERE digest = ?", (checksum,)).fetchone():
                    continue
                original = self.output / name
                target = available_file(folder, name, None, checksum)
                if not target.exists():
                    if not same_file(original, None, checksum):
                        continue
                    publish_file(original, target)
                    if os.name != "nt":
                        original.unlink()
                db.execute("UPDATE photos SET name = ? WHERE digest = ?", (target.name, checksum))
                db.execute("INSERT INTO photo_storage VALUES (?, ?, ?, ?)",
                           (checksum, UNKNOWN_DEVICE, checksum, target.relative_to(self.output).as_posix()))

    def publish(self, staged_path, size, name, checksum, device, label):
        digest = checksum if device == UNKNOWN_DEVICE else hashlib.sha256(f"{device}:{checksum}".encode("ascii")).hexdigest()
        with self.library.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            folder = self.device_folder(db, device, label)
            recorded = db.execute(f"SELECT p.name, {STORAGE_FIELDS} FROM photos p {STORAGE_JOIN} WHERE p.digest = ?", (digest,)).fetchone()
            if recorded and same_file(self.library.original_path(recorded), size, checksum):
                record_source(db, digest, name)
                self.restore_missing_archive(db, digest)
                return {"status": "duplicate", "name": recorded["name"], "device": label or recorded["device_name"]}

            # Filename collisions also recover an upload saved just before an index commit failed.
            target = available_file(self.backup_folder(folder), name, size, checksum)
            duplicate = target.exists()
            if not duplicate:
                publish_file(staged_path, target)
                db.execute("DELETE FROM photo_analysis WHERE digest = ? AND analysis_status IN ('missing', 'unreadable')", (digest,))
                # Re-uploaded after the old copy was removed: do not inherit the
                # previous decision/album, classify it again.
                db.execute("UPDATE photo_archive SET filed_as = NULL, classification_version = 0 WHERE digest = ?", (digest,))
            db.execute("INSERT OR REPLACE INTO photos (digest, name) VALUES (?, ?)", (digest, target.name))
            db.execute("INSERT OR REPLACE INTO photo_storage VALUES (?, ?, ?, ?)",
                       (digest, device, checksum, target.relative_to(self.output).as_posix()))
            record_source(db, digest, name)
            self.restore_missing_archive(db, digest)
            device_name = db.execute("SELECT label FROM devices WHERE id = ?", (device,)).fetchone()[0]
            return {"status": "duplicate" if duplicate else "saved", "name": target.name, "device": device_name}

    def restore_missing_archive(self, db, digest):
        row = db.execute("SELECT path FROM photo_archive WHERE digest = ?", (digest,)).fetchone()
        if row and (not row["path"] or not (self.output / row["path"]).is_file()):
            db.execute("UPDATE photo_archive SET filed_as = NULL, classification_version = 0 WHERE digest = ?", (digest,))


class PhotoReceiver(ThreadingHTTPServer):
    def __init__(self, address, store):
        self.store = store
        self.code = f"{secrets.randbelow(10000):04d}"
        self.pin_lock = Lock()
        self.pin_failures = deque()
        self.lan_urls = []
        self.ocr_lock = Lock()
        self.archive = ArchiveWorker(store.library)
        self.analysis = AutoAnalysis(store.library, self.ocr_lock, lambda path: recognize_text(ROOT / "recognize.ps1", path), self.archive.schedule)
        super().__init__(address, ReceiverHandler)
        try:
            store.migrate_legacy_backups()
        except (OSError, sqlite3.Error):
            self.server_close()
            raise
        self.archive.start()
        self.analysis.start()

    def server_close(self):
        self.analysis.close()
        self.archive.close()
        super().server_close()

    def authorize_pin(self, supplied, client):
        with self.pin_lock:
            now = time.monotonic()
            while self.pin_failures and self.pin_failures[0][0] <= now - 60:
                self.pin_failures.popleft()
            if len(self.pin_failures) >= 30 or sum(address == client for _, address in self.pin_failures) >= 8:
                raise UploadError(HTTPStatus.TOO_MANY_REQUESTS, "接收码尝试次数过多，请等一分钟再试。")
            if not secrets.compare_digest(supplied.encode(), self.code.encode()):
                self.pin_failures.append((now, client))
                raise UploadError(HTTPStatus.FORBIDDEN, "接收码不正确，请查看电脑窗口。")


class ReceiverHandler(BaseHTTPRequestHandler):
    timeout = 45

    def is_local_console(self):
        host = self.headers.get_all("Host", [])
        local_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if self.server.server_port == 80:
            local_hosts.update({"127.0.0.1", "localhost"})
        return self.client_address[0] == "127.0.0.1" and len(host) == 1 and host[0].lower() in local_hosts

    def do_GET(self):
        try:
            url = urlsplit(self.path)
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        if url.path == "/":
            self.serve_web_file("receive.html" if self.is_local_console() else "index.html", HTML)
            return
        if url.path == "/api/transfer-info":
            self.reply_json(HTTPStatus.OK, {"deviceFolders": True, "pinLength": 4})
            return
        entry = WEB_FILES.get(url.path)
        if entry:
            self.serve_web_file(*entry)
            return
        if not self.is_local_console():
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        entry = CONSOLE_FILES.get(url.path)
        if entry:
            self.serve_web_file(*entry)
        elif url.path == "/api/receiver":
            self.receiver_status()
        else:
            try:
                self.get_library(url)
            except (OSError, sqlite3.Error) as exc:
                self.log_error("library read failed: %s", exc)
                self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "暂时无法读取相册。"})

    def serve_web_file(self, name, content_type):
        body = (ROOT / "web" / name).read_bytes()
        self.respond(HTTPStatus.OK, content_type, body)

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if path in {"/api/open-folder", "/api/open-archive"}:
            self.open_folder(path.rsplit("/", 1)[-1], parse_qs(query).get("device", [""])[0])
            return
        photo = PHOTO_ROUTE.fullmatch(self.path)
        if photo and photo[2] in {"state", "ocr", "verify", "category"}:
            if not self.authorize_console_action(photo[2]):
                return
            try:
                self.update_photo(photo[1], photo[2])
            except FileNotFoundError:
                self.reply_json(HTTPStatus.NOT_FOUND, {"error": "电脑副本已不在保存位置。"})
            except (OSError, sqlite3.Error) as exc:
                self.log_error("library operation failed: %s", exc)
                self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "暂时无法完成操作。"})
            return
        if self.path != "/upload":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        try:
            self.upload()
        except UploadError as exc:
            self.reply_json(exc.status, {"error": exc.message})
        except (TimeoutError, ConnectionError):
            self.reply_json(HTTPStatus.REQUEST_TIMEOUT, {"error": "连接中断，请重试。"})
        except (OSError, sqlite3.Error) as exc:
            self.log_error("save failed: %s", exc)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "电脑保存失败。请检查接收目录权限和磁盘空间。"})

    def receiver_status(self):
        try:
            status = self.server.store.status()
        except sqlite3.Error as exc:
            self.log_error("index read failed: %s", exc)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "暂时无法读取接收记录。"})
            return
        status.update(code=self.server.code, urls=self.server.lan_urls, library=True)
        self.reply_json(HTTPStatus.OK, status)

    def authorize_console_action(self, action):
        if not self.is_local_console():
            self.send_error(HTTPStatus.NOT_FOUND)
            return False
        if self.headers.get("Origin") != f"http://{self.headers['Host']}" or self.headers.get("X-LifeOS-Action") != action:
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        return True

    def open_folder(self, action, device):
        if not self.authorize_console_action(action):
            return
        try:
            folder = self.server.store.output
            if action == "open-archive":
                archive = folder.resolve() / ARCHIVE_FOLDER
                folder = archive
                if device:
                    with self.server.store.library.connect() as db:
                        registered = db.execute("SELECT folder FROM devices WHERE id = ?", (device,)).fetchone()
                    if registered is None:
                        self.reply_json(HTTPStatus.NOT_FOUND, {"error": "找不到所选设备。"})
                        return
                    folder /= registered["folder"]
                if not folder.resolve().is_relative_to(archive):
                    raise OSError("Archive folder points outside the backup directory")
                folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)
        except (AttributeError, OSError):
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "无法打开目录。请将保存位置复制到资源管理器。"})
            return
        self.reply_json(HTTPStatus.OK, {"status": "opened"})

    def get_library(self, url):
        library = self.server.store.library
        if url.path == "/api/library":
            params = parse_qs(url.query)
            number = params.get("page", ["1"])[0]
            page = max(1, int(number)) if re.fullmatch(r"[0-9]{1,6}", number) else 1
            state = params.get("state", ["all"])[0]
            self.reply_json(HTTPStatus.OK, library.page(
                page, params.get("q", [""])[0][:120].strip(), "" if state == "unclassified" else state,
                params.get("view", [""])[0] == "candidates", params.get("kind", [""])[0], params.get("trip", [""])[0],
                params.get("topic", [""])[0],
                params.get("device", [""])[0],
            ))
            return
        if url.path == "/api/analysis":
            self.reply_json(HTTPStatus.OK, {**self.server.analysis.snapshot(), "archive": self.server.archive.snapshot()})
            return
        if url.path == "/api/scan-queue":
            self.reply_json(HTTPStatus.OK, library.scan_queue(parse_qs(url.query).get("device", [""])[0]))
            return

        photo = PHOTO_ROUTE.fullmatch(url.path)
        if not photo or photo[2] not in {None, "thumbnail", "original"}:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        row = library.get(photo[1])
        if row is None or not library.visible(row):
            self.send_error(HTTPStatus.NOT_FOUND)
        elif photo[2] == "thumbnail":
            thumbnail = library.thumbnail(row)
            if thumbnail:
                self.respond(HTTPStatus.OK, "image/jpeg", thumbnail)
            else:
                self.serve_photo(row, thumbnail=True)
        elif photo[2] == "original":
            self.serve_photo(row)
        else:
            self.reply_json(HTTPStatus.OK, library.detail(row))

    def serve_photo(self, row, thumbnail=False):
        path = self.server.store.library.original_path(row)
        mime = INLINE_TYPES.get(path.suffix.lower())
        if not path.is_file() or (thumbnail and not mime):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            with path.open("rb") as file:
                size = os.fstat(file.fileno()).st_size
                disposition = ("inline" if mime else "attachment") + "; filename*=UTF-8''" + quote(path.name)
                self.begin_response(HTTPStatus.OK, mime or "application/octet-stream", size, disposition)
                shutil.copyfileobj(file, self.wfile, CHUNK_BYTES)
        except ConnectionError:
            pass

    def update_photo(self, digest, action):
        library = self.server.store.library
        row = library.get(digest)
        if row is None or not library.visible(row):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if action == "state":
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,3}", length) or int(length) > 64:
                self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "无法读取资产状态。"})
                return
            selection = self.rfile.read(int(length))
            state = selection.decode("ascii", errors="replace")
            if len(selection) != int(length) or state not in ASSET_STATES:
                self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "资产状态无效。"})
                return
            library.set_state(digest, state)
        elif action == "category":
            if not self.change_category(row):
                return
        elif action == "verify":
            self.reply_json(HTTPStatus.OK, {"matches": library.verify(row)})
            return
        elif not self.recognize_photo(row):
            return
        self.reply_json(HTTPStatus.OK, library.detail(library.get(digest)))

    def change_category(self, row):
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,4}", length) or not 0 < int(length) <= 1024:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "无法读取归档分类。"})
            return False
        payload = self.rfile.read(int(length))
        try:
            fields = json.loads(payload)
            topic = fields.get("topic", "")
            album = clean_folder(fields.get("album", ""), "")
        except (UnicodeError, ValueError, TypeError, AttributeError):
            topic = ""
        if topic not in ARCHIVE_TOPICS or len(payload) != int(length):
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "请选择固定的一级类目。"})
            return False
        decision = json.loads(row["agent_decision"]) if row["agent_decision"] else {"asset": "review", "reason": "等待补充资产用途。", "tags": []}
        decision.update(topic=topic, album=album, topicConfirmed=True)
        self.server.store.library.request_category(row["digest"], decision)
        self.server.archive.schedule()
        return True

    def recognize_photo(self, row):
        library = self.server.store.library
        if not self.server.ocr_lock.acquire(blocking=False):
            self.reply_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "电脑正在识别另一张图片，请稍后重试。"})
            return False
        try:
            if not library.verify(row):
                self.reply_json(HTTPStatus.CONFLICT, {"error": "电脑文件与导入时不一致，请先重新备份。"})
                return False
            text = recognize_text(ROOT / "recognize.ps1", library.original_path(row))
            if not library.verify(row):
                self.reply_json(HTTPStatus.CONFLICT, {"error": "电脑文件在识别时发生变化，请重试。"})
                return False
            library.save_text(row["digest"], text)
            self.server.archive.schedule()
            return True
        except (subprocess.SubprocessError, FileNotFoundError) as exc:
            self.log_error("OCR failed: %s", exc)
            self.reply_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Windows 无法识别这张图。请检查 OCR 语言，或尝试较小的 JPG、PNG。"})
            return False
        finally:
            self.server.ocr_lock.release()

    def upload(self):
        code = self.headers.get("X-LifeOS-Code", "").strip()
        self.server.authorize_pin(code, self.client_address[0])

        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,10}", length):
            raise UploadError(HTTPStatus.LENGTH_REQUIRED, "无法读取文件大小。")
        size = int(length)
        if size == 0:
            raise UploadError(HTTPStatus.BAD_REQUEST, "这是一张空文件。")
        if size > MAX_BYTES:
            raise UploadError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "单张图片不得超过 64 MB。")

        try:
            name = safe_photo_name(self.headers.get("X-Photo-Name", ""))
            label = unquote(self.headers.get("X-LifeOS-Device-Name", ""), errors="strict").strip()[:28]
        except UnicodeError:
            raise UploadError(HTTPStatus.BAD_REQUEST, "无法读取图片或设备名称。") from None
        device = self.headers.get("X-LifeOS-Device", "")
        if device and not re.fullmatch(r"[0-9a-f]{32}", device):
            raise UploadError(HTTPStatus.BAD_REQUEST, "设备标识无效，请重新打开传输页面。")

        result = self.server.store.receive(self.rfile, size, name, device or UNKNOWN_DEVICE, label if device else "")
        status = HTTPStatus.CREATED if result["status"] == "saved" else HTTPStatus.OK
        self.server.analysis.schedule()
        self.reply_json(status, result)

    def reply_json(self, status, result):
        body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.respond(status, "application/json; charset=utf-8", body)

    def respond(self, status, content_type, body):
        try:
            self.begin_response(status, content_type, len(body))
            self.wfile.write(body)
        except ConnectionError:
            pass

    def begin_response(self, status, content_type, length, disposition=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()

    def log_request(self, code="-", size="-"):
        if code == HTTPStatus.OK and self.path in {"/api/receiver", "/api/analysis"}:
            return
        super().log_request(code, size)


def local_addresses():
    if os.name == "nt":
        command = (
            "Get-NetAdapter -Physical | Where-Object Status -eq Up | ForEach-Object { "
            "Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $_.ifIndex -ErrorAction SilentlyContinue "
            "} | Select-Object -ExpandProperty IPAddress"
        )
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                capture_output=True, text=True, timeout=5, check=True,
            )
            addresses = sorted({ip for ip in result.stdout.split() if not ip.startswith("169.254.")})
            if addresses:
                return addresses
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        return sorted(set(socket.gethostbyname_ex(socket.gethostname())[2]) - {"127.0.0.1"})
    except socket.gaierror:
        return []


def main():
    parser = argparse.ArgumentParser(description="LifeOS Android to Windows photo receiver")
    parser.add_argument("--host", default="0.0.0.0", help="IPv4 address to listen on")
    parser.add_argument("--port", type=int, default=8765, help="listening port (default: 8765)")
    parser.add_argument("--output", type=Path, default=ROOT / "received", help="folder for received photos")
    args = parser.parse_args()

    try:
        output = args.output.resolve()
        with PhotoReceiver((args.host, args.port), PhotoStore(output)) as server:
            port = server.server_port
            addresses = local_addresses() if args.host == "0.0.0.0" else [args.host]
            server.lan_urls = [f"http://{ip}:{port}/" for ip in addresses if ip != "127.0.0.1"]
            print("\nLifeOS 照片接收已启动", flush=True)
            for url in server.lan_urls:
                print(f"手机打开   {url}", flush=True)
            if args.host in {"0.0.0.0", "127.0.0.1"}:
                if not server.lan_urls:
                    print("未发现局域网地址，请先将手机和电脑连接到同一 Wi-Fi。", flush=True)
                print(f"电脑接收台 http://127.0.0.1:{port}/", flush=True)
            print(f"接收码     {server.code}\n保存到     {output}", flush=True)
            print("手机和电脑连接同一 Wi-Fi。保持此窗口打开，按 Ctrl+C 停止接收。\n", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止接收。")
    except (OSError, sqlite3.Error) as exc:
        parser.exit(1, f"无法启动接收器。请检查端口和保存目录。\n{exc}\n")


if __name__ == "__main__":
    main()
