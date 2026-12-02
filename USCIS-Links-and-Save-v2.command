#!/bin/zsh
exec /usr/bin/python3 -IB - "${0:A:h}" "$@" <<'PYTHON'
import argparse
from datetime import datetime
from html import escape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

DATA = Path.home() / "Library/Application Support/USCIS Tracker"
PROJECT = Path(sys.argv.pop(1))
APP_NAME = "USCIS Tracker.app"
OVERVIEW_URL = "uscis-tracker://overview"
SOURCES = {
    "account-detail": ("cases", "详情"),
    "account-status": ("case_status", "状态"),
}

SAFARI_TABS = r"""
use framework "Foundation"
use scripting additions

on matchingURL(pageURL, expectedURLs, exactMatch)
    if pageURL is missing value then return missing value
    considering case
        repeat with optionRef in expectedURLs
            set wanted to contents of optionRef
            if pageURL is wanted then return wanted
            if not exactMatch then
                if pageURL is (wanted & "/") or pageURL begins with (wanted & "?") or pageURL begins with (wanted & "#") then return wanted
            end if
        end repeat
    end considering
    return missing value
end matchingURL

on run argv
    set operation to item 1 of argv
    set expectedURLs to items 2 thru -1 of argv
    if operation is "open" then
        set openedCount to 0
        with timeout of 55 seconds
            tell application id "com.apple.Safari"
                if (count of windows) is 0 then error "USCIS_NO_WINDOW"
                set browserWindow to front window
                repeat with optionRef in expectedURLs
                    set wanted to contents of optionRef
                    make new tab at end of tabs of browserWindow with properties {URL:wanted}
                    set openedCount to openedCount + 1
                end repeat
            end tell
        end timeout
        return my encodeJSON({openedCount, {}})
    end if
    set exactMatch to operation is not in {"read-existing", "foreground-existing"}
    set focusTab to operation begins with "foreground"
    set matchedURLs to {}
    set responses to {}
    set jobs to {}
    set closedCount to 0
    with timeout of 4 seconds
        tell application id "com.apple.Safari"
            repeat with browserWindow in (get every window)
                set urlsInWindow to (get URL of every tab of browserWindow)
                repeat with tabIndex from (count urlsInWindow) to 1 by -1
                    set wanted to my matchingURL(item tabIndex of urlsInWindow, expectedURLs, exactMatch)
                    if wanted is not missing value then set end of jobs to {contents of browserWindow, tabIndex, wanted}
                end repeat
            end repeat
            repeat with job in jobs
                set {browserWindow, tabIndex, wanted} to contents of job
                set candidate to tab tabIndex of browserWindow
                if operation is "close" then
                    try
                        if my matchingURL(URL of candidate, {wanted}, true) is wanted then
                            close candidate
                            set closedCount to closedCount + 1
                        end if
                    end try
                else
                    if wanted is not in matchedURLs then set end of matchedURLs to wanted
                    set originalTab to missing value
                    set rendered to ""
                    set markup to ""
                    try
                        if focusTab then
                            set originalTab to current tab of browserWindow
                            set current tab of browserWindow to candidate
                            delay 0.25
                        end if
                        try
                            set rendered to text of candidate
                            if rendered is missing value then set rendered to ""
                        end try
                        if rendered does not begin with "{" then
                            set markup to source of candidate
                            if markup is missing value then set markup to ""
                        end if
                    end try
                    if originalTab is not missing value then
                        try
                            set current tab of browserWindow to originalTab
                        end try
                    end if
                    if my matchingURL(URL of candidate, {wanted}, exactMatch) is wanted then
                        set end of responses to {wanted, rendered, markup}
                    end if
                end if
            end repeat
        end tell
    end timeout
    if operation is "close" then return my encodeJSON({closedCount, {}})
    return my encodeJSON({matchedURLs, responses})
end run

on encodeJSON(payload)
    set encoded to current application's NSJSONSerialization's dataWithJSONObject:payload options:0 |error|:(missing value)
    return (current application's NSString's alloc()'s initWithData:encoded encoding:(current application's NSUTF8StringEncoding)) as text
end run
"""


def tracker_app(needs_overview):
    for directory in (Path("/Applications"), Path.home() / "Applications"):
        app = directory / APP_NAME
        if not (app / "Contents/MacOS/USCISTracker").is_file():
            continue
        if not needs_overview:
            return app
        try:
            with (app / "Contents/Info.plist").open("rb") as metadata:
                url_types = plistlib.load(metadata).get("CFBundleURLTypes", [])
        except (OSError, plistlib.InvalidFileException):
            continue
        if any("uscis-tracker" in item.get("CFBundleURLSchemes", []) for item in url_types):
            return app
    return None


def tracker_helpers(app):
    paths = [app / "Contents/Resources"] if app else []
    paths.extend((PROJECT, Path.home() / "uscis-tracker"))
    for path in paths:
        if (path / "tracker.py").is_file():
            sys.path.insert(0, str(path))
            import tracker
            return tracker
    raise ValueError("找不到 USCIS Tracker。请在已安装 Tracker 的 Mac 上运行。")


