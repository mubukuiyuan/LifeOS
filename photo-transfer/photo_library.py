import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import unicodedata
from contextlib import closing
from datetime import date, datetime
from pathlib import PureWindowsPath

from photo_analysis import distance_km, photo_metadata

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = ImageOps = None


ASSET_STATES = {"", "active", "potential", "permanent", "dormant", "retire"}
UNKNOWN_DEVICE = "unknown"
UNKNOWN_DEVICE_NAME = "未记录设备"
BACKUP_FOLDER = "原始备份"
ARCHIVE_LAYOUT = "device-topic-v4"
PREVIOUS_ARCHIVE_LAYOUT = "device-topic-v3"
CLASSIFIER_VERSION = 2
ARCHIVE_TOPICS = ("人物与生活", "学习与工作", "游戏与娱乐", "自然", "购物与凭证", "家居与物品", "待整理")
UNSORTED_TOPIC = ARCHIVE_TOPICS[-1]
LEGACY_NATURE_ALBUMS = {"花朵", "花卉", "植物", "自然风景"}
LEGACY_TOPICS = {
    "人物与生活": {"生活照片", "生活", "人物", "日常", "穿搭", "动物", "宠物", "运动", "身体健康",
               "美食", "出行", "旅行", "旅行攻略", "铁路"},
    "学习与工作": {"学习资料", "计算机网络", "技术", "数学", "深度学习", "工作", "学习"},
    "游戏与娱乐": {"游戏", "娱乐", "娱乐内容", "四驱车"},
    "自然": {"自然与植物", "山水", *LEGACY_NATURE_ALBUMS},
    "购物与凭证": {"购物", "事务凭证", "订单", "取件"},
    "家居与物品": {"家居", "卧室", "摄影器材", "物品"},
}
ALBUM_LOCATION_KM = 1
ALBUM_LOCATION_SECONDS = 2 * 60 * 60
ALBUM_NEARBY_SECONDS = 15 * 60
GENERIC_OCR_TITLES = {
    "返回", "首页", "截图", "支付成功", "支付详情", "订单详情", "聊天记录", "聊天信息", "通知中心", "搜索", "设置",
    "题目详情", "提交记录", "相关企业", "题解", "评论", "关注", "粉丝", "推荐", "分享", "更多", "消息", "通知",
    "店铺优惠后", "加入购物车", "领券购买", "立即购买", "购物车", "商品详情", "确认订单", "款式", "尺码", "颜色",
    "数量", "合计", "小计", "优惠", "运费", "客服", "已预约", "库存", "月销", "已售", "评价",
}
STORAGE_FIELDS = """
    s.checksum AS content_hash, s.backup AS backup_path,
    COALESCE(s.device, 'unknown') AS device_id,
    COALESCE(d.label, '未记录设备') AS device_name, COALESCE(d.folder, '未记录设备') AS device_folder
"""
STORAGE_JOIN = "LEFT JOIN photo_storage s ON s.digest = p.digest LEFT JOIN devices d ON d.id = s.device"
VISIBLE = "lifeos_visible(COALESCE(s.backup, p.name), ar.path, ar.filed_as)"
NAME_SCREENSHOT_SQL = "(lower(p.name) LIKE '%screenshot%' OR lower(p.name) LIKE '%screen_shot%' OR p.name LIKE '%截图%' OR p.name LIKE '%截屏%')"
SCREENSHOT_SQL = f"({NAME_SCREENSHOT_SQL} OR instr(COALESCE(a.topics, ''), '|screenshot|') > 0)"
EXPIRY_DATE = re.compile(
    r"(?P<label>有效期\s*(?:至|截止)?|有效至|截止(?:日期|时间)?|到期(?:日期|时间)?|valid\s+until|expires?(?:\s+on)?|expiry\s+date)"
    r"\s*[:：]?\s*(?P<year>20\d{2})\s*[-./年]\s*(?P<month>\d{1,2})\s*[-./月]\s*(?P<day>\d{1,2})(?!\d)",
    re.IGNORECASE,
)
INVALID_TEMPORARY_CODE = re.compile(r"(?:取件码|验证码|临时二维码|临时链接)\s*(?:[:：]\s*)?(?:已失效|已过期|已使用)")
CONDITIONAL_PREFIX = re.compile(r"(?:如果|若|如|当|以免|避免)[^，。；;]{0,15}$")
PHOTO_FIELDS = f"""
    p.rowid, p.digest, p.name, COALESCE(NULLIF(r.state, ''), NULLIF(ar.asset, 'review'), '') AS state,
    COALESCE(r.state, '') AS manual_state, r.expires, r.expiry_label, r.ocr_text,
    COALESCE(a.topics, '') AS topics, a.analysis_status, a.taken, a.latitude, a.longitude, a.trip,
    t.started AS trip_start, t.ended AS trip_end,
    ar.decision AS agent_decision, ar.topic AS agent_topic, ar.path AS agent_path, ar.asset AS agent_asset, ar.filed_as AS archive_layout,
    ar.classification_version AS classification_version,
    {STORAGE_FIELDS},
    (SELECT COUNT(*) FROM photo_sources names WHERE names.digest = p.digest) AS source_count
"""
PHOTO_FROM = f"""
    FROM photos p LEFT JOIN photo_reviews r ON r.digest = p.digest
    LEFT JOIN photo_analysis a ON a.digest = p.digest LEFT JOIN photo_trips t ON t.id = a.trip
    LEFT JOIN photo_archive ar ON ar.digest = p.digest
    {STORAGE_JOIN}
"""
CANDIDATE_SQL = """
    (state = 'retire' OR (manual_state = '' AND state != 'permanent' AND (source_count > 1 OR expires < :today)))
"""
PAGE_SIZE = 24


