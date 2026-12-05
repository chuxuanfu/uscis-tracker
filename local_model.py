"""Own a single cloud-disabled Ollama server for the duration of local inference."""

import contextlib
import ctypes
import errno
import hashlib
from functools import lru_cache
from http import client as http_client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import threading
import time

from schemas import REPORT
from tracker import HOME_DATA, PT, atomic_write, dump, stamp, utcnow

MODEL = "qwen4:35b-a3b-nvfp4"
HOST, PORT = "127.0.0.1", 11448
GIB = 2**30
WINDOWS = (8192, 16384)
DEFAULTS = {"enabled": True, "quiet": True, "low_power": "defer", "context": 16384, "max_output": 2048}
OLLAMA_PATHS = (
    str(Path.home() / ".local/opt/qwen4-ollama-0.40.21/ollama"),
    str(HOME_DATA / "Runtime/Ollama.app/Contents/Resources/ollama"),
    "/Applications/Ollama.app/Contents/Resources/ollama",
    str(Path.home() / "Applications/Ollama.app/Contents/Resources/ollama"),
    "/usr/local/bin/ollama", "/opt/homebrew/bin/ollama",
)


def mlx_supported(total_bytes=None):
    if os.uname().machine != "arm64":
        return False
    if total_bytes is None:
        total_bytes = memory_sample()["total_bytes"]
    return isinstance(total_bytes, int) and total_bytes >= 48 * GIB



class InferenceError(Exception):
    def __init__(self, code, message, usage=None):
        super().__init__(message)
        self.code = code
        self.usage = usage or {}


def settings(raw=None):
    # Retain an existing pause. Any legacy model or cloud selection migrates to the fixed local model.
    raw = raw if isinstance(raw, dict) else {}
    result = DEFAULTS | {key: raw[key] for key in DEFAULTS if key in raw}
    if raw.get("backend") == "off":
        result["enabled"] = False
    return result