def destinations(cases):
    result = {}
    for number, receipt in enumerate(cases, 1):
        for source, (route, title) in SOURCES.items():
            url = f"https://my.uscis.gov/account/case-service/api/{route}/{receipt}"
            result[url] = (receipt, source, f"案件 {number} · {title}")
    return result


def link_page(cases, targets):
    sections = []
    for number, (receipt, case) in enumerate(cases.items(), 1):
        label = escape(case.get("form") or f"案件 {number}")
        links = [f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">打开{SOURCES[source][1]} JSON</a>'
                 for url, (target, source, _) in targets.items() if target == receipt]
        sections.append(f'<section><h2>{label}</h2><code>{receipt}</code><div class="links">{"".join(links)}</div></section>')
    return """<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>USCIS JSON 链接</title>
<style>
:root { color-scheme: light dark }
body { font: 16px system-ui; max-width: 38rem; margin: 3rem auto; padding: 0 1.1rem; line-height: 1.55 }
h1 { margin-bottom: .35rem }
p { margin-top: .35rem }
section { border-top: 1px solid GrayText; padding-block: 1rem }
h2 { margin: 0; font-size: 1.1rem }
.links { display: flex; gap: 1rem; flex-wrap: wrap; margin-top: .6rem }
</style>
<h1>USCIS JSON 链接</h1>
<p>在已登录 myUSCIS 的 Safari 中点开全部链接并保留标签页。用 --no-open 可把已打开的响应汇总到桌面的 TXT。</p>
""" + "".join(sections) + "\n</html>\n"


class PreformattedText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.active = False

    def handle_starttag(self, tag, attrs):
        if tag == "pre":
            self.blocks.append([])
            self.active = True

    def handle_endtag(self, tag):
        if tag == "pre":
            self.active = False

    def handle_data(self, data):
        if self.active:
            self.blocks[-1].append(data)


def candidates(text, source):
    yield text.encode("utf-8")
    if source and source != text:
        yield source.encode("utf-8")
        if "<pre" in source.lower():
            parser = PreformattedText()
            parser.feed(source)
            for block in parser.blocks:
                yield "".join(block).encode("utf-8")


def safari_tabs(operation, arguments):
    result = subprocess.run(
        ["/usr/bin/osascript", "-", operation, *map(str, arguments)],
        input=SAFARI_TABS, capture_output=True, text=True,
        timeout=60 if operation == "open" else 35,
    )
    if result.returncode:
        detail = result.stderr.lower()
        if "uscis_no_window" in detail:
            raise ValueError("请打开并保留已登录 myUSCIS 的 Safari 窗口，再运行脚本。")
        if "-1743" in detail or "not authorized" in detail:
            raise ValueError("请在「系统设置 → 隐私与安全性 → 自动化」允许终端读取 Safari，再重试。")
        if "-1712" in detail:
            raise ValueError("Safari 没有及时回应脚本。请查看屏幕上是否有 macOS 自动化确认提示。")
        raise ValueError("脚本无法连接 Safari。请确认是在这台 Mac 的 Terminal 中运行，Safari 已打开。")
    report = json.loads(result.stdout)
    if not isinstance(report, list) or len(report) != 2:
        raise ValueError("Safari 返回了无法识别的读取结果。")
    return report


def collect_ready(tracker, cases, targets, saved, responses):
    for url, text, source_html in responses:
        if url not in targets or url in saved:
            continue
        receipt, source, _ = targets[url]
        for raw in candidates(text, source_html):
            try:
                tracker.prepare_snapshot(raw, source, cases, receipt=receipt)
            except (ValueError, TypeError, RecursionError):
                continue
            saved[url] = raw.decode("utf-8-sig").strip()
            break


def save_bundle(tracker, output, targets, saved):
    parts = [f"===== {title} · {receipt} =====\n{saved[url]}"
             for url, (receipt, _, title) in targets.items()]
    name = f"USCIS-{len(targets)}-JSON"
    path = output / f"{name}.txt"
    if path.exists() or path.is_symlink():
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        path = output / f"{name}-{timestamp}.txt"
    tracker.atomic_write(path, ("\n\n".join(parts) + "\n").encode("utf-8"))
    return path


def import_into_tracker(tracker, data, targets, saved, acquired):
    local = tracker.Tracker(data, data / "cases.json")
    snapshots = [(saved[url].encode("utf-8"), source, receipt, acquired)
                 for url, (receipt, source, _) in targets.items()]
    deadline = time.monotonic() + 15
    while True:
        try:
            return local.run("import", imports=snapshots)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise ValueError("Tracker 正在处理另一项任务，请稍后重试。") from None
            time.sleep(0.5)


def open_local(path, app):
    subprocess.run(["/usr/bin/open", "-a", app, str(path)], check=False)


