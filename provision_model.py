"""Install the signed Ollama runtime and fetch the public model, on eligible Macs."""
import argparse
import contextlib
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener

from local_model import GIB, HOST, MODEL, OLLAMA_PATHS, command, mlx_supported, model_inventory
from tracker import HOME_DATA

OLLAMA_VERSION = (0, 40, 19)
OLLAMA_ZIP = "https://github.com/ollama/ollama/releases/download/v0.40.19/Ollama-darwin.zip"
OLLAMA_SHA256 = "86ece905ada3d389e182426a77ac7dc4311c654ce578810be1a7fdfa9b9a3ef0"
OLLAMA_SIGNER = 'identifier "com.electron.ollama" and anchor apple generic and certificate leaf[subject.OU] = "3MU9H2V9Y9"'
RUNTIME = HOME_DATA / "Runtime"
MIN_DOWNLOAD_SPACE = 24 * GIB


def supported_runtime(binary):
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return False
    result = subprocess.run([str(binary), "--version"], capture_output=True, text=True, check=False, timeout=12)
    match = re.search(r"(?:client version is|ollama version(?: is)?)\s+(\d+)\.(\d+)\.(\d+)",
                      result.stdout + result.stderr, re.I)
    return bool(match and tuple(map(int, match.groups())) >= OLLAMA_VERSION)


def install_runtime():
    for pathname in OLLAMA_PATHS:
        binary = Path(pathname)
        if supported_runtime(binary):
            print("Reusing an installed Ollama runtime.", flush=True)
            return binary
    RUNTIME.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = RUNTIME / "Ollama.app"
    if target.exists():
        raise RuntimeError("An incompatible Tracker-managed Ollama.app already exists. Move it aside and rerun the installer.")
    with tempfile.TemporaryDirectory(prefix=".ollama-install-", dir=RUNTIME) as folder:
        work = Path(folder)
        archive = work / "Ollama-darwin.zip"
        print("Downloading the signed Ollama macOS runtime from its official release.", flush=True)
        subprocess.run(["/usr/bin/curl", "--fail", "--show-error", "--location", "--silent", "--retry", "2",
                        "--max-time", "900", "--proto", "=https", "--output", str(archive), OLLAMA_ZIP], check=True)
        checksum = hashlib.sha256()
        with archive.open("rb") as file:
            for chunk in iter(lambda: file.read(2**20), b""):
                checksum.update(chunk)
        if checksum.hexdigest() != OLLAMA_SHA256:
            raise RuntimeError("Ollama download failed its SHA-256 verification.")
        subprocess.run(["/usr/bin/ditto", "-x", "-k", str(archive), str(work / "extracted")], check=True)
        app = work / "extracted/Ollama.app"
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", "-R", OLLAMA_SIGNER, str(app)], check=True)
        app.rename(target)
    return target / "Contents/Resources/ollama"


def pull_model(binary, destination):
    with socket.socket() as reservation:
        reservation.bind((HOST, 0))
        port = reservation.getsockname()[1]
    environment = {**os.environ, "OLLAMA_HOST": f"{HOST}:{port}", "OLLAMA_MODELS": str(destination),
                   "OLLAMA_NO_CLOUD": "1", "OLLAMA_NOPRUNE": "1", "OLLAMA_KEEP_ALIVE": "0",
                   "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1"}
    service = subprocess.Popen([str(binary), "serve"], env=environment, start_new_session=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    direct = build_opener(ProxyHandler({}))
    try:
        deadline = time.monotonic() + 30
        while service.poll() is None and time.monotonic() < deadline:
            listener = command(["/usr/sbin/lsof", "-nP", "-a", "-p", str(service.pid), f"-iTCP:{port}",
                                "-sTCP:LISTEN", "-Fn"])
            if f"n{HOST}:{port}" in listener.splitlines():
                try:
                    with direct.open(f"http://{HOST}:{port}/api/version", timeout=1):
                        break
                except OSError:
                    pass
            time.sleep(.4)
        else:
            raise RuntimeError("The temporary loopback Ollama service did not start.")
        subprocess.run([str(binary), "pull", MODEL], env=environment, check=True, timeout=7200)
    finally:
        with contextlib.suppress(OSError):
            os.killpg(service.pid, signal.SIGTERM)
        try:
            service.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(service.pid, signal.SIGKILL)
            service.wait(timeout=5)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Report eligibility without installing or downloading.")
    args = parser.parse_args()
    if not mlx_supported():
        print("Qwen MLX needs Apple Silicon and 32 GiB RAM. Tracker will use its Python rules.")
        return
    model = model_inventory()
    if args.check:
        print("Apple Silicon and RAM checks passed. Qwen cache: " + ("present" if model["installed"] else "not installed"))
        return
    destination = Path(model["model_path"])
    storage = next(path for path in (destination, *destination.parents) if path.is_dir())
    if not model["installed"] and shutil.disk_usage(storage).free < MIN_DOWNLOAD_SPACE:
        raise RuntimeError("Free at least 24 GiB in the Ollama model volume for the installation.")
    binary = install_runtime()
    if model["installed"]:
        print("Reusing the existing Qwen model cache.", flush=True)
    else:
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        print(f"Downloading {MODEL} (about 18 GB). This can take a while.", flush=True)
        pull_model(binary, destination)
        if not model_inventory()["installed"]:
            raise RuntimeError("The model download did not pass the local manifest check.")
        print("Qwen model is ready.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"Ollama setup could not finish: {message}", file=sys.stderr)
        sys.exit(1)
