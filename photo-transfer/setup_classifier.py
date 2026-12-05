import hashlib
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen


CLASSIFIER_DIR = Path(__file__).resolve().parent / ".classifier"
RUNTIME = CLASSIFIER_DIR / "runtime"
MODEL_URL = "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/6b7c523703ae26e39be4b03774966f8571c7f523/"
MODEL_FILES = (
    ("onnx/vision_model_quantized.onnx", 89117001, "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299"),
    ("onnx/text_model_quantized.onnx", 64504507, "73baab855d406190da9faa498cfedf65f15cf309f4cc7385b7b032e6d08e5c3a"),
    ("tokenizer.json", 2224119, "bc1f77d20440541dd073ebae6f6c401087c7d34e"),
)


def file_digest(file, length, expected, destination=None):
    digest = hashlib.sha256() if len(expected) == 64 else hashlib.sha1(f"blob {length}\0".encode("ascii"))
    total = 0
    for block in iter(lambda: file.read(1024 * 1024), b""):
        total += len(block)
        if total > length:
            raise RuntimeError("Model download exceeded its expected size")
        digest.update(block)
        if destination:
            destination.write(block)
    return digest.hexdigest()


def ensure_model_file(spec):
    relative_path, length, expected = spec
    output = CLASSIFIER_DIR / Path(relative_path).name
    if output.is_file() and output.stat().st_size == length:
        with output.open("rb") as current:
            if file_digest(current, length, expected) == expected:
                return

    print(f"Downloading {output.name} ({length / 1e6:.1f} MB)", flush=True)
    with tempfile.NamedTemporaryFile(dir=CLASSIFIER_DIR, suffix=".download", delete=False) as part:
        staged = Path(part.name)
        try:
            with urlopen(MODEL_URL + relative_path + "?download=true", timeout=35) as response:
                actual = file_digest(response, length, expected, part)
            if part.tell() != length or actual != expected:
                raise RuntimeError(f"Download verification failed for {output.name}")
            part.close()
            os.replace(staged, output)
        finally:
            part.close()
            staged.unlink(missing_ok=True)


def install_runtime():
    command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir",
               "--target", str(RUNTIME), "onnxruntime==1.23.2", "tokenizers==0.22.1", "Pillow>=10"]
    subprocess.run(command, check=True)


def main():
    CLASSIFIER_DIR.mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=len(MODEL_FILES) + 1) as pool:
        models = [pool.submit(ensure_model_file, item) for item in MODEL_FILES]
        runtime = pool.submit(install_runtime)
        for task in [*models, runtime]:
            task.result()
    print("LifeOS classification is ready. Restart the receiver to use it.")


if __name__ == "__main__":
    main()
