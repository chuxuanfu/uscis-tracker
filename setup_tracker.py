import argparse
import contextlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

from tracker import APP_ID, HOME_DATA, ROOT, Store, atomic_write, cases_from, dump, load_json, validate_cases

PYTHON = Path(sys.executable)
WORKER = ROOT / "tracker.py"


def definitions(app, data):
    bind = [str(PYTHON), str(WORKER), "--data-dir", str(data)]
    standard = {"LimitLoadToSessionType": "Aqua", "ProcessType": "Background"}
    return {
        APP_ID + ".worker": {
            **standard, "Label": APP_ID + ".worker", "ProgramArguments": [*bind, "run", "--scheduled"], "RunAtLoad": True,
            "StartCalendarInterval": [{"Hour": i, "Minute": 0} for i in range(0, 24, 2)],
        },
        APP_ID + ".ai": {
            **standard, "Label": APP_ID + ".ai", "ProgramArguments": [*bind, "analyze", "--automatic"],
            "RunAtLoad": True, "WatchPaths": [str(data / "ai-trigger")],
            "StartCalendarInterval": {"Minute": 15},
        },
        APP_ID + ".app": {
            **standard, "Label": APP_ID + ".app", "ProgramArguments": ["/usr/bin/open", "-g", "-a", str(app)],
            "RunAtLoad": True,
        }
    }


def status(label):
    target = f"gui/{os.getuid()}/{label}"
    result = subprocess.run(["/bin/launchctl", "print", target], capture_output=True)
    return result.returncode == 0


def launchctl(command, label, path=None):
    domain = f"gui/{os.getuid()}"
    last = [domain, str(path)] if path else [f"{domain}/{label}"]
    return subprocess.run(["/bin/launchctl", command, *last], capture_output=True, text=True)


def prepare(data, incoming=None, new_case=None):
    target = data / "cases.json"
    store = Store(data)
    with store.lock(blocking=True):
        existing = cases_from(target) if target.exists() else {}
        if incoming:
            proposed = cases_from(incoming)
        elif new_case is not None:
            proposed = validate_cases([new_case])
            if proposed.keys() & existing.keys():
                raise ValueError("此收件号已添加。")
        else:
            proposed = {}
        combined = proposed | existing  # Preserve existing baselines and case history.
        if combined != existing or not target.exists():
            atomic_write(target, dump(list(combined.values())).encode())
        trigger = data / "ai-trigger"
        if not trigger.exists():
            atomic_write(trigger, b"")
        store.initialize()
        with contextlib.closing(store.open()) as con:
            from local_model import settings
            with con:
                store.set(con, "ai", settings(store.get(con, "ai")))
            store.persist(con)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "add-case", "stage", "install", "status", "uninstall"))
    parser.add_argument("--app", type=Path, default=ROOT.parent.parent)
    parser.add_argument("--data-dir", type=Path, default=HOME_DATA)
    parser.add_argument("--plist-dir", type=Path)
    parser.add_argument("--cases", type=Path)
    args = parser.parse_args()
    labels = definitions(args.app.resolve(), args.data_dir.resolve())
    agent_dir = args.plist_dir or Path.home() / "Library/LaunchAgents"
    if args.action == "status":
        return {label: {"registered": status(label), "installed": (agent_dir / (label + ".plist")).is_file()}
                for label in labels}
    if args.action == "uninstall":
        for label in labels:
            if status(label):
                result = launchctl("bootout", label)
                if result.returncode:
                    raise ValueError("无法停止 LaunchAgent。" + result.stderr.strip())
            (agent_dir / (label + ".plist")).unlink(missing_ok=True)
        return {"status": "后台服务和登录启动已卸载，历史数据已保留。"}
    if args.action in {"prepare", "add-case"}:
        if args.action == "add-case":
            case = load_json(sys.stdin.buffer.read(4097))
            if not isinstance(case, dict):
                raise ValueError("案件配置无效。")
            prepare(args.data_dir, new_case=case)
            return {"status": "案件已保存在本机。"}
        prepare(args.data_dir, args.cases)
        return {"status": "本地数据已准备。"}
    if args.action == "install":
        if str(args.app.resolve()).startswith("/Volumes/") or "/AppTranslocation/" in str(args.app.resolve()):
            raise ValueError("请先把 USCIS Tracker.app 拖到 Applications，再打开并启用后台服务。")
        prepare(args.data_dir, args.cases)
    agent_dir.mkdir(parents=True, exist_ok=True)
    for label, definition in labels.items():
        path = agent_dir / (label + ".plist")
        if args.action == "install" and status(label):
            result = launchctl("bootout", label)
            if result.returncode:
                raise ValueError("无法重载现有 LaunchAgent。" + result.stderr.strip())
        atomic_write(path, plistlib.dumps(definition))
        if args.action == "install":
            result = launchctl("bootstrap", label, path)
            if result.returncode and not status(label):
                raise ValueError(f"无法注册 {label}。" + result.stderr.strip())
    if args.action == "install":
        last_zone = os.path.realpath("/etc/localtime")
        message = "后台查询与 App 登录启动已注册。" if last_zone.endswith("/America/Los_Angeles") else (
            "后台查询已注册。请将 Mac 系统时区设为 America/Los_Angeles，使 LaunchAgent 精确对齐 Pacific 时间。")
    else:
        message = "LaunchAgent 配置已生成。"
    return {"status": message, "directory": str(agent_dir)}


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (ValueError, OSError) as err:
        print(json.dumps({"error": str(err)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
