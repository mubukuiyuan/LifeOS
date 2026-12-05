import logging
import math
import os
import subprocess
import sys
from datetime import datetime, timedelta
from threading import Event, Lock, Thread

from setup_classifier import CLASSIFIER_DIR, MODEL_FILES, RUNTIME

if RUNTIME.is_dir():
    sys.path.append(str(RUNTIME))

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = ImageOps = None


PROMPTS = {
    "person": ("a photograph of a person looking at the camera", "a portrait photo of a human", "a group photo of people",
               "a photo showing a human being", "a photograph of a person standing outdoors"),
    "pet": ("a photograph of a pet dog", "a photograph of a pet cat", "a photograph of a family pet"),
    "landscape": ("a photograph of a natural landscape", "a scenic photograph of mountains, trees or a lake",
                  "a landscape photo of a beach, a coastline, or the sea", "a wide view of scenery at sunset"),
    "screenshot": ("a screenshot of a smartphone app screen with text", "a screenshot of a website or a chat conversation",
                   "a screenshot of a phone screen showing text and buttons"),
    "other": ("a photograph of food or a meal", "a photograph of a product or a household object", "a photograph of a car",
              "a photograph of a printed document", "a photograph of a building", "a photograph of a room", "a photograph of wildlife"),
}
LOGGER = logging.getLogger(__name__)


class ClipClassifier:
    def __init__(self):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        self.mean = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
        self.std = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(4, os.cpu_count() or 1)
        self.vision = ort.InferenceSession(str(CLASSIFIER_DIR / "vision_model_quantized.onnx"), options, providers=["CPUExecutionProvider"])
        text = ort.InferenceSession(str(CLASSIFIER_DIR / "text_model_quantized.onnx"), options, providers=["CPUExecutionProvider"])
        tokenizer = Tokenizer.from_file(str(CLASSIFIER_DIR / "tokenizer.json"))
        tokenizer.enable_padding(pad_id=49407, pad_token="<|endoftext|>")
        encodings = tokenizer.encode_batch([item for prompts in PROMPTS.values() for item in prompts])
        lookup = {"input_ids": np.array([part.ids for part in encodings], dtype=np.int64),
                  "attention_mask": np.array([part.attention_mask for part in encodings], dtype=np.int64)}
        features = text.run(["text_embeds"], {item.name: lookup[item.name] for item in text.get_inputs()})[0]
        self.text_embeddings = features / np.linalg.norm(features, axis=1, keepdims=True)

    def scores(self, image):
        np = self.np
        pixels = ImageOps.fit(image.convert("RGB"), (224, 224), method=Image.Resampling.BICUBIC)
        normalized = (np.asarray(pixels, dtype=np.float32) / 255 - self.mean) / self.std
        features = self.vision.run(["image_embeds"], {"pixel_values": normalized.transpose(2, 0, 1)[None, ...]})[0][0]
        similarities = self.text_embeddings @ (features / np.linalg.norm(features))
        scores = {}
        offset = 0
        for kind, prompts in PROMPTS.items():
            scores[kind] = float(similarities[offset:offset + len(prompts)].max())
            offset += len(prompts)
        return scores

    def classify(self, image):
        scores = self.scores(image)
        highest = max(scores.values())
        limits = {"person": 0.205, "pet": 0.23, "landscape": 0.23}
        if scores["screenshot"] == highest and highest >= 0.23:
            return ["screenshot"]
        return [name for name, minimum in limits.items()
                if scores[name] >= minimum and scores[name] >= highest - 0.024 and scores[name] >= scores["other"] + 0.004]


def photo_metadata(image):
    exif = image.getexif()
    taken = None
    original = exif.get_ifd(34665).get(36867) or exif.get(36867)
    if isinstance(original, str):
        try:
            taken = datetime.strptime(original.strip("\x00"), "%Y:%m:%d %H:%M:%S").isoformat(timespec="seconds")
        except ValueError:
            pass
    gps = exif.get_ifd(34853)
    try:
        latitude = coordinate(gps[2], gps[1], ("N", "S"))
        longitude = coordinate(gps[4], gps[3], ("E", "W"))
        if abs(latitude) <= 90 and abs(longitude) <= 180 and (latitude or longitude):
            return taken, latitude, longitude
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        pass
    return taken, None, None


def coordinate(parts, direction, directions):
    if isinstance(direction, bytes):
        direction = direction.decode("ascii")
    if direction not in directions:
        raise ValueError("Invalid GPS direction")
    degrees, minutes, seconds = map(float, parts)
    result = degrees + minutes / 60 + seconds / 3600
    return -result if direction == directions[1] else result