def normalize_ocr_text(text):
    return re.sub(r"(?<=[\u3400-\u9fff])[^\S\r\n]+(?=[\u3400-\u9fff])", "", text)


def has_reference_quote(text, quote):
    if not text or not isinstance(quote, str):
        return False
    match = re.sub(r"[^\w]", "", quote).casefold()
    return len(match) >= 6 and match in re.sub(r"[^\w]", "", text).casefold()


def network_study_evidence(ocr_text):
    compact = re.sub(r"\s+", "", ocr_text or "").upper()
    terms = re.findall(r"(?<![A-Z0-9])(?:CIDR|NAT)(?![A-Z0-9])|子网|网段|网络前缀|IP地址|路由器|转发表|最长前缀", compact)
    heading = re.search(r"知识点回顾|要点总结|原理讲解|子网划分|例题|习题|最长前缀匹配", compact)
    return heading.group() if heading and len(set(terms)) >= 2 else None


NETWORK_ALBUM_TERMS = ("ARP", "MAC地址", "IP地址", "IP数据报", "子网", "CIDR", "路由器", "交换机",
                       "转发表", "网络前缀", "NAT", "TCP", "UDP", "以太网", "数据报", "子网掩码",
                       "网络层", "链路层")


def network_album_evidence(ocr_text):
    """Broader than network_study_evidence: used only to group an album, never to set the topic."""
    compact = re.sub(r"\s+", "", ocr_text or "").upper()
    if "计算机网络" in compact:
        return True
    return len({term for term in NETWORK_ALBUM_TERMS if term in compact}) >= 2


def ocr_deadlines(ocr_text):
    normalized = re.sub(r"(?<=\d)[^\S\r\n]+(?=\d)", "", normalize_ocr_text(ocr_text))
    dates = []
    for match in EXPIRY_DATE.finditer(normalized):
        try:
            expiry = date(*(int(match[key]) for key in ("year", "month", "day")))
        except ValueError:
            continue
        dates.append((expiry.isoformat(), match["label"], match.group()))
    return dates


def expiry_from_text(ocr_text):
    latest = max(ocr_deadlines(ocr_text), default=(None, None, None), key=lambda item: item[0])
    return latest[:2]