def command(args, timeout=4):
    try:
        completed = subprocess.run(args, capture_output=True, timeout=timeout, check=False, text=True)
        return completed.stdout if completed.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def memory_sample():
    output = command(["/usr/bin/memory_pressure", "-Q"])
    capacity = re.search(r"system has (\d+)", output)
    percent = re.search(r"free percentage:\s*(\d+)%", output)
    level_text = command(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip()
    level = int(level_text) if level_text.isdecimal() else None
    capacity = int(capacity[1]) if capacity else None
    percent = int(percent[1]) if percent else None
    pages_text = command(["/usr/bin/vm_stat"])
    page_match = re.search(r"page size of (\d+) bytes", pages_text)
    page_size = int(page_match[1]) if page_match else 0
    pages = {name: int(count) for name, count in re.findall(r"^Pages ([^:\n]+):\s*(\d+)\.", pages_text, re.M)}
    free = page_size * (pages.get("free", 0) + pages.get("speculative", 0)) if page_size and "free" in pages else None
    available = free + page_size * pages.get("inactive", 0) if free is not None else None
    return {"total_bytes": capacity, "pressure_free_percent": percent, "pressure_level": level,
            "estimated_reclaimable_bytes": available,
            "system_used_proxy_bytes": capacity - free if capacity and free is not None else None}


def memory_ok(sample, model_bytes=None):
    level, percent = sample["pressure_level"], sample["pressure_free_percent"]
    if (level is not None and level > 1) or (percent is not None and percent < 24):
        raise InferenceError("memory", "系统内存压力升高，已停止或延后推理。")
    if level is None and percent is None:
        raise InferenceError("memory_unavailable", "无法读取 macOS 内存压力，已延后模型加载。")
    if model_bytes:
        reserve = model_bytes + 8 * GIB
        total, estimate = sample["total_bytes"], sample["estimated_reclaimable_bytes"]
        if (total is not None and total < reserve) or (estimate is not None and estimate < reserve and percent is not None and percent < 48):
            raise InferenceError("memory", "安装的模型和当前上下文需要更多统一内存余量。")


@lru_cache(maxsize=1)
def chip():
    try:
        hardware = json.loads(command(["/usr/sbin/system_profiler", "SPHardwareDataType", "-json"], timeout=8))
        return hardware["SPHardwareDataType"][0].get("chip_type", "未知")
    except (ValueError, KeyError, IndexError):
        return "未知"


def low_power():
    output = command(["/usr/bin/pmset", "-g"])
    value = re.search(r"^\s*lowpowermode\s+(\d+)", output, re.M | re.I)
    # A value of 1 is the active Low Power setting; other modes vary by hardware.
    return int(value[1]) == 1 if value else None


def model_inventory():
    path = Path(os.environ.get("OLLAMA_MODELS", str(Path.home() / ".ollama/models"))).expanduser()
    manifest = next((path / "manifests" / registry / "library/qwen4/35b-a3b-nvfp4"
                     for registry in ("registry.ollama.ai", "registry.ollama.com", "ollama.com")
                     if (path / "manifests" / registry / "library/qwen4/35b-a3b-nvfp4").is_file()), None)
    info = {"name": MODEL, "installed": False, "bytes": None, "quantization": "4-bit 系列（待本机核实）",
            "format": "MLX / safetensors", "model_path": str(path)}
    if not manifest:
        return info
    try:
        index = json.loads(manifest.read_bytes())
        layers = [index["config"], *index["layers"]]
        if not any(row["mediaType"].endswith(".tensor") for row in layers):
            return info | {"error": "该本地标签与 MLX safetensors 清单不符。"}
        unique = {row["digest"]: row for row in layers}
        total = 0
        labels = []
        for digest, row in unique.items():
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                return info | {"error": "模型清单格式无效。"}
            blob = path / "blobs" / digest.replace(":", "-")
            if blob.stat().st_size != row["size"]:
                return info | {"error": "模型文件未下载完整。"}
            total += row["size"]
            if row["size"] <= 100000 and row["mediaType"].endswith((".json", ".config", "+json")):
                try:
                    hints = json.loads(blob.read_bytes())
                except (ValueError, UnicodeError):
                    continue
                if isinstance(hints, dict):
                    for key in ("quantization", "quantization_config", "file_type"):
                        value = hints.get(key)
                        if value is not None:
                            labels.append(dump(value))
        facts = " ".join(labels).upper()
        if "NVFP4" in facts:
            quant = "NVFP4（可含混合精度层）"
        elif re.search(r'"BITS":4\b|INT4|Q4', facts):
            quant = "4-bit（可含混合精度层）"
        else:
            quant = "MLX 量化细节见模型元数据"
        return info | {"installed": True, "bytes": total, "quantization": quant,
                       "digest": hashlib.sha256(manifest.read_bytes()).hexdigest()}
    except (KeyError, OSError, TypeError, ValueError):
        return info | {"error": "模型清单或模型文件未完成。"}


def diagnostics(storage, scan=True):
    info = model_inventory()
    location = Path(info["model_path"])
    while not location.exists() and location != location.parent:
        location = location.parent
    report = {**info, "disk_free_bytes": shutil.disk_usage(location).free,
              "architecture": os.uname().machine, "stored": str(storage)}
    if scan:
        report.update(memory_sample(), chip=chip(), system_low_power=low_power())
        report["can_use_mlx"] = mlx_supported(report["total_bytes"])
    try:
        current = json.loads((storage / "ai-runtime.json").read_text())
        pid = current.get("pid")
        if current.get("running") and isinstance(pid, int):
            try:
                os.kill(pid, 0)
            except OSError:
                current = {"running": False}
        report["runtime"] = current
    except (OSError, ValueError):
        report["runtime"] = {"running": False}
    return report


def policy(config, *, automatic, when=None):
    when = (when or utcnow()).astimezone(PT)
    if automatic and config["quiet"] and (when.hour >= 22 or when.hour < 7):
        raise InferenceError("quiet", "夜间静音时段，深度报告等待白天。")
    current = low_power()
    if automatic and config["low_power"] == "defer" and current:
        raise InferenceError("low_power", "macOS 低电量模式中，自动深度分析已延后。")
    if config["low_power"] == "compact" or current:
        return min(config["context"], 8192), min(config["max_output"], 1200)
    return config["context"], config["max_output"]


def connection(method, path, payload=None, timeout=2):
    # A fixed loopback TCP peer. HTTPConnection does not use proxies or follow redirects.
    http = http_client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        http.request(method, path, body=None if payload is None else dump(payload).encode(),
                     headers={"Accept": "application/json", "Content-Type": "application/json"})
        response = http.getresponse()
        if response.status != 200:
            raise InferenceError("ollama_http", f"Ollama 返回 HTTP {response.status}。")
        return http, response
    except BaseException:
        http.close()
        raise


def local_json(path, payload=None, timeout=2):
    http, response = connection("GET" if payload is None else "POST", path, payload, timeout)
    with contextlib.closing(http), contextlib.closing(response):
        raw = response.read(2**20 + 1)
        if len(raw) > 2**20:
            raise InferenceError("protocol", "Ollama 元数据响应超出限制。")
        return json.loads(raw)


def probe_port():
    try:
        with socket.create_connection((HOST, PORT), timeout=.6):
            return True
    except OSError as error:
        if isinstance(error, PermissionError) or error.errno in {errno.EPERM, errno.EACCES}:
            raise InferenceError("loopback_denied", "当前执行会话禁止访问 127.0.0.1:11448。") from None
        if error.errno == errno.ECONNREFUSED:
            return False
        raise InferenceError("loopback", "无法检查临时 Ollama 本机端口。") from None


def owned_listener(pid):
    output = command(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-iTCP:11448", "-sTCP:LISTEN", "-Fn"])
    return f"n{HOST}:{PORT}" in output.splitlines()


class UsageV2(ctypes.Structure):
    # Darwin's struct rusage_info_v2, with memory footprint at the eighth UInt64.
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("counters", ctypes.c_uint64 * 18)]


@lru_cache(maxsize=1)
def libproc():
    try:
        api = ctypes.CDLL("/usr/lib/libproc.dylib")
        api.proc_pid_rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        api.proc_listchildpids.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
        return api
    except (OSError, AttributeError):
        return None


def footprint(pid):
    native = libproc()
    if native is None:
        return None
    pids, visited = [pid], set()
    total, counted = 0, False
    while pids and len(visited) < 64:
        current = pids.pop()
        if current <= 0 or current in visited:
            continue
        visited.add(current)
        sample = UsageV2()
        if native.proc_pid_rusage(current, 2, ctypes.byref(sample)) == 0:
            total += sample.counters[7]
            counted = True
        children = (ctypes.c_int * 48)()
        native.proc_listchildpids(current, children, ctypes.sizeof(children))
        pids.extend(child for child in children if child > 0)
    return total if counted else None


def greater(old, new):
    return max(old or 0, new) if isinstance(new, (int, float)) else old


class Ollama:
    def __init__(self, storage, *, telemetry=True, quiet_automatic=False):
        self.quiet_automatic = quiet_automatic
        self.storage = Path(storage)
        self.telemetry = telemetry
        self.info = None
        self.process = None
        self.version = None
        self.cold_service_s = None
        self.previous_signals = {}

    def live(self, **values):
        if self.telemetry:
            state = {"running": self.process is not None and self.process.poll() is None,
                     "pid": os.getpid(), "updated": stamp(), **values}
            atomic_write(self.storage / "ai-runtime.json", dump(state).encode())

    def __enter__(self):
        memory = memory_sample()
        if not mlx_supported(memory["total_bytes"]):
            raise InferenceError("unsupported_hardware", "本地 Qwen MLX 需要 Apple Silicon 和至少 48 GiB 统一内存。")
        self.info = model_inventory()
        if not self.info["installed"]:
            raise InferenceError("missing_model", self.info.get("error", f"本机尚未安装 {MODEL}。"))
        memory_ok(memory, self.info["bytes"])
        binary = next((option for option in OLLAMA_PATHS if os.access(option, os.X_OK)), None)
        if not binary:
            raise InferenceError("missing_ollama", "没有找到本机 Ollama。")
        if probe_port():
            raise InferenceError("busy", "11448 已被另一服务占用。请等待现有 Tracker 推理完成。")
        started = time.monotonic()
        environment = {key: os.environ[key] for key in ("HOME", "USER", "PATH", "TMPDIR", "LANG") if key in os.environ}
        environment.update({
            "OLLAMA_MODELS": self.info["model_path"], "OLLAMA_HOST": f"{HOST}:{PORT}", "OLLAMA_NO_CLOUD": "1",
            "OLLAMA_KEEP_ALIVE": "0", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1",
            "OLLAMA_MAX_QUEUE": "1", "OLLAMA_NOPRUNE": "1", "OLLAMA_DEBUG": "0",
        })
        try:
            self.process = subprocess.Popen([binary, "serve"], env=environment, start_new_session=True,
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if threading.current_thread() is threading.main_thread():
                def interrupted(signum, frame):
                    raise InferenceError("interrupted", "本机推理收到退出信号。")
                for kind in (signal.SIGINT, signal.SIGTERM):
                    self.previous_signals[kind] = signal.signal(kind, interrupted)
            self.live(phase="启动本机 Ollama")
            deadline = started + 20
            while time.monotonic() < deadline and self.process.poll() is None:
                if owned_listener(self.process.pid):
                    try:
                        version = local_json("/api/version")
                        self.version = version.get("version")
                        if self.version:
                            self.cold_service_s = round(time.monotonic() - started, 3)
                            return self
                    except (OSError, http_client.HTTPException, ValueError, InferenceError):
                        pass
                time.sleep(.3)
            raise InferenceError("launch", "本机 Ollama 未启动，或无法确认服务监听仅在本机。")
        except OSError:
            self.stop()
            raise InferenceError("launch", "无法启动本机 Ollama 进程。") from None
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self.process:
            process, self.process = self.process, None
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=4)
        for kind, handler in self.previous_signals.items():
            signal.signal(kind, handler)
        self.previous_signals.clear()
        self.live(phase="已卸载")

    def __exit__(self, *args):
        self.stop()

    def chat(self, prompt, context, output):
        if not self.process or self.process.poll() is not None:
            raise InferenceError("interrupted", "本机推理进程已退出。")
        memory_ok(memory_sample(), self.info["bytes"])
        pid = self.process.pid
        baseline = memory_sample()
        metrics = {
            "ollama_version": self.version, "model_digest": self.info["digest"], "model_file_bytes": self.info["bytes"],
            "context": context, "max_output": output, "service_start_s": self.cold_service_s,
            "host_baseline_used_proxy_bytes": baseline["system_used_proxy_bytes"],
            "host_peak_used_proxy_bytes": baseline["system_used_proxy_bytes"],
            "process_peak_footprint_bytes": footprint(pid), "ollama_peak_resident_bytes": None,
            "ollama_peak_gpu_bytes": None, "runtime_context": None, "runtime_quantization": None,
        }
        stop_sampling = threading.Event()
        cancellation = []
        started = time.monotonic()

        def watch():
            while not stop_sampling.wait(.85):
                memory = memory_sample()
                memory_peak = memory["system_used_proxy_bytes"]
                footprint_peak = footprint(pid)
                load = []
                try:
                    memory_ok(memory)
                    if self.quiet_automatic and (utcnow().astimezone(PT).hour >= 22 or utcnow().astimezone(PT).hour < 7):
                        raise InferenceError("quiet", "已进入夜间静音时段，深度报告等待白天。")
                    if time.monotonic() - started > 330:
                        raise InferenceError("interrupted", "推理超出单次运行时限。")
                except InferenceError as error:
                    cancellation.append(error)
                    with contextlib.suppress(OSError):
                        os.killpg(pid, signal.SIGTERM)
                    return
                try:
                    load = local_json("/api/ps", timeout=.6).get("models") or []
                except (OSError, http_client.HTTPException, ValueError, InferenceError):
                    pass
                model_row = next((row for row in load if row.get("name") == MODEL or row.get("model") == MODEL), {})
                metrics["host_peak_used_proxy_bytes"] = greater(metrics["host_peak_used_proxy_bytes"], memory_peak)
                metrics["process_peak_footprint_bytes"] = greater(metrics["process_peak_footprint_bytes"], footprint_peak)
                metrics["ollama_peak_resident_bytes"] = greater(metrics["ollama_peak_resident_bytes"], model_row.get("size"))
                metrics["ollama_peak_gpu_bytes"] = greater(metrics["ollama_peak_gpu_bytes"], model_row.get("size_vram"))
                for key, value in (("runtime_context", model_row.get("context_length")),
                                   ("runtime_quantization", (model_row.get("details") or {}).get("quantization_level"))):
                    if value:
                        metrics[key] = value
                try:
                    self.live(phase="正在生成", elapsed_s=round(time.monotonic() - started, 2),
                              process_bytes=footprint_peak, gpu_bytes=model_row.get("size_vram"))
                except OSError:
                    pass

        monitor = threading.Thread(target=watch, daemon=True)
        monitor.start()
        chunks, done, first = [], None, None
        received_bytes = 0
        payload = {
            "model": MODEL, "messages": [{"role": "user", "content": prompt}], "stream": True,
            "think": False, "format": REPORT, "keep_alive": 0,
            "options": {"num_ctx": context, "num_predict": output, "temperature": 0.1, "seed": 38},
        }
        try:
            http, response = connection("POST", "/api/chat", payload, timeout=180)
            with contextlib.closing(http), contextlib.closing(response):
                while raw := response.readline(2**20):
                    event = json.loads(raw)
                    if event.get("error"):
                        raise InferenceError("generation", "本机模型返回推理错误。")
                    chunk = event.get("message", {}).get("content", "")
                    if isinstance(chunk, str) and chunk:
                        first = first or time.monotonic()
                        received_bytes += len(chunk.encode())
                        if received_bytes > 2**20:
                            raise InferenceError("generation", "本机模型报告超过输出限制。")
                        chunks.append(chunk)
                    if event.get("done") is True:
                        done = event
                        break
        except InferenceError:
            if not cancellation:
                raise
        except (OSError, http_client.HTTPException, ValueError) as error:
            if not cancellation:
                raise InferenceError("interrupted", f"本机推理连接中断（{type(error).__name__}）。") from None
        finally:
            stop_sampling.set()
            monitor.join()
        if cancellation:
            raise cancellation[0]
        if not done or not chunks:
            raise InferenceError("interrupted", "本机推理未正常返回报告。")
        ended = time.monotonic()
        duration = done.get("eval_duration")
        count = done.get("eval_count")
        metrics.update({
            "first_token_s": round(first - started, 3), "wall_s": round(ended - started, 3),
            "model_load_s": round(done["load_duration"] / 1e9, 3) if done.get("load_duration") is not None else None,
            "input_tokens": done.get("prompt_eval_count"), "output_tokens": count,
            "output_tokens_s": round(count * 1e9 / duration, 2) if isinstance(count, int) and duration else None,
        })
        resident = None
        for _ in range(20):
            try:
                resident = local_json("/api/ps", timeout=.7).get("models") or []
            except (OSError, http_client.HTTPException, ValueError, InferenceError):
                resident = None
            if resident == []:
                break
            time.sleep(.15)
        metrics["confirmed_unloaded"] = resident == []
        metrics["release_s"] = round(time.monotonic() - ended, 3) if resident == [] else None
        metrics["after_process_footprint_bytes"] = footprint(pid)
        metrics["after_host_used_proxy_bytes"] = memory_sample()["system_used_proxy_bytes"]
        if resident != []:
            # The caller's context manager terminates this owned server and its runner.
            raise InferenceError("unload", "模型未在时限内卸载，已结束本机 Ollama 进程。", metrics)
        if done.get("done_reason") == "length":
            raise InferenceError("output_limit", "模型达到输出上限，未保存不完整的报告。", metrics)
        return "".join(chunks), metrics