def distance_km(lat_a, lon_a, lat_b, lon_b):
    a, b = math.radians(lat_a), math.radians(lat_b)
    angle = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(math.radians(lon_b - lon_a) / 2) ** 2
    return 12742 * math.asin(math.sqrt(min(1, max(0, angle))))


def group_trips(rows):
    groups = []
    active = []
    for row in rows:
        timestamp = datetime.fromisoformat(row["taken"])
        active = [group for group in active if timestamp - group["last"] <= timedelta(days=3)
                  and timestamp - group["start"] <= timedelta(days=14)]
        nearby = [group for group in active
                  if row["device_id"] == group["first"]["device_id"]
                  and distance_km(row["latitude"], row["longitude"], group["first"]["latitude"], group["first"]["longitude"]) <= 55]
        if nearby:
            group = min(nearby, key=lambda item: distance_km(row["latitude"], row["longitude"], item["first"]["latitude"], item["first"]["longitude"]))
            group["last"] = timestamp
            group["members"].append(row)
        else:
            group = {"first": row, "start": timestamp, "last": timestamp, "members": [row]}
            active.append(group)
            groups.append(group)

    return [group for group in groups if len(group["members"]) >= 2 and group["last"] - group["start"] >= timedelta(minutes=30)]


class AutoAnalysis:
    def __init__(self, library, ocr_lock, recognize, on_batch=None):
        self.library = library
        self.ocr_lock = ocr_lock
        self.recognize = recognize
        self.on_batch = on_batch
        self.wake = Event()
        self.stop = Event()
        self.lock = Lock()
        self.status = {"model": "loading", "working": True, "total": 0, "processed": 0, "skipped": 0}
        self.thread = Thread(target=self.run, daemon=True, name="LifeOS photo analysis")

    def start(self):
        self.wake.set()
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()

    def schedule(self):
        self.wake.set()

    def snapshot(self):
        with self.lock:
            return dict(self.status)

    def update(self, **values):
        with self.lock:
            self.status.update(values)

    def run(self):
        classifier = None
        model_state = "unavailable"
        if Image and all((CLASSIFIER_DIR / item.rsplit("/", 1)[-1]).is_file() for item, _, _ in MODEL_FILES):
            try:
                classifier = ClipClassifier()
                model_state = "ready"
            except Exception as exc:
                LOGGER.warning("Could not load the local image classifier: %s", exc)
        self.update(model=model_state)
        rebuild_trips = True

        while not self.stop.is_set():
            self.wake.wait()
            self.wake.clear()
            if self.stop.is_set():
                break
            try:
                pending = self.library.analysis_pending(classifier is not None)
                rebuild_trips = rebuild_trips or bool(pending)
                self.update(working=rebuild_trips, total=len(pending), processed=0, skipped=0, error=False)
                skipped = 0
                for index, row in enumerate(pending, 1):
                    if self.stop.is_set():
                        return
                    skipped += int(not self.analyze(row, classifier))
                    self.update(processed=index, skipped=skipped)
                if rebuild_trips:
                    self.library.store_trips(group_trips(self.library.trip_inputs()))
                    rebuild_trips = False
            except Exception:
                LOGGER.exception("Photo analysis did not finish")
                self.update(error=True)
            finally:
                self.update(working=False)
                if self.on_batch and not self.stop.is_set():
                    self.on_batch()

    def analyze(self, row, classifier):
        path = self.library.original_path(row)
        labels = ["screenshot"] if row["screenshot"] else []
        taken = latitude = longitude = None
        status = "metadata"
        try:
            if not self.library.verify(row):
                self.library.save_analysis(row["digest"], "unreadable", (), None, None, None)
                return False
            if Image:
                with Image.open(path) as image:
                    taken, latitude, longitude = photo_metadata(image)
                    if classifier and not labels:
                        labels = classifier.classify(ImageOps.exif_transpose(image))
                    if classifier:
                        status = "classified"
        except (FileNotFoundError, PermissionError):
            status = "missing"
        except Exception as exc:
            LOGGER.warning("Could not analyze %s: %s", row["digest"][:10], exc)
            status = "unreadable"

        if "screenshot" in labels and row["ocr_text"] is None and status not in {"missing", "unreadable"}:
            try:
                with self.ocr_lock:
                    text = self.recognize(path)
                if self.library.verify(row):
                    self.library.save_text(row["digest"], text)
            except (OSError, subprocess.SubprocessError):
                LOGGER.info("Windows OCR could not read %s", row["digest"][:10])
        self.library.save_analysis(row["digest"], status, labels, taken, latitude, longitude)
        return status in {"classified", "metadata"}