def retirement_evidence(ocr_text, today):
    if not ocr_text:
        return []
    evidence = []
    deadlines = ocr_deadlines(ocr_text)
    if deadlines:
        expiry, _, quote = max(deadlines, key=lambda item: item[0])
        if expiry < today:
            evidence.append({"kind": "expired-date", "quote": quote, "date": expiry})
        else:
            return evidence
    for line in normalize_ocr_text(ocr_text).splitlines():
        for match in INVALID_TEMPORARY_CODE.finditer(line):
            if CONDITIONAL_PREFIX.search(line[:match.start()]):
                continue
            proof = {"kind": "invalid-temporary-code", "quote": match.group()}
            if proof not in evidence:
                evidence.append(proof)
            if len(evidence) >= 6:
                return evidence
    return evidence


def verify_retirement(decision, ocr_text, today):
    if decision["asset"] != "retire" or decision.get("retirementEvidence") in retirement_evidence(ocr_text, today):
        return decision
    reviewed = {**decision, "asset": "review", "reason": "当前证据不足以确认这张图的用途已经结束，建议保留并待复核。"}
    reviewed.pop("retirementEvidence", None)
    return reviewed


def record_source(db, digest, name):
    db.execute("INSERT OR IGNORE INTO photo_sources (digest, name) VALUES (?, ?)", (digest, name))


def clean_folder(label, default):
    normalized = unicodedata.normalize("NFKC", label)
    cleaned = "".join("_" if char in '<>:"/\\|?*' or unicodedata.category(char).startswith("C") else char
                      for char in normalized).strip(" .")[:38].rstrip(" .")
    if not cleaned:
        return default
    return "_" + cleaned if PureWindowsPath(cleaned).is_reserved() else cleaned


TIMESTAMP_ALBUM = re.compile(r"^\d{4}[-./]\d{1,2}[-./]\d{1,2}(?:[ T_-]+\d{1,2}[-:]\d{2})?$")


def usable_album(label):
    """A timestamp is a photo property, not an album name; never create folders from it."""
    album = clean_folder(label, "")
    return "" if TIMESTAMP_ALBUM.match(album) else album


def archive_topic(topic, legacy_album=""):
    for label in ((topic,) if topic else (legacy_album,)):
        if label in ARCHIVE_TOPICS:
            return label
        for category, aliases in LEGACY_TOPICS.items():
            if label in aliases:
                return category
    return UNSORTED_TOPIC


def title_key(value):
    return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())


def ocr_album_title(ocr_text):
    if network_study_evidence(ocr_text):
        return "计算机网络"
    lines = [line.strip() for line in normalize_ocr_text(ocr_text or "").splitlines() if line.strip()]
    for line in lines[:5]:
        line = line.strip(" .,，。:：;；!！?？·-—_|[]【】()（）<>《》‘’“”\"'")
        line = re.sub(r"\s+", " ", line).strip()
        if not 2 <= len(line) <= 16 or title_key(line) in GENERIC_OCR_TITLES:
            continue
        if sum(char.isalpha() for char in line) < 2:
            continue
        noise = sum(1 for char in line if not char.isalnum() and not char.isspace() and char not in "·-—_")
        if noise / len(line) > 0.3:
            continue
        if re.search(r"@|\d{5,}|^(?:取件码|验证码|订单号|手机号|金额|日期|时间)", line):
            continue
        return clean_folder(line, "")
    return ""


def capture_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def album_match(photo, title, taken, member, is_anchor):
    member_title = ocr_album_title(member["ocr_text"])
    if title and (title_key(title) == title_key(member_title) or title_key(title) == title_key(member["album"])):
        return (0, 0)
    if not is_anchor or (title and member_title):
        return None
    other_time = capture_time(member["taken"])
    if not taken or not other_time:
        return None
    seconds = abs((taken - other_time).total_seconds())
    location = (photo.get("latitude"), photo.get("longitude"), member["latitude"], member["longitude"])
    if None not in location:
        distance = distance_km(*location)
        if distance <= ALBUM_LOCATION_KM and seconds <= ALBUM_LOCATION_SECONDS:
            return (1, seconds)
        return None
    if seconds <= ALBUM_NEARBY_SECONDS and not (title or member_title):
        return (2, seconds)
    return None