def main():
    parser = argparse.ArgumentParser(description="从 Safari 获取已登记案件的 USCIS JSON，保存 TXT 并刷新 USCIS Tracker 案件概览。")
    parser.add_argument("--cases", type=Path, default=DATA / "cases.json")
    parser.add_argument("--output", type=Path, default=Path.home() / "Desktop")
    parser.add_argument("--links-page", type=Path, default=DATA / "USCIS-JSON-Links.html")
    parser.add_argument("--links-only", action="store_true", help="只生成本地网页链接")
    parser.add_argument("--no-open", action="store_true", help="只从已打开的 Safari 标签页导出 TXT")
    args = parser.parse_args()
    os.umask(0o077)
    needs_overview = not (args.links_only or args.no_open)
    app = tracker_app(needs_overview)
    if needs_overview and app is None:
        raise ValueError("请先运行项目里的 Install.command 安装或升级 USCIS Tracker。")
    tracker = tracker_helpers(app)
    if not args.cases.is_file() and args.cases == DATA / "cases.json":
        raise ValueError("请先打开 USCIS Tracker，在「案件概览」点「添加案件…」输入收件号。")
    cases = tracker.cases_from(args.cases)
    if not cases:
        raise ValueError("请先在 USCIS Tracker 的「案件概览」添加至少一个收件号。")
    targets = destinations(cases)
    if args.links_only:
        page = args.links_page.resolve()
        tracker.atomic_write(page, link_page(cases, targets).encode("utf-8"))
        print(f"本地链接页  {page.as_uri()}", flush=True)
        if not args.no_open:
            open_local(page, "Safari")
        return 0
    print("正在连接 Safari。首次运行如出现 Safari 自动化提示，请选择「允许」。", flush=True)
    if not args.no_open:
        # The browser keeps the fragment locally, so identical pre-existing URLs
        # still differ from the tabs opened by this run.
        run_marker = f"#uscis-export-{uuid4().hex}"
        targets = {url + run_marker: target for url, target in targets.items()}
        opened, _ = safari_tabs("open", targets)
        print(f"已在 Safari 打开 {opened} 个新标签页，等待 JSON 加载…", flush=True)
    saved = {}
    previous_check = None
    deadline = time.monotonic() + (300 if args.no_open else 45)
    foreground_at = time.monotonic() + 3
    while time.monotonic() < deadline:
        remaining = [url for url in targets if url not in saved]
        operation = "foreground" if time.monotonic() >= foreground_at else "read"
        if args.no_open:
            operation += "-existing"
        available, responses = safari_tabs(operation, remaining)
        collect_ready(tracker, cases, targets, saved, responses)
        matched = set(available) | saved.keys()
        check = (len(matched), len(saved))
        if check != previous_check:
            print(f"找到 {len(matched)}/{len(targets)} 个目标页，已校验 {len(saved)}/{len(targets)} 份 JSON。", flush=True)
            previous_check = check
        if len(saved) == len(targets):
            break
        time.sleep(1)
    if len(saved) != len(targets):
        missing = "、".join(title for url, (_, _, title) in targets.items() if url not in saved)
        raise ValueError(f"只收到 {len(saved)}/{len(targets)} 份有效 JSON。"
                         f"请确认 Safari 中的 myUSCIS 会话仍已登录。\n未能读取  {missing}")
    acquired = tracker.stamp()
    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = save_bundle(tracker, args.output, targets, saved)
    print(f"已将 {len(saved)} 份 JSON 保存到 {path}", flush=True)
    if not args.no_open:
        try:
            closed, _ = safari_tabs("close", targets)
            print(f"已自动关闭本次打开的 {closed}/{len(targets)} 个 Safari 标签页。", flush=True)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"TXT 已保存，Safari 标签页清理未完成。{error}", file=sys.stderr, flush=True)
        try:
            result = import_into_tracker(tracker, DATA, targets, saved, acquired)
        except (ValueError, OSError, sqlite3.Error) as error:
            raise ValueError(f"桌面 TXT 已保存，但 Tracker 导入失败。{error}") from error
        if result["outcome"] != "ok" or result["snapshots"] != len(saved):
            raise ValueError("TXT 已保存，但 Tracker 未确认导入全部 JSON。")
        print(f"已将 {result['snapshots']} 份 JSON 作为同一次更新导入 USCIS Tracker。", flush=True)
        opened = subprocess.run(["/usr/bin/open", "-a", str(app), OVERVIEW_URL],
                                capture_output=True, timeout=10)
        if opened.returncode:
            raise ValueError("Tracker 本地数据已更新，但 macOS 无法打开案件概览。")
        print("已请求 USCIS Tracker 打开并刷新案件概览。", flush=True)
    return 0


try:
    raise SystemExit(main())
except KeyboardInterrupt:
    raise SystemExit(130)
except (OSError, ValueError, subprocess.SubprocessError) as error:
    message = "Safari 响应超时，请确认自动化授权提示是否仍打开。" if isinstance(error, subprocess.TimeoutExpired) else str(error)
    print(f"收集失败。{message}", file=sys.stderr, flush=True)
    raise SystemExit(1)
PYTHON
