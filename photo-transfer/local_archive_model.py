import hashlib
import http.client
import json
import os
import socket
import subprocess
import tempfile
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, urlopen


AGENT_DIR = Path(__file__).resolve().parent / ".archive-agent"
RUNTIME = AGENT_DIR / "llama-b12966"
DEFAULT_MODEL = AGENT_DIR / "Qwen3VL-2B-Instruct-Q4_K_M.gguf"
DEFAULT_PROJECTOR = AGENT_DIR / "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf"
MODEL = Path(os.environ.get("LIFEOS_MODEL", DEFAULT_MODEL)).expanduser()
PROJECTOR = Path(os.environ.get("LIFEOS_MMPROJ", DEFAULT_PROJECTOR)).expanduser()
MODEL_ALIAS = os.environ.get("LIFEOS_MODEL_ALIAS", "lifeos-vision")
CTX_SIZE = os.environ.get("LIFEOS_CTX", "8192")
GPU_LAYERS = os.environ.get("LIFEOS_GPU_LAYERS", "99")
ENGINE = AGENT_DIR / "llama-b12966-bin-win-vulkan-x64.zip"
MODEL_BASE = "https://huggingface.co/Qwen/Qwen3-VL-2B-Instruct-GGUF/resolve/52d6c8ffea26cc873ac5ad116f8631268d7eb503/"
DOWNLOADS = (
    (DEFAULT_MODEL, MODEL_BASE + DEFAULT_MODEL.name + "?download=true", 1107409952, "089d75c52f4b7ffc56ba998ffc50aae89fcafc755f9e7208aacca281dca6c2ae"),
    (DEFAULT_PROJECTOR, MODEL_BASE + DEFAULT_PROJECTOR.name + "?download=true", 445053216, "f9a68fabba69c3b81e153367b2c7521030b0fa8bb0de400c9599c8e6725f9c82"),
    (ENGINE, "https://github.com/ggml-org/llama.cpp/releases/download/b12966/" + ENGINE.name, 38595223, "5803fbd79b68de51b2ad75fa86002807c1d2112c43bba9fe3d4460a0afcbe5ff"),
)
PART_BYTES = 48 * 1024 * 1024


def engine_path():
    return next(RUNTIME.rglob("llama-server.exe"), None)


def installed():
    return MODEL.is_file() and PROJECTOR.is_file() and engine_path() is not None


class LocalVision:
    def __init__(self):
        self.process = None
        self.port = None

    def __enter__(self):
        executable = engine_path()
        if not installed() or not executable:
            raise RuntimeError("The LifeOS archive model is not installed")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        args = [str(executable), "--model", str(MODEL), "--mmproj", str(PROJECTOR), "--alias", MODEL_ALIAS,
                "--host", "127.0.0.1", "--port", str(self.port), "--ctx-size", CTX_SIZE, "--parallel", "1",
                "--jinja", "--n-gpu-layers", GPU_LAYERS, "--offline", "--no-webui"]
        with (AGENT_DIR / "runtime.log").open("wb") as log:
            self.process = subprocess.Popen(args, cwd=executable.parent, stdout=log, stderr=subprocess.STDOUT,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            for _ in range(160):
                if self.process.poll() is not None:
                    break
                try:
                    if self.request("/health", timeout=1).get("status") == "ok":
                        return self
                except (OSError, RuntimeError, http.client.HTTPException):
                    time.sleep(.3)
            raise RuntimeError("Could not start the local vision model; see .archive-agent/runtime.log")
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def request(self, path, payload=None, timeout=180):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            if payload is None:
                connection.request("GET", path)
            else:
                connection.request("POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                   {"Content-Type": "application/json"})
            response = connection.getresponse()
            body = json.loads(response.read(8 * 1024 * 1024))
            if response.status != 200:
                error = body.get("error")
                raise RuntimeError(error.get("message", "Vision request failed") if isinstance(error, dict) else str(error))
            return body
        finally:
            connection.close()


def checksum(file):
    digest = hashlib.sha256()
    for block in iter(lambda: file.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def download_part(url, stage, start, end, length):
    expected = end - start + 1
    for attempt in range(3):
        try:
            request = Request(f"{url}&lifeos_chunk={start}-{uuid.uuid4().hex}", headers={
                "User-Agent": "LifeOS local photo archive", "Range": f"bytes={start}-{end}",
            })
            with urlopen(request, timeout=35) as response, stage.open("r+b") as target:
                if response.status != 206 or response.headers.get("Content-Range") != f"bytes {start}-{end}/{length}":
                    raise RuntimeError("Model server returned an unexpected byte range")
                target.seek(start)
                remaining = expected
                for block in iter(lambda: response.read(min(remaining, 1024 * 1024)), b""):
                    target.write(block)
                    remaining -= len(block)
                if remaining:
                    raise RuntimeError("Model byte range was incomplete")
                return
        except (OSError, RuntimeError):
            if attempt == 2:
                raise


def download(spec):
    destination, url, length, expected = spec
    if destination.is_file() and destination.stat().st_size == length:
        with destination.open("rb") as current:
            if checksum(current) == expected:
                return
    print(f"Downloading {destination.name} ({length / 1e6:.0f} MB)", flush=True)
    with tempfile.NamedTemporaryFile(dir=AGENT_DIR, delete=False, suffix=".download") as file:
        stage = Path(file.name)
        try:
            if length > 100 * 1024 * 1024:
                file.truncate(length)
                file.close()
                with ThreadPoolExecutor(max_workers=5) as pool:
                    parts = [pool.submit(download_part, url, stage, start, min(start + PART_BYTES, length) - 1, length)
                             for start in range(0, length, PART_BYTES)]
                    for part in parts:
                        part.result()
            else:
                with urlopen(Request(url, headers={"User-Agent": "LifeOS local photo archive"}), timeout=60) as response:
                    for block in iter(lambda: response.read(1024 * 1024), b""):
                        if file.tell() + len(block) > length:
                            raise RuntimeError("Download exceeded the expected size")
                        file.write(block)
                file.close()
            with stage.open("rb") as current:
                if stage.stat().st_size != length or checksum(current) != expected:
                    raise RuntimeError(f"Download integrity check failed for {destination.name}")
            stage.replace(destination)
            print(f"Verified {destination.name}", flush=True)
        finally:
            file.close()
            stage.unlink(missing_ok=True)


def install():
    AGENT_DIR.mkdir(exist_ok=True)
    if os.environ.get("LIFEOS_MODEL") or os.environ.get("LIFEOS_MMPROJ"):
        if installed():
            print("Custom LifeOS archive model is ready.")
            return
        raise RuntimeError("Custom LIFEOS_MODEL or LIFEOS_MMPROJ file is missing")
    with ThreadPoolExecutor(max_workers=len(DOWNLOADS)) as pool:
        list(pool.map(download, DOWNLOADS))
    with zipfile.ZipFile(ENGINE) as archive:
        archive.extractall(RUNTIME)
    if not installed():
        raise RuntimeError("Local model installation did not complete")
    print("LifeOS archive agent model is ready.")


if __name__ == "__main__":
    install()