class PhotoLibrary:
    def __init__(self, index, output):
        self.index = index
        self.output = output
        with self.connect() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS photo_sources (digest TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY (digest, name))")
            db.execute("""CREATE TABLE IF NOT EXISTS photo_reviews (
                digest TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT '',
                ocr_text TEXT, expires TEXT, expiry_label TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS photo_analysis (
                digest TEXT PRIMARY KEY, analysis_status TEXT NOT NULL, topics TEXT NOT NULL,
                taken TEXT, latitude REAL, longitude REAL, trip TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS photo_trips (
                id TEXT PRIMARY KEY, started TEXT NOT NULL, ended TEXT NOT NULL, count INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS photo_archive (
                digest TEXT PRIMARY KEY, topic TEXT NOT NULL, album TEXT NOT NULL, asset TEXT NOT NULL,
                decision TEXT NOT NULL, path TEXT, filed_as TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS photo_archive_by_topic ON photo_archive (topic, filed_as)")
            archive_columns = {row[1] for row in db.execute("PRAGMA table_info(photo_archive)")}
            if "classification_version" not in archive_columns:
                db.execute("ALTER TABLE photo_archive ADD COLUMN classification_version INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, label TEXT NOT NULL, folder TEXT NOT NULL UNIQUE COLLATE NOCASE)")
            db.execute("INSERT OR IGNORE INTO devices VALUES (?, ?, ?)", (UNKNOWN_DEVICE, UNKNOWN_DEVICE_NAME, UNKNOWN_DEVICE_NAME))
            db.execute("""CREATE TABLE IF NOT EXISTS photo_storage (
                digest TEXT PRIMARY KEY, device TEXT NOT NULL, checksum TEXT NOT NULL, backup TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS photo_storage_by_device ON photo_storage (device)")

    def connect(self):
        db = sqlite3.connect(self.index)
        db.row_factory = sqlite3.Row
        db.create_function("lifeos_visible", 3, self.files_visible)
        return closing(db)

    def files_visible(self, backup, archive, layout):
        return (self.output / backup).is_file() and (
            not archive or layout != ARCHIVE_LAYOUT or (self.output / archive).is_file()
        )

    def visible(self, row):
        return self.files_visible(row["backup_path"] or row["name"], row["agent_path"], row["archive_layout"])

    def burst_topic(self, row, min_votes=2, trusted_only=True):
        """Majority topic among photos taken within ten minutes on the same device.

        For live uploads only manually confirmed neighbours count: otherwise a
        wrong model label would vote for itself across the rest of the burst.
        """
        taken = row["taken"]
        if not taken:
            return ""
        moment = datetime.fromisoformat(taken)
        with self.connect() as db:
            neighbors = db.execute(f"""SELECT ar.topic, ar.album, ar.decision, a.taken {PHOTO_FROM}
                WHERE p.digest <> ? AND COALESCE(s.device, 'unknown') = ?
                AND a.taken IS NOT NULL""", (row["digest"], row["device_id"])).fetchall()
        counts = {}
        closest = None
        for neighbor in neighbors:
            if trusted_only:
                try:
                    confirmed = json.loads(neighbor["decision"] or "{}").get("topicConfirmed")
                except ValueError:
                    confirmed = False
                if not confirmed:
                    continue
            try:
                seconds = abs((datetime.fromisoformat(neighbor["taken"]) - moment).total_seconds())
            except (TypeError, ValueError):
                continue
            if seconds > 600:
                continue
            closest = seconds if closest is None else min(closest, seconds)
            topic = archive_topic(neighbor["topic"] or "", neighbor["album"] or "")
            if topic != UNSORTED_TOPIC:
                counts[topic] = counts.get(topic, 0) + 1
        if not counts:
            return ""
        topic, count = max(counts.items(), key=lambda item: item[1])
        if count >= min_votes or (min_votes == 1 and closest is not None and closest <= 120):
            return topic
        return ""

    def prefer_topic(self, row, model_topic, fallback="", min_votes=2, trusted_only=True):
        """Keep coherent burst or visual labels when the small model is unreliable."""
        topics = {part for part in (row["topics"] or "").split("|") if part}
        if "screenshot" not in topics:
            if topics & {"person", "pet"}:
                return "人物与生活"
            if "landscape" in topics:
                return "自然"
        burst = self.burst_topic(row, min_votes=min_votes, trusted_only=trusted_only)
        if burst:
            return burst
        if "screenshot" in topics and fallback in ARCHIVE_TOPICS and fallback != UNSORTED_TOPIC:
            return fallback
        return model_topic

    def original_path(self, row):
        return self.output / ((row["backup_path"] if "backup_path" in row.keys() else None) or row["name"])

    def checksum(self, row):
        return (row["content_hash"] if "content_hash" in row.keys() else None) or row["digest"]

    def devices(self, db):
        return [dict(row) for row in db.execute(f"""SELECT COALESCE(d.id, 'unknown') AS id,
            COALESCE(d.label, '未记录设备') AS label, COALESCE(d.folder, '未记录设备') AS folder,
            COUNT(*) AS count {PHOTO_FROM} WHERE {VISIBLE} GROUP BY COALESCE(d.id, 'unknown') ORDER BY label, id""")]

    def page(self, page, query, state, candidates, kind, trip="", topic="", device=""):
        today = date.today().isoformat()
        parameters = {"today": today, "query": query, "state": state, "kind": kind, "trip": trip,
                      "topic": topic, "device": device, "limit": PAGE_SIZE, "offset": (page - 1) * PAGE_SIZE}
        filters = []
        if device:
            filters.append("device_id = :device")
        if query:
            filters.append("(instr(lower(name), lower(:query)) > 0 OR instr(lower(ocr_text), lower(:query)) > 0 OR instr(lower(agent_decision), lower(:query)) > 0)")
        if state == "review":
            filters.append("state = '' AND agent_asset = 'review'")
        elif state == "":
            filters.append("state = '' AND agent_asset IS NULL")
        elif state != "all":
            filters.append("state = :state")
        if candidates:
            filters.append(CANDIDATE_SQL)
        if kind == "screenshot":
            filters.append("screenshot = 1")
        elif kind in {"pet", "landscape", "person"}:
            filters.append("instr(topics, '|' || :kind || '|') > 0")
        elif kind == "travel":
            filters.append("trip = :trip" if trip else "trip IS NOT NULL")
        if topic:
            filters.append("agent_topic = :topic")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        index = f"(SELECT {PHOTO_FIELDS}, {SCREENSHOT_SQL} AS screenshot {PHOTO_FROM} WHERE {VISIBLE})"

        with self.connect() as db, db:
            db.execute("BEGIN")
            stats = db.execute(f"""SELECT COUNT(*) AS total, COUNT(CASE WHEN {CANDIDATE_SQL} THEN 1 END) AS candidates
                FROM {index} WHERE :device = '' OR device_id = :device""", parameters).fetchone()
            total = db.execute("SELECT COUNT(*) FROM " + index + where, parameters).fetchone()[0]
            rows = db.execute("SELECT * FROM " + index + where + " ORDER BY rowid DESC LIMIT :limit OFFSET :offset", parameters).fetchall()
            trips = db.execute(f"""SELECT t.id, t.started, t.ended, COUNT(*) AS count {PHOTO_FROM}
                WHERE {VISIBLE} AND t.id IS NOT NULL AND (:device = '' OR COALESCE(s.device, 'unknown') = :device)
                GROUP BY t.id ORDER BY t.started DESC, t.id""", parameters).fetchall() if kind == "travel" else []
            devices = self.devices(db)
        return {"total": total, "pageSize": PAGE_SIZE, "stats": dict(stats),
                "photos": [self.describe(row, today) for row in rows], "trips": [dict(trip) for trip in trips],
                "archiveTopics": list(ARCHIVE_TOPICS),
                "devices": devices}

    def get(self, digest):
        with self.connect() as db:
            return db.execute(f"SELECT {PHOTO_FIELDS}, {SCREENSHOT_SQL} AS screenshot {PHOTO_FROM} WHERE p.digest = ?", (digest,)).fetchone()

    def topic_rows(self, topic):
        with self.connect() as db:
            return db.execute(f"""SELECT {PHOTO_FIELDS}, {SCREENSHOT_SQL} AS screenshot {PHOTO_FROM}
                WHERE {VISIBLE} AND agent_topic = ? ORDER BY p.rowid""", (topic,)).fetchall()

    def describe(self, row, today):
        photo = {"id": row["digest"], "name": row["name"], "state": row["state"], "screenshot": bool(row["screenshot"])}
        photo["manualState"] = row["manual_state"]
        photo["device"] = {"id": row["device_id"], "label": row["device_name"], "folder": row["device_folder"]}
        if row["agent_decision"]:
            photo["archive"] = {**json.loads(row["agent_decision"]), "path": row["agent_path"]}
        photo["topics"] = [value for value in row["topics"].split("|") if value and value != "screenshot"]
        if row["screenshot"]:
            photo["topics"].append("screenshot")
        if row["trip"]:
            photo["topics"].append("travel")
            photo["trip"] = {"id": row["trip"], "start": row["trip_start"], "end": row["trip_end"]}
        photo["analysisStatus"] = row["analysis_status"]
        reasons = []
        if row["source_count"] > 1:
            reasons.append(f"收到 {row['source_count']} 个不同文件名的相同内容。请先确认手机上是否各有一份。")
        if row["expires"] and row["expires"] < today:
            reasons.append(f"图中文字疑似标注「{row['expiry_label']} {row['expires']}」，日期已过，请核对原图。")
        if row["state"] == "retire" and photo.get("archive", {}).get("asset") == "retire":
            reasons.append(photo["archive"]["reason"])
            proof = photo["archive"].get("retirementEvidence")
            if proof:
                reasons.append(f"图中文字证据「{proof['quote']}」。")
        photo["candidate"] = row["state"] == "retire" or (not row["manual_state"] and row["state"] != "permanent" and bool(reasons))
        photo["advice"] = "cleanup" if photo["candidate"] else "keep"
        photo["reasons"] = reasons
        path = self.original_path(row)
        try:
            if path.is_file():
                info = path.stat()
                photo.update(size=info.st_size, stored=info.st_mtime)
        except OSError:
            pass
        return photo

    def detail(self, row):
        photo = self.describe(row, date.today().isoformat())
        with self.connect() as db:
            photo["sources"] = [source[0] for source in db.execute("SELECT name FROM photo_sources WHERE digest = ? ORDER BY name LIMIT 20", (row["digest"],))]
        photo["ocrText"] = row["ocr_text"] if row["ocr_text"] else None
        photo["ocrStatus"] = "done" if row["ocr_text"] is not None else "pending"
        photo["expiry"] = row["expires"]

        if row["analysis_status"] in {"classified", "metadata"}:
            photo.update(taken=row["taken"], hasLocation=row["latitude"] is not None)
        elif Image and "size" in photo:
            try:
                with Image.open(self.original_path(row)) as image:
                    taken, latitude, _ = photo_metadata(image)
                    photo.update(taken=taken, hasLocation=latitude is not None)
            except (OSError, ValueError, SyntaxError, TypeError, Image.DecompressionBombError):
                pass
        return photo

    def set_state(self, digest, state):
        with self.connect() as db, db:
            db.execute("""INSERT INTO photo_reviews (digest, state) VALUES (?, ?)
                ON CONFLICT(digest) DO UPDATE SET state = excluded.state""", (digest, state))

    def save_text(self, digest, text):
        text = normalize_ocr_text(text)
        expiry, label = expiry_from_text(text)
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT ocr_text FROM photo_reviews WHERE digest = ?", (digest,)).fetchone()
            db.execute("""INSERT INTO photo_reviews (digest, ocr_text, expires, expiry_label) VALUES (?, ?, ?, ?)
                ON CONFLICT(digest) DO UPDATE SET ocr_text = excluded.ocr_text, expires = excluded.expires,
                expiry_label = excluded.expiry_label""", (digest, text, expiry, label))
            if ocr_album_title(text) != ocr_album_title(previous[0] if previous else None):
                archived = db.execute("SELECT decision FROM photo_archive WHERE digest = ?", (digest,)).fetchone()
                if archived and not json.loads(archived[0]).get("topicConfirmed"):
                    db.execute("UPDATE photo_archive SET filed_as = NULL WHERE digest = ?", (digest,))

    def scan_queue(self, device=""):
        with self.connect() as db:
            photos = db.execute(f"""SELECT p.digest, p.name, {STORAGE_FIELDS} {PHOTO_FROM}
                WHERE {VISIBLE} AND {SCREENSHOT_SQL} AND r.ocr_text IS NULL AND (? = '' OR COALESCE(s.device, 'unknown') = ?)
                ORDER BY p.rowid DESC""", (device, device)).fetchall()
        existing = [row["digest"] for row in photos if self.original_path(row).is_file()]
        return {"ids": existing[:20], "remaining": len(existing)}

    def analysis_pending(self, vision_available):
        with self.connect() as db:
            return db.execute(f"""SELECT p.digest, p.name, {NAME_SCREENSHOT_SQL} AS screenshot, r.ocr_text, {STORAGE_FIELDS} {PHOTO_FROM}
                WHERE {VISIBLE} AND (a.digest IS NULL OR (? AND a.analysis_status = 'metadata')) ORDER BY p.rowid""", (vision_available,)).fetchall()

    def save_analysis(self, digest, status, topics, taken, latitude, longitude):
        encoded = "|" + "|".join(topics) + "|" if topics else ""
        with self.connect() as db, db:
            db.execute("""INSERT INTO photo_analysis (digest, analysis_status, topics, taken, latitude, longitude)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(digest) DO UPDATE SET
                analysis_status = excluded.analysis_status, topics = excluded.topics, taken = excluded.taken,
                latitude = excluded.latitude, longitude = excluded.longitude""", (digest, status, encoded, taken, latitude, longitude))

    def trip_inputs(self):
        with self.connect() as db:
            return db.execute(f"""SELECT a.digest, a.taken, a.latitude, a.longitude, COALESCE(s.device, 'unknown') AS device_id
                {PHOTO_FROM} WHERE {VISIBLE} AND a.taken IS NOT NULL AND a.latitude IS NOT NULL
                ORDER BY a.taken, a.digest""").fetchall()

    def store_trips(self, trips):
        with self.connect() as db, db:
            db.execute("DELETE FROM photo_trips")
            db.execute("UPDATE photo_analysis SET trip = NULL WHERE trip IS NOT NULL")
            for group in trips:
                first = group["first"]
                db.execute("INSERT INTO photo_trips VALUES (?, ?, ?, ?)", (
                    first["digest"], first["taken"], group["last"].isoformat(timespec="seconds"), len(group["members"]),
                ))
                db.executemany("UPDATE photo_analysis SET trip = ? WHERE digest = ?",
                               [(first["digest"], row["digest"]) for row in group["members"]])

    def archive_pending(self):
        with self.connect() as db:
            return db.execute(f"""SELECT p.digest, p.name, r.ocr_text, ar.decision AS agent_decision, ar.path AS agent_path,
                ar.classification_version AS classification_version,
                a.trip, t.started AS trip_start, {STORAGE_FIELDS}
                {PHOTO_FROM} WHERE {VISIBLE} AND (ar.digest IS NULL OR ar.path IS NULL
                    OR ar.filed_as IS NOT ? OR ar.classification_version < ?) ORDER BY p.rowid""",
                (ARCHIVE_LAYOUT, CLASSIFIER_VERSION)).fetchall()

    def review_unsupported_retirements(self):
        today = date.today().isoformat()
        affected = []
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT ar.digest, ar.decision, r.ocr_text FROM photo_archive ar
                LEFT JOIN photo_reviews r USING(digest) WHERE ar.asset = 'retire'""").fetchall()
            for row in rows:
                previous = json.loads(row["decision"])
                checked = verify_retirement(previous, row["ocr_text"], today)
                if checked is not previous:
                    db.execute("UPDATE photo_archive SET asset = ?, decision = ? WHERE digest = ?",
                               (checked["asset"], json.dumps(checked, ensure_ascii=False), row["digest"]))
                    affected.append(row["digest"])
        return affected

    def file_group(self, row, decision, ocr_text):
        photo = dict(row)
        old_album = usable_album(decision.get("album", ""))
        topic = archive_topic(decision["topic"], old_album)
        if photo.get("archive_layout") == PREVIOUS_ARCHIVE_LAYOUT:
            if topic == "人物与生活" and old_album in LEGACY_NATURE_ALBUMS:
                topic = "自然"
            if topic == decision["topic"]:
                album = old_album
                return topic, "" if album == topic else album
        if decision.get("topicConfirmed"):
            album = old_album
            return topic, "" if topic == album else album
        if topic == UNSORTED_TOPIC:
            return topic, ""
        title = ocr_album_title(ocr_text)
        taken = capture_time(photo.get("taken"))
        if not (title or taken):
            return topic, ""

        with self.connect() as db:
            members = db.execute(f"""SELECT ar.album, r.ocr_text, a.taken, a.latitude, a.longitude
                {PHOTO_FROM} WHERE ar.topic = ? AND ar.album <> '' AND ar.filed_as = ?
                AND COALESCE(s.device, 'unknown') = ? AND p.digest <> ? AND {VISIBLE} ORDER BY p.rowid""",
                (topic, ARCHIVE_LAYOUT, photo.get("device_id", UNKNOWN_DEVICE), photo.get("digest", ""))).fetchall()
        names = set()
        best = None
        for member in members:
            if not usable_album(member["album"]):
                continue
            score = album_match(photo, title, taken, member, member["album"] not in names)
            names.add(member["album"])
            if score is not None and (best is None or score < best[0]):
                best = (score, member["album"])
        if best is not None:
            return topic, best[1]

        # A single photo never creates an album. Albums only come from manual
        # choices or from titles that already exist in a group, so OCR noise
        # cannot spawn a folder per screenshot.
        return topic, ""

    def save_archive_decision(self, digest, decision):
        with self.connect() as db, db:
            db.execute("""INSERT INTO photo_archive (digest, topic, album, asset, decision, classification_version)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(digest) DO UPDATE SET topic = excluded.topic, album = excluded.album,
                asset = excluded.asset, decision = excluded.decision, filed_as = NULL,
                classification_version = excluded.classification_version""",
                (digest, decision["topic"], decision["album"], decision["asset"],
                 json.dumps(decision, ensure_ascii=False), decision.get("classifierVersion", CLASSIFIER_VERSION)))

    def save_archive_path(self, digest, path):
        with self.connect() as db, db:
            db.execute("UPDATE photo_archive SET path = ?, filed_as = ? WHERE digest = ?", (path, ARCHIVE_LAYOUT, digest))

    def request_category(self, digest, decision):
        with self.connect() as db, db:
            db.execute("""INSERT INTO photo_archive (digest, topic, album, asset, decision, classification_version)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(digest) DO UPDATE SET topic = excluded.topic, album = excluded.album,
                asset = excluded.asset, decision = excluded.decision, filed_as = NULL,
                classification_version = excluded.classification_version""",
                (digest, decision["topic"], decision["album"], decision["asset"],
                 json.dumps(decision, ensure_ascii=False), CLASSIFIER_VERSION))

    def verify(self, row):
        digest = hashlib.sha256()
        with self.original_path(row).open("rb") as original:
            for chunk in iter(lambda: original.read(256 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest() == self.checksum(row)

    def thumbnail(self, row):
        if not Image:
            return None
        try:
            with Image.open(self.original_path(row)) as original:
                original.draft("RGB", (600, 600))
                photo = ImageOps.exif_transpose(original)
                photo.thumbnail((420, 420))
                buffer = io.BytesIO()
                photo.convert("RGB").save(buffer, "JPEG", quality=83)
                return buffer.getvalue()
        except (OSError, ValueError, SyntaxError, TypeError, Image.DecompressionBombError):
            return None


def recognize_text(script, path):
    command = script.read_text(encoding="ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        env={**os.environ, "LIFEOS_OCR_IMAGE": str(path)},
        capture_output=True, encoding="utf-8", errors="replace", timeout=40,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True,
    )
    return result.stdout.strip()
