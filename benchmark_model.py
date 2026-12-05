"""Measure this Mac with a saved, synthetic six-response USCIS fixture."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import time

from intelligence import analyze_with, evidence_packet
from local_model import DEFAULTS, InferenceError, MODEL, Ollama, command, diagnostics, memory_sample, probe_port
from tracker import HOME_DATA, Tracker, atomic_write, dump, stamp

FORMS = ("I-485", "I-765", "I-131")


def fixture(root):
    cases, batches = [], [[], []]
    for index, form in enumerate(FORMS):
        receipt = f"IOE00000000{index + 1:02d}"
        cases.append({"form": form, "receipt": receipt, "submitted": "2026-09-01", "baseline": {
            "updatedAtTimestamp": "2026-10-01T18:03:02.000Z", "statusTitle": "Case Was Received", "jurisdiction": "NBC",
        }})
        event = {"eventId": "bench-a", "eventCode": "IAF", "eventTimestamp": "2026-09-01T18:03:02.000Z"}
        original = [
            {"events": [event], "actionRequired": False, "closed": False, "notices": [],
             "updatedAtTimestamp": "2026-10-01T18:03:02.000Z", "submissionDate": "2026-09-01"},
            {"statusTitle": "Case Was Received", "jurisdiction": "NBC", "currentActionCode": "IAF",
             "historicalCaseStatuses": [{"date": "09-01-2026", "statusTitle": "Case Was Received"}]},
        ]
        at = f"2026-10-02T18:03:0{index + 3}.000Z"
        changed = [
            {**original[0], "updatedAtTimestamp": at,
             "events": [event, {"eventId": "bench-b", "eventCode": ("FTA0", "FTA0", "IMAG")[index],
                                "eventTimestamp": at}], "ackedByAdjudicatorAndCms": True},
            {**original[1], "jurisdiction": "NSC" if index == 2 else "NBC",
             "statusTitle": "Biometrics Appointment Was Scheduled" if index == 2 else "USCIS Is Currently Processing the Case",
             "currentActionCodeDate": at},
        ]
        for sequence, group in enumerate((original, changed)):
            for source, row in zip(("account-detail", "account-status"), group):
                file = root / f"{form}-{source}-{sequence}.json"
                file.write_text(dump({"data": {**row, "receiptNumber": receipt, "formType": form}}))
                batches[sequence].append((file.read_bytes(), source, None, None))
    file = root / "cases.json"
    file.write_text(dump(cases))
    app = Tracker(root / "fixture-data", file, notify_fn=lambda *args: False)
    started = time.monotonic()
    app.run("import", imports=batches[0])
    result = app.run("import", imports=batches[1])
    return app, result["run"], round(time.monotonic() - started, 3)


def offline():
    try:
        result = subprocess.run(["/usr/sbin/scutil", "--nwi"], capture_output=True, text=True, timeout=6, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    output = result.stdout
    if result.returncode != 0 or "registration failed" in output + result.stderr:
        return False
    summary = [line.split(":", 1)[1].strip() for line in output.splitlines() if line.strip().startswith("Network interfaces:")]
    return bool(output) and (summary == [""] or "No network information" in output)


def app_running(name):
    value = command(["/usr/bin/lsappinfo", "find", "name=" + name])
    return any(line.startswith("ASN:") or line.strip().startswith("0x") for line in value.splitlines())


def stats(rows):
    values = {}
    for key in ("model_load_s", "first_token_s", "wall_s", "full_analysis_s", "output_tokens_s", "input_tokens", "output_tokens",
                "process_peak_footprint_bytes", "ollama_peak_resident_bytes", "ollama_peak_gpu_bytes",
                "host_peak_used_proxy_bytes", "after_process_footprint_bytes", "after_host_used_proxy_bytes", "release_s"):
        series = [row[key] for row in rows if isinstance(row.get(key), (int, float))]
        if series:
            values[key] = {"first": series[0], "median": statistics.median(series), "max": max(series)}
    for key in ("after_process_footprint_bytes", "after_host_used_proxy_bytes"):
        series = [row[key] for row in rows if isinstance(row.get(key), (int, float))]
        if len(series) >= 20:
            values[key]["last_10_minus_first_10_median_bytes"] = statistics.median(series[-10:]) - statistics.median(series[:10])
    return values


def run(args):
    host = diagnostics(HOME_DATA)
    host.pop("stored", None)
    host.pop("model_path", None)
    host.pop("runtime", None)
    results = {"started": stamp(), "model": MODEL, "cost_usd": 0, "dataset": "本机保存的六份合成 USCIS 响应及历史",
               "required_iterations": args.iterations, "context": args.context, "max_output": DEFAULTS["max_output"],
               "host": host, "offline_required": args.require_offline, "concurrent_apps": args.concurrent_app,
               "measurements": [], "status": "running"}

    def save():
        atomic_write(args.output, (json.dumps(results, ensure_ascii=False, indent=2) + "\n").encode())
    try:
        if args.require_offline and not offline():
            raise InferenceError("network_active", "无法确认断网。关闭 Wi-Fi、以太网及 VPN 后重新运行。")
        missing_apps = [name for name in args.concurrent_app if not app_running(name)]
        if missing_apps:
            raise InferenceError("missing_companion_app", "请先打开并保持指定的 Mac App。")
        # Reserve the same execution lock as the production App if installed.
        with contextlib.ExitStack() as stack:
            if HOME_DATA.is_dir():
                worker_lock = stack.enter_context((HOME_DATA / "analysis.lock").open("a"))
                try:
                    fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise InferenceError("busy", "USCIS Tracker 正在推理。") from None
            if not host["installed"]:
                raise InferenceError("missing_model", "未安装 qwen4:35b-a3b-nvfp4。")
            if probe_port():
                raise InferenceError("busy", "退出独立的 Ollama 服务后再运行，Tracker 会自管本机服务。")
            before = memory_sample()
            with tempfile.TemporaryDirectory(prefix="uscis-model-test-") as root:
                app, run_id, rule_time = fixture(Path(root))
                results["fixture_schema_diff_s"] = rule_time
                with Ollama(app.store.path, telemetry=False) as service:
                    for iteration in range(1, args.iterations + 1):
                        if args.require_offline and not offline():
                            raise InferenceError("network_active", "验收时发现网络连接。")
                        if not all(app_running(name) for name in args.concurrent_app):
                            raise InferenceError("companion_app_closed", "验收时检测到一个对照 App 已关闭。")
                        started = time.monotonic()
                        with contextlib.closing(app.store.open()) as con:
                            row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
                            packet = evidence_packet(con, app.cases, app.store.path, row)
                        _, metrics = analyze_with(service, packet, args.context, DEFAULTS["max_output"])
                        metrics["full_analysis_s"] = round(time.monotonic() - started, 3)
                        results["measurements"].append({"iteration": iteration, **metrics})
                        save()
                        print(f'{iteration}/{args.iterations} · {metrics["full_analysis_s"]:.2f}s · 首 token '
                              f'{metrics["first_token_s"]:.2f}s · {metrics["output_tokens_s"] or "—"} tok/s', flush=True)
                results["server_port_released"] = not probe_port()
            results["host_baseline"] = before
            results["host_after_exit"] = memory_sample()
        results["status"] = "complete"
    except InferenceError as error:
        results.update(status="blocked" if not results["measurements"] else "interrupted",
                       error_code=error.code, error=str(error), failed_iteration_metrics=error.usage)
    finally:
        results.update(finished=stamp(), completed_iterations=len(results["measurements"]),
                       statistics=stats(results["measurements"]))
        save()
    return results


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=1, choices=range(1, 101), metavar="1–100")
    parser.add_argument("--context", type=int, choices=(8192, 16384), default=16384)
    parser.add_argument("--require-offline", action="store_true")
    parser.add_argument("--concurrent-app", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output = args.output.expanduser()
    results = run(args)
    print(dump({key: results[key] for key in ("status", "completed_iterations", "statistics")}
               | {"output": str(args.output), "error": results.get("error")}), flush=True)
    return 0 if results["status"] == "complete" else 3


if __name__ == "__main__":
    raise SystemExit(main())
