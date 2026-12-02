#!/usr/bin/env python3
import argparse
from collections import Counter
import contextlib
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
import fcntl
import hashlib
import imaplib
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
UTC = timezone.utc
ACCOUNT = "https://myaccount.uscis.gov/"
DEV = "https://developer.uscis.gov/api/case-status"
PUBLIC = "https://egov.uscis.gov/casestatus/landing.do"
APP_ID = "com.chuxuanfu.uscis-tracker"
ROOT = Path(__file__).resolve().parent
HOME_DATA = Path.home() / "Library/Application Support/USCIS Tracker"
MAX_JSON = 8 * 1024 * 1024
MAX_EMAIL = 256 * 1024
DATA_SOURCES = ("account-detail", "account-status", "official")
SUPPORTED_FORMS = {"I-485", "I-765", "I-131"}
EVENT_RULES = {
    "IAF": "此代码出现在历史案件记录中。公开官方资料未核实其精确定义。",
    "FTA0": "社区观察曾将此代码与指纹处理并列。仅凭代码无法确认指纹结果、背景调查或审理进度。",
    "IMAG": "内部代码的精确定义未经公开官方资料核实。请查看同一案件的正式状态和通知。",
}
TIME_FIELDS = {"updatedAt", "updatedAtTimestamp"}
SENSITIVE_KEYS = {
    "authorization", "proxyauthorization", "setcookie", "cookie", "cookies", "password",
    "passwd", "mfacode", "mfasecret", "otpsecret", "passcode", "verificationcode",
    "sessiontoken", "sessionid", "accesstoken", "refreshtoken", "idtoken", "clientsecret",
    "csrf", "csrftoken", "xcsrftoken", "xsrftoken", "credentials", "apikey",
}
ACCOUNT_KEYS = {
    "events", "eventCode", "updatedAt", "updatedAtTimestamp", "currentActionCode",
    "currentActionCodeDate", "statusTitle", "statusText", "historicalCaseStatuses",
    "jurisdiction", "jurisdictionDescription", "notices", "evidenceRequests", "documents",
    "concurrentCases", "actionRequired", "closed", "cmsFailure", "ackedByAdjudicatorAndCms",
    "areAllGroupStatusesComplete", "areAllGroupMembersAuthorizedForTravel",
}
OFFICIAL_FIELDS = {
    "statusTitle": "current_case_status_text_en", "statusText": "current_case_status_desc_en",
    "historicalCaseStatuses": "hist_case_status", "officialModifiedDate": "modifiedDate",
}
GENERIC_SUBJECT = re.compile(r"we have taken an action on your case|case status (?:update|notification)|uscis case (?:update|notification)|new notice (?:for|on) your case", re.I)
SECURITY_SUBJECT = re.compile(r"verification|passcode|password|security code|sign.in|login|one.time|authentication", re.I)


def utcnow():
    return datetime.now(UTC)


def stamp(value=None):
    return (value or utcnow()).astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def dated(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def atomic_write(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        pending = Path(f.name)
        try:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def load_json(raw):
    if len(raw) > MAX_JSON:
        raise ValueError("JSON 超过大小限制。")
    def unique(items):
        output = dict(items)
        if len(output) != len(items):
            raise ValueError("JSON 含重复字段。")
        if SENSITIVE_KEYS.intersection(re.sub(r"[^a-z0-9]", "", key.lower()) for key in output):
            raise ValueError("文件含凭据或会话字段，仅接受案件响应 JSON。")
        return output
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("无效 JSON 数值。")))


def read_json(path):
    with path.open("rb") as f:
        return load_json(f.read(MAX_JSON + 1))


def validate_cases(rows):
    if not isinstance(rows, list):
        raise ValueError("案件配置必须为 JSON 数组。")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("案件配置项必须为 JSON 对象。")
        receipt, form, submitted = (row.get(key) for key in ("receipt", "form", "submitted"))
        baseline = row.get("baseline", {})
        if not isinstance(receipt, str) or not re.fullmatch(r"[A-Z]{3}[0-9]{10}", receipt) or receipt in result:
            raise ValueError("请输入三个字母加十个数字的收件号，每个收件号只能添加一次。")
        if (form is not None and (not isinstance(form, str) or form not in SUPPORTED_FORMS)) or not isinstance(baseline, dict):
            raise ValueError("案件表格或历史基线格式无效。")
        if submitted is not None:
            if not isinstance(submitted, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", submitted):
                raise ValueError("收件日期格式为 YYYY-MM-DD。")
            date.fromisoformat(submitted)
        result[receipt] = {"receipt": receipt, "form": form, "submitted": submitted, "baseline": baseline}
    return result


def cases_from(path):
    return validate_cases(read_json(path))


def canonical(value):
    if isinstance(value, dict):
        return {key: canonical(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted((canonical(item) for item in value), key=dump)
    return value


def differences(before, after, path=()):
    if dump(before) == dump(after):
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(before.keys() | after.keys()):
            where = (*path, key)
            if key in before and key in after:
                changes.extend(differences(before[key], after[key], where))
            elif key in before:
                changes.append(dict(path=where, op="removed", before=before[key]))
            else:
                changes.append(dict(path=where, op="added", after=after[key]))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        left_counts = Counter(map(dump, before))
        right_counts = Counter(map(dump, after))
        left = {dump(item): item for item in before}
        right = {dump(item): item for item in after}
        removed = [left[key] for key, count in (left_counts - right_counts).items() for _ in range(count)]
        remaining = [right[key] for key, count in (right_counts - left_counts).items() for _ in range(count)]
        changes = []
        # Compare stable event IDs at field level, while preserving duplicate events.
        for item in removed[:]:
            if not isinstance(item, dict):
                continue
            identity = item.get("eventId")
            if not identity:
                continue
            matches = [entry for entry in remaining if isinstance(entry, dict) and entry.get("eventId") == identity]
            if len(matches) == 1 and sum(isinstance(entry, dict) and entry.get("eventId") == identity for entry in removed) == 1:
                replacement = matches[0]
                changes.extend(differences(item, replacement, (*path, str(identity))))
                removed.remove(item)
                remaining.remove(replacement)
        if removed or remaining:
            changes.append(dict(path=path, op="items", before=removed, after=remaining))
        return changes
    return [dict(path=path, op="changed", before=before, after=after)]


def account_body(payload, source):
    if source == "official":
        return payload.get("case_status")
    body = payload
    for _ in range(3):
        if not isinstance(body, dict):
            return None
        for wrapper in ("data", "case", "caseStatus", "case_status"):
            if isinstance(body.get(wrapper), dict):
                body = body[wrapper]
                break
        else:
            return body
    return body


def received_date(body, source):
    fields = ("submittedDate",) if source == "official" else ("submissionDate", "submissionTimestamp")
    for field in fields:
        value = body.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        try:
            if len(value) == 10:
                return date.fromisoformat(value).isoformat()
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            if source == "official":
                for layout in ("%m-%d-%Y %H:%M:%S", "%m-%d-%Y"):
                    try:
                        return datetime.strptime(value, layout).date().isoformat()
                    except ValueError:
                        continue
    return None


def prepare_snapshot(raw, source, cases, receipt=None):
    payload = load_json(raw)
    if source not in DATA_SOURCES or not isinstance(payload, dict):
        raise ValueError("请选择有效的 JSON 来源。")
    if payload.get("error") or payload.get("errors"):
        raise ValueError("收到错误响应，保留上一次成功结果。")
    body = account_body(payload, source)
    if not isinstance(body, dict):
        raise ValueError("未找到案件对象。")
    from schemas import ACCOUNT, OFFICIAL, validate
    validate(OFFICIAL if source == "official" else ACCOUNT, body)
    embedded = body.get("receiptNumber") or body.get("receipt_number") or payload.get("receiptNumber")
    if embedded is not None and embedded not in cases:
        raise ValueError("JSON 提及未配置的案件。")
    if receipt and embedded and receipt != embedded:
        raise ValueError("所选案件与 JSON 收件号不一致。")
    receipt = embedded or receipt
    if receipt not in cases or (source == "official" and embedded is None):
        raise ValueError("需要确认 JSON 所属案件。")
    form = body.get("formType") or body.get("form_type")
    expected_form = cases[receipt]["form"]
    if form and expected_form and form.strip().upper() != expected_form:
        raise ValueError("JSON 表格类型与收件号不一致。")
    if source == "official":
        normalized = {name: body[key] for name, key in OFFICIAL_FIELDS.items() if key in body}
        if not isinstance(normalized.get("statusTitle"), str) or not normalized["statusTitle"].strip():
            raise ValueError("官方 API 未返回可用的状态标题。")
        extra = {key: value for key, value in body.items() if key not in OFFICIAL_FIELDS.values()}
    else:
        normalized = {key: val for key, val in body.items() if key in ACCOUNT_KEYS}
        if not normalized:
            raise ValueError("缺少可识别的案件字段。")
        if "events" in normalized and normalized["events"] is not None and not isinstance(normalized["events"], list):
            raise ValueError("events 不是数组。")
        extra = {key: value for key, value in body.items() if key not in ACCOUNT_KEYS}
    normalized.update(extra)
    metadata = {}
    # Learn identity fields only from a response that identifies this receipt.
    if embedded:
        if form and (form := form.strip().upper()) in SUPPORTED_FORMS:
            metadata["form"] = form
        if submitted := received_date(body, source):
            metadata["submitted"] = submitted
    return receipt, canonical(normalized), metadata


def current_code(data):
    if data.get("eventCode"):
        return data["eventCode"]
    dated_events = []
    for event in (data.get("events") or []):
        if isinstance(event, dict) and isinstance(event.get("eventCode"), str):
            when = next((parsed for key in ("eventTimestamp", "createdAtTimestamp", "updatedAtTimestamp")
                         if (parsed := dated(event.get(key))) is not None), None)
            if when:
                dated_events.append((when, event["eventCode"]))
    if not dated_events:
        return None
    most_recent = max(when for when, _ in dated_events)
    codes = {code for when, code in dated_events if when == most_recent}
    return codes.pop() if len(codes) == 1 else None


def sparse_comparison(baseline, current, source):
    values = {}
    for key in ("updatedAtTimestamp", "jurisdiction", "statusTitle", "currentActionCode"):
        if key in current and key in baseline:
            values[key] = baseline[key]
    if source == "account-detail" and current_code(current) and baseline.get("eventCode"):
        values["eventCode"] = baseline["eventCode"]
        current = dict(current, eventCode=current_code(current))
    changes = differences(canonical(values), {key: current[key] for key in values})
    known_events = {(item.get("eventCode"), item.get("eventTimestamp")) for item in baseline.get("events", [])}
    additions = [
        item for item in (current.get("events") or [])
        if isinstance(item, dict) and item.get("eventCode") and dated(item.get("eventTimestamp"))
        and (item.get("eventCode"), item.get("eventTimestamp")) not in known_events
        and (cutoff := dated(baseline.get("updatedAtTimestamp"))) is not None
        and dated(item["eventTimestamp"]) > cutoff
    ] if source == "account-detail" else []
    if additions:
        changes.append(dict(path=("events",), op="items", before=[], after=additions))
    return changes


def classify_status(title):
    if not isinstance(title, str):
        return None
    title = re.sub(r"\s+", " ", title.strip().lower().rstrip("."))
    if (title in {"case was approved", "application was approved", "case approval was affirmed",
                  "we approved your case", "approval notice was sent"} or
        re.fullmatch(r"(?:your )?form i-(?:485|765|131)(?:, [a-z ,\-]+,)? (?:was|is) approved", title)):
        return "批准"
    if re.search(r"\brequest for (?:initial |additional )?evidence\b|\brfe\b", title) and not re.search(r"response|received", title):
        return "补件"
    if "interview" in title and re.search(r"scheduled|notice|cancelled|canceled|rescheduled", title):
        return "面试"
    if re.search(r"biometric|fingerprint", title):
        return "指纹"
    if re.search(r"transferred|transfer notice|jurisdiction", title):
        return "案件转移"
    if re.search(r"card (?:is|was|has been)|producing your (?:new )?card|document was mailed", title):
        return "制卡或寄送"
    if re.search(r"denied|rejection|rejected|revoked|intent to deny", title):
        return "不利决定或意向"
    return None


def analyze(changes, data, source, first, now):
    paths = {change["path"][0] for change in changes if change["path"]}
    flags, notes, review, times = [], [], [], []
    event_changes = [change for change in changes if change["path"] and change["path"][0] == "events"]
    new_codes = {change.get("after") for change in changes
                 if change["path"] and change["path"][-1] in {"eventCode", "currentActionCode"} and isinstance(change.get("after"), str)}
    for change in event_changes:
        entries = change.get("after")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    if isinstance(entry.get("eventCode"), str):
                        new_codes.add(entry["eventCode"])
                    for key in ("eventTimestamp", "createdAtTimestamp", "updatedAtTimestamp"):
                        if dated(entry.get(key)):
                            times.append({"field": key, "utc": entry[key]})
        if change["path"][-1] in {"eventTimestamp", "createdAtTimestamp", "updatedAtTimestamp"} and dated(change.get("after")):
            times.append({"field": change["path"][-1], "utc": change["after"]})
    if "currentActionCodeDate" in paths and dated(data.get("currentActionCodeDate")):
        times.append({"field": "currentActionCodeDate", "utc": data["currentActionCodeDate"]})
    if dated(data.get("updatedAtTimestamp")) and (first or "updatedAtTimestamp" in paths):
        times.append({"field": "updatedAtTimestamp", "utc": data["updatedAtTimestamp"]})
    if new_codes:
        flags.append("新增或变更 Event Code")
        for code in sorted(new_codes):
            notes.append({"level": "JSON + 未核实含义", "text": f"{code}。{EVENT_RULES.get(code, '未找到公开的官方释义。')}"})
            if code not in EVENT_RULES:
                review.append(f"未知 Event Code {code}")
    if event_changes:
        notes.append({"level": "JSON", "text": "事件列表有变化。删除或补录仅反映响应内容，无法据此判断具体业务动作。"})
    if paths.intersection({"jurisdiction", "jurisdictionDescription"}):
        flags.append("管辖字段变化")
        notes.append({"level": "JSON", "text": "管辖字段有变化。只有正式状态或通知明确写明转移时，才能确认案件已正式转移。"})
    if paths.intersection({"statusTitle", "statusText", "currentActionCode", "currentActionCodeDate"}):
        flags.append("正式状态字段变化" if paths.intersection({"statusTitle", "statusText"}) else "状态动作字段变化")
    if source == "account-detail" and not first and "updatedAtTimestamp" in paths and paths <= TIME_FIELDS:
        flags.append("Silent Update 候选")
        notes.append({"level": "JSON", "text": "案件详情的后台时间戳变化，其余已对比字段一致。需要同期状态来源才能确认对外状态未变。"})
    elif source == "account-detail" and first and "updatedAtTimestamp" in paths and paths <= TIME_FIELDS:
        notes.append({"level": "待确认", "text": "历史基线字段有限。首次导入时仅观测到时间戳变化，无法确认 Silent Update。"})
    category = classify_status(data.get("statusTitle")) if "statusTitle" in paths else None
    if category:
        flags.append(category)
        notes.append({"level": "USCIS 状态文本", "text": f"状态标题显示「{category}」。正式通知和随附日期以 USCIS 原件为准。"})
        if category in {"批准", "补件", "面试", "案件转移", "不利决定或意向"}:
            review.append(f"重要状态：{category}")
    if data.get("actionRequired") is True and (first or "actionRequired" in paths):
        flags.append("actionRequired = true")
    for change in changes:
        if change["path"] and change["path"][0] == "evidenceRequests" and change.get("after"):
            flags.append("补件记录变化")
    if any(change["path"] and change["path"][0] == "notices" and change.get("after") for change in changes):
        flags.append("通知记录变化")
    if paths.intersection({"cmsFailure", "closed", "ackedByAdjudicatorAndCms",
                           "areAllGroupStatusesComplete", "areAllGroupMembersAuthorizedForTravel"}):
        notes.append({"level": "待确认", "text": "内部标志位有变化。现有数据无法确认背景调查、审理结果或可出行资格。"})
    if data.get("cmsFailure") is True and (first or "cmsFailure" in paths):
        flags.append("cmsFailure = true")
        review.append("后台异常标记")
    actions = {"补件", "面试", "指纹", "补件记录变化", "通知记录变化", "actionRequired = true", "不利决定或意向"}
    return {
        "flags": list(dict.fromkeys(flags)), "notes": notes, "review": review, "times": times,
        "observed": now, "comparison": "历史基线，仅比较已知字段" if first else "同来源上次成功快照",
        "action": "打开 USCIS 账户核对正式通知和截止日期。" if actions.intersection(flags) else
                  "批准通知请在 USCIS 账户核对。" if "批准" in flags else "当前变更未显示必须采取的行动。",
    }


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
 id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT NOT NULL, reason TEXT NOT NULL, report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshots(
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id), receipt TEXT NOT NULL, source TEXT NOT NULL,
 acquired TEXT NOT NULL, stored TEXT NOT NULL, raw BLOB NOT NULL, normalized TEXT NOT NULL, diff TEXT NOT NULL,
 analysis TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS latest_snapshot ON snapshots(receipt, source, id DESC);
CREATE TABLE IF NOT EXISTS health(
 source TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT NOT NULL, failures INTEGER NOT NULL,
 last_attempt TEXT, last_ok TEXT, retry_at TEXT);
CREATE TABLE IF NOT EXISTS mail_events(
 id TEXT PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id), receipt TEXT, observed TEXT, sent TEXT,
 sender TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS notifications(
 id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), created TEXT NOT NULL, kind TEXT NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS research(
 id INTEGER PRIMARY KEY, created TEXT NOT NULL, receipt TEXT NOT NULL, note TEXT NOT NULL);
"""


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.db = self.path / "tracker.sqlite3"
        self.backup = self.path / "tracker.backup.sqlite3"
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)

    @contextlib.contextmanager
    def lock(self, blocking=False):
        with (self.path / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            yield

    def connect(self, path=None):
        return sqlite3.connect(path or self.db, timeout=5)

    def open(self):
        con = self.connect()
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def check(self, path):
        if not path.is_file():
            return False
        try:
            with contextlib.closing(self.connect(path)) as con:
                return con.execute("PRAGMA quick_check").fetchone()[0] == "ok" and bool(
                    con.execute("SELECT 1 FROM sqlite_master WHERE name='snapshots'").fetchone())
        except sqlite3.DatabaseError:
            return False

    def initialize(self):
        recovery = None
        if self.db.exists() or self.backup.exists():
            if not self.check(self.db):
                if not self.check(self.backup):
                    raise ValueError("SQLite 和备份无法读取。已保留数据库及 JSON 归档，请从归档重新导入。")
                suffix = stamp().replace(":", "-")
                for extension in ("", "-wal", "-shm"):
                    damaged = Path(str(self.db) + extension)
                    if damaged.exists():
                        damaged.rename(self.path / (damaged.name + ".corrupt-" + suffix))
                # Stream/copy the checked backup without changing its SQLite metadata.
                import shutil
                with tempfile.NamedTemporaryFile(dir=self.path, delete=False) as out:
                    try:
                        with self.backup.open("rb") as source:
                            shutil.copyfileobj(source, out)
                        out.flush()
                        os.fsync(out.fileno())
                        os.replace(out.name, self.db)
                    finally:
                        Path(out.name).unlink(missing_ok=True)
                recovery = "已从本地 SQLite 备份恢复。损坏文件已保留。"
        with contextlib.closing(self.open()) as con, con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            if self.get(con, "installed") is None:
                self.set(con, "installed", stamp())
            if recovery:
                self.notice(con, None, "recovery", "USCIS Tracker 数据已恢复", recovery, stamp())
        return recovery

    def get(self, con, key, default=None):
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, con, key, value):
        con.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, dump(value)))

    def notice(self, con, run, kind, title, body, now):
        con.execute("INSERT INTO notifications(run_id,created,kind,title,body) VALUES(?,?,?,?,?)",
                    (run, now, kind, title, body))

    def save_backup(self, con):
        with tempfile.NamedTemporaryFile(dir=self.path, delete=False) as output:
            temp = Path(output.name)
        try:
            with contextlib.closing(self.connect(temp)) as destination:
                con.backup(destination)
            with temp.open("rb") as output:
                os.fsync(output.fileno())
            os.replace(temp, self.backup)
        finally:
            temp.unlink(missing_ok=True)

    def persist(self, con):
        pending = con.execute("SELECT * FROM snapshots WHERE archived=0 ORDER BY id").fetchall()
        with con:
            for row in pending:
                archive = self.path / "archive" / row["acquired"][:10] / row["receipt"]
                prefix = f'{row["stored"].replace(":", "-")}-{row["id"]:08d}-{row["source"]}'
                atomic_write(archive / f"{prefix}.json", row["raw"])
                metadata = {key: row[key] for key in ("id", "run_id", "receipt", "source", "acquired", "stored")}
                metadata.update(diff=json.loads(row["diff"]), analysis=json.loads(row["analysis"]))
                atomic_write(archive / f"{prefix}.meta.json", (dump(metadata) + "\n").encode())
                con.execute("UPDATE snapshots SET archived=1 WHERE id=?", (row["id"],))
        self.save_backup(con)


def next_or_latest_slot(now, future=False, digest=False):
    local_day = now.astimezone(PT).date()
    hours = (20,) if digest else range(0, 24, 2)
    slots = []
    for offset in (-1, 0, 1):
        day = local_day + timedelta(days=offset)
        for hour in hours:
            local = datetime(day.year, day.month, day.day, hour, tzinfo=PT)
            candidate = local.astimezone(UTC)
            if candidate.astimezone(PT).hour == hour:
                slots.append(candidate)
    return min(slot for slot in slots if slot > now) if future else max(slot for slot in slots if slot <= now)


class SourceError(Exception):
    def __init__(self, state, reason, retry=None):
        super().__init__(reason)
        self.state = state
        self.retry = retry


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url, body=None, headers=None, timeout=18, oauth=False, local=False, raw=False):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    request = urllib.request.Request(url, data=body, headers={"Accept": "application/json", **(headers or {})})
    try:
        with opener.open(request, timeout=timeout) as response:
            result = response.read(MAX_JSON + 1)
            if len(result) > MAX_JSON:
                raise SourceError("invalid", "响应超过数据大小上限。")
            return result if raw else json.loads(result)
    except urllib.error.HTTPError as error:
        with error:
            code = error.code
            if code == 429:
                raw_retry = error.headers.get("Retry-After", "")
                minimum = None
                try:
                    minimum = utcnow() + timedelta(seconds=int(raw_retry))
                except (ValueError, OverflowError):
                    try:
                        minimum = parsedate_to_datetime(raw_retry)
                        if minimum.tzinfo is None:
                            minimum = minimum.replace(tzinfo=UTC)
                    except (ValueError, TypeError, OverflowError):
                        pass
                raise SourceError("limited", "HTTP 429，按 Retry-After 和退避计划等待。", minimum) from None
            if not local and (code == 401 or 300 <= code < 400 or (oauth and code == 400)):
                raise SourceError("authentication", f"HTTP {code}，需核对已签发的访问凭据。") from None
            if not local and code == 403:
                raise SourceError("forbidden", "HTTP 403，需确认数据访问权限或服务限制。") from None
            raise SourceError("invalid" if code < 500 else "network", f"HTTP {code}。") from None
    except (OSError, TimeoutError, urllib.error.URLError):
        raise SourceError("network", "无法连接来源或 TLS 验证失败。") from None
    except (ValueError, UnicodeError):
        raise SourceError("invalid", "来源未返回有效 JSON。") from None


def keychain(service, account):
    binary = "/usr/bin/security"
    try:
        result = subprocess.run([binary, "find-generic-password", "-s", APP_ID + "." + service,
                                 "-a", account, "-w"], capture_output=True, text=True, timeout=12, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise SourceError("authentication", "无法读取本机钥匙串。") from None
    if result.returncode or not result.stdout.strip():
        raise SourceError("authentication", "钥匙串项目不可用，请检查名称、账户和权限。")
    return result.stdout.rstrip("\r\n")


def validate_api_endpoint(value):
    url = urllib.parse.urlsplit(value)
    if (url.scheme != "https" or not re.fullmatch(r"api(?:-[a-z0-9-]+)?\.uscis\.gov", url.netloc)
            or not url.path or url.query or url.fragment):
        raise ValueError("请填写 USCIS 批准信中的 HTTPS API 端点。")
    if url.hostname == "api-int.uscis.gov":
        raise ValueError("生产监控仅接受获批的生产 API。沙箱请用 sandbox-check。")
    return value.rstrip("/")


class Official:
    def __init__(self, config, secret=None):
        self.config = config
        self.secret = secret
        self.token = None

    def authenticate(self):
        if self.secret is None:
            self.secret = keychain("official", self.config["client_id"])
        body = urllib.parse.urlencode(dict(grant_type="client_credentials",
                                     client_id=self.config["client_id"], client_secret=self.secret)).encode()
        response = request_json(self.config["token_url"], body,
                                {"Content-Type": "application/x-www-form-urlencoded"}, oauth=True)
        self.token = response.get("access_token") if isinstance(response, dict) else None
        if not isinstance(self.token, str) or not self.token:
            raise SourceError("authentication", "OAuth 未返回可用访问令牌。")

    def get(self, receipt):
        if not self.token:
            self.authenticate()
        endpoint = self.config["base_url"] + "/" + receipt
        for attempt in range(2):
            try:
                return request_json(endpoint, headers={"Authorization": "Bearer " + self.token}, raw=True)
            except SourceError as error:
                if error.state != "authentication" or attempt or not str(error).startswith("HTTP 401"):
                    raise
                self.authenticate()
        raise AssertionError("unreachable")


def read_notice(raw, cases, gmail=False):
    if len(raw) > MAX_EMAIL:
        raise ValueError("邮件太大。")
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    sender = parseaddr(str(msg.get("From", "")))[1].lower()
    domain = sender.rsplit("@", 1)[-1]
    subject = str(msg.get("Subject", ""))
    if not (domain == "uscis.gov" or domain.endswith(".uscis.gov") or domain == "uscis.dhs.gov") or SECURITY_SUBJECT.search(subject):
        return None
    if gmail:
        auth = next((str(item) for item in msg.get_all("Authentication-Results", [])
                     if str(item).lower().startswith("mx.google.com;")), "")
        if not re.search(r"\bdmarc=pass\b[^;\n]*\bheader\.from=(?:[a-z0-9.-]+\.)?uscis\.gov\b|\bdmarc=pass\b[^;\n]*\bheader\.from=uscis\.dhs\.gov\b", auth, re.I):
            return None
    searchable = subject
    for part in msg.walk():
        if part.get_content_type() in {"text/plain", "text/html"} and part.get_content_disposition() != "attachment":
            try:
                searchable += "\n" + part.get_content()
            except (LookupError, UnicodeError, TypeError):
                continue
    mentioned = set(re.findall(r"\b[A-Z]{3}[0-9]{10}\b", searchable.upper()))
    targets = mentioned.intersection(cases)
    if not targets and (mentioned or not GENERIC_SUBJECT.search(subject)):
        return None
    category = classify_status(subject) or "USCIS 邮件更新"
    uid = hashlib.sha256(str(msg.get("Message-ID") or hashlib.sha256(raw).hexdigest()).encode()).hexdigest()
    sent = None
    try:
        dt = parsedate_to_datetime(str(msg.get("Date", "")))
        if dt.tzinfo:
            sent = stamp(dt)
    except (ValueError, TypeError, OverflowError):
        pass
    return uid, sorted(targets) or [None], sent, sender, category


def gmail_batch(config, cursor, cases):
    secret = keychain("gmail", config["email"])
    deliveries = []
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", ssl_context=ssl.create_default_context(), timeout=15) as mail:
            try:
                mail.login(config["email"], secret.replace(" ", ""))
            except imaplib.IMAP4.error:
                raise SourceError("authentication", "Gmail 登录失败，请检查专用 App Password。") from None
            if mail.select('"' + config["label"] + '"', readonly=True)[0] != "OK":
                raise SourceError("forbidden", "无法读取专用 Gmail 标签。")
            validity = mail.response("UIDVALIDITY")[1][0]
            if not validity:
                raise SourceError("invalid", "邮箱未返回 UIDVALIDITY。")
            state = validity.decode("ascii")
            previous = int(cursor.get("uid", 0)) if cursor.get("validity") == state else 0
            query = ("UID", f"{previous + 1}:*") if previous else (
                "SINCE", (datetime.now(UTC) - timedelta(days=30)).strftime("%d-%b-%Y"))
            status, hits = mail.uid("SEARCH", None, *query)
            if status != "OK":
                raise SourceError("network", "未能读取邮件游标。")
            uids = sorted(int(item) for item in (hits[0] or b"").split() if int(item) > previous)
            for uid in uids[:40]:
                status, items = mail.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{MAX_EMAIL}>)")
                if status != "OK":
                    raise SourceError("network", "未能读取邮件正文。")
                for item in items:
                    if isinstance(item, tuple):
                        parsed = read_notice(item[1], cases, gmail=True)
                        if parsed:
                            deliveries.append(parsed)
                        break
                previous = uid
            return deliveries, {"validity": state, "uid": previous}, len(uids) > 40
    except imaplib.IMAP4.abort:
        raise SourceError("network", "邮件连接中断。") from None
    except (OSError, imaplib.IMAP4.error):
        raise SourceError("network", "无法连接 Gmail 或读取邮件。") from None


def notify(title, body):
    script = ("on run argv\n"
              "display notification (item 2 of argv) with title (item 1 of argv)\n"
              "end run")
    try:
        return subprocess.run(["/usr/bin/osascript", "-e", script, title, body[:950]], capture_output=True, timeout=8).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def pt_text(value):
    dt = dated(value)
    return dt.astimezone(PT).strftime("%Y-%m-%d %H:%M:%S %Z") if dt else (value or "—")


def short(value, limit=135):
    value = value if isinstance(value, str) else dump(value)
    return value if len(value) <= limit else value[:limit - 1] + "…"


class Tracker:
    def __init__(self, data_path, case_path, notify_fn=notify, clock=utcnow, official_factory=Official, mail_fn=gmail_batch):
        self.store = Store(data_path)
        self.configured_cases = cases_from(case_path)
        self.cases = {receipt: dict(case) for receipt, case in self.configured_cases.items()}
        self.notify_fn = notify_fn
        self.clock = clock
        self.official_factory = official_factory
        self.mail_fn = mail_fn

    def load_case_metadata(self, con):
        saved = self.store.get(con, "case_metadata", {})
        for receipt, case in self.configured_cases.items():
            learned = saved.get(receipt, {})
            self.cases[receipt] = dict(case, **{key: value for key, value in learned.items() if case[key] is None})

    def flush_notices(self, con):
        rows = con.execute("SELECT id,title,body FROM notifications WHERE delivered=0 ORDER BY id LIMIT 25").fetchall()
        with con:
            for row in rows:
                if not self.notify_fn(row["title"], row["body"]):
                    break
                con.execute("UPDATE notifications SET delivered=1 WHERE id=?", (row["id"],))

    def begin(self, con, reason, now):
        return con.execute("INSERT INTO runs(started,finished,reason,report) VALUES(?,?,?,?)",
                           (now, now, reason, "{}")).lastrowid

    def capture(self, con, run, raw, source, now, receipt=None, acquired=None):
        receipt, current, metadata = prepare_snapshot(raw, source, self.cases, receipt)
        previous = con.execute("SELECT normalized,acquired,analysis FROM snapshots WHERE receipt=? AND source=? ORDER BY id DESC LIMIT 1",
                               (receipt, source)).fetchone()
        if previous:
            past = json.loads(previous["normalized"])
            changes = differences(past, current)
        else:
            past = self.cases[receipt].get("baseline", {})
            changes = sparse_comparison(past, current, source)
        report = analyze(changes, current, source, previous is None, now)
        report["previousObserved"] = previous["acquired"] if previous else None
        if report["flags"].count("Silent Update 候选"):
            latest_status = con.execute("SELECT acquired,analysis FROM snapshots WHERE receipt=? AND source IN ('official','account-status') ORDER BY acquired DESC LIMIT 1",
                                        (receipt,)).fetchone()
            if latest_status:
                report["lastStatusObservation"] = latest_status["acquired"]
        row_id = con.execute(
            "INSERT INTO snapshots(run_id,receipt,source,acquired,stored,raw,normalized,diff,analysis) VALUES(?,?,?,?,?,?,?,?,?)",
            (run, receipt, source, acquired or now, now, raw, dump(current), dump(changes), dump(report))).lastrowid
        case = self.cases[receipt]
        learned = {key: value for key, value in metadata.items() if case[key] is None}
        if learned:
            saved = self.store.get(con, "case_metadata", {})
            saved[receipt] = saved.get(receipt, {}) | learned
            self.store.set(con, "case_metadata", saved)
            case.update(learned)
        return {"id": row_id, "receipt": receipt, "source": source, "diff": changes, "analysis": report}

    def add_mail(self, con, run, message, now):
        uid, targets, sent, sender, category = message
        for receipt in targets:
            key = uid + (receipt or "unassigned")
            if con.execute("INSERT OR IGNORE INTO mail_events VALUES(?,?,?,?,?,?,?)",
                           (key, run, receipt, now, sent, sender, category)).rowcount:
                label = (self.cases[receipt]["form"] or "表格待识别") if receipt else "案件未标明"
                self.store.notice(con, run, "mail", "USCIS 邮件提醒",
                                  f"{label} · {category} · 邮件时间 {pt_text(sent)}。前往 USCIS 核对。", now)

    def health_row(self, con, source):
        return con.execute("SELECT * FROM health WHERE source=?", (source,)).fetchone()

    def should_poll(self, con, source, now, manual):
        row = self.health_row(con, source)
        if not row:
            return True
        if row["status"] in {"authentication", "forbidden"}:
            return False
        retry_at = dated(row["retry_at"])
        if retry_at and retry_at > now:
            return False
        previous = dated(row["last_attempt"])
        return manual or not previous or now - previous >= timedelta(minutes=10)

    def health(self, con, run, source, now, error=None, alert=True):
        previous = self.health_row(con, source)
        count = (previous["failures"] if previous else 0) + 1 if error else 0
        retry = None
        if error and error.state not in {"authentication", "forbidden"}:
            retry = dated(now) + timedelta(minutes=min(15 * 2 ** min(count - 1, 6), 480))
            if error.retry:
                retry = max(retry, error.retry)
        con.execute("INSERT OR REPLACE INTO health VALUES(?,?,?,?,?,?,?)",
                    (source, error.state if error else "ok", str(error) if error else "可用", count, now,
                     previous["last_ok"] if error and previous else None if error else now, stamp(retry) if retry else None))
        if alert and error and error.state in {"authentication", "forbidden"}:
            portal = DEV if source.startswith("official") else "https://myaccount.google.com/apppasswords"
            self.store.notice(con, run, "auth", "USCIS Tracker 需要检查来源权限",
                              f"{source} · {error} {portal}", now)
        elif alert and count == 2:
            self.store.notice(con, run, "failure", "USCIS Tracker 连续读取失败",
                              f"{source} · {error} 已保留上次成功结果，详情见 Dashboard。", now)

    def most_recent_values(self, con, receipt):
        rows = con.execute("""
            SELECT s.* FROM snapshots s JOIN (
                SELECT source, max(id) id FROM snapshots WHERE receipt=? GROUP BY source
            ) x ON s.id=x.id ORDER BY s.acquired DESC, s.id DESC
        """, (receipt,)).fetchall()
        baseline = self.cases[receipt].get("baseline", {})
        values = dict(baseline)
        for row in reversed(rows):
            values.update(json.loads(row["normalized"]))
        return values, rows

    def digest(self, con, run, now, due):
        summaries = []
        for receipt, case in self.cases.items():
            values, rows = self.most_recent_values(con, receipt)
            newest_status = next((r for r in rows if "statusTitle" in json.loads(r["normalized"])), None)
            status = values.get("statusTitle", "无状态")
            health = self.health_row(con, f"official/{receipt}")
            if newest_status:
                aged = dated(now) - dated(newest_status["acquired"]) > timedelta(hours=4)
                stale = " · 过期" if aged or (health and health["status"] != "ok") else ""
            else:
                stale = " · 历史基线"
            summaries.append(f"{case['form'] or '表格待识别'} {status}{stale}")
        self.store.notice(con, run, "daily", "USCIS 每日汇总", " · ".join(summaries), now)
        self.store.set(con, "last_digest", stamp(due))

    def finalize_run(self, con, run, reason, now, entries, results, digest_due=None):
        from intelligence import local_report, important
        silent_notes = []
        for item in entries:
            if "Silent Update 候选" not in item["analysis"]["flags"]:
                continue
            statuses = [status for status in entries if status["receipt"] == item["receipt"]
                        and status["source"] in {"account-status", "official"}]
            if any(not status["diff"] and status["analysis"]["previousObserved"] for status in statuses):
                silent_notes.append((item["receipt"], "同批状态快照与同来源上一份一致，支持本次后台更新时间单独变化。"))
            elif any(status["diff"] for status in statuses):
                silent_notes.append((item["receipt"], "本批次另有状态快照字段变化，请结合字段时间核对。"))
        for receipt, note in silent_notes:
            item = next(item for item in entries if item["receipt"] == receipt and "Silent Update 候选" in item["analysis"]["flags"])
            item["analysis"]["notes"].append({"level": "本批次同期观察", "text": note})
            con.execute("UPDATE snapshots SET analysis=? WHERE id=?", (dump(item["analysis"]), item["id"]))
        stored = local_report(con, self.cases, self.store.path, entries)
        for item in entries:
            report, changes = item["analysis"], item["diff"]
            flags = report["flags"]
            if not flags:
                continue
            form = self.cases[item["receipt"]]["form"] or "表格待识别"
            display_changes = "；".join(
                f"{'.'.join(change['path'])}: {short(change.get('before', '∅'))} → {short(change.get('after', '∅'))}"
                for change in sorted(changes, key=lambda change: change["path"][0] not in ACCOUNT_KEYS)[:4])
            reported_times = ", ".join(dict.fromkeys(pt_text(time_row["utc"]) for time_row in report["times"]))
            when = reported_times or f"首次观测 {pt_text(now)}，发生时间未确认"
            evidence = "；".join(note["text"] for note in report["notes"][:2])
            title = f"{form} · {', '.join(flags)}"
            body = f"{when}。{display_changes}。{evidence} {report['action']}"
            self.store.notice(con, run, "case", title, body, now)
        if digest_due:
            self.digest(con, run, now, digest_due)
        report = {"sources": results, "snapshots": [item["id"] for item in entries], "local": stored}
        route = "local" if any(item["diff"] for item in entries) or important(entries) else "python"
        report["analysis_route"] = route
        if route == "local":
            report["deep"] = "pending"
        con.execute("UPDATE runs SET finished=?,report=? WHERE id=?", (stamp(self.clock()), dump(report), run))
        return route

    def run(self, reason="manual", imports=(), messages=(), only_receipt=None):
        if not self.cases and reason in {"manual", "scheduled"}:
            return {"outcome": "no-cases", "status": "请先在设置中添加案件。"}
        if only_receipt is not None and only_receipt not in self.cases:
            raise ValueError("请先添加要查询的收件号。")
        now_dt = self.clock()
        now = stamp(now_dt)
        manual = reason == "manual"
        scheduled = reason == "scheduled"
        imports = [(raw, source, receipt, acquired) for raw, source, receipt, acquired in imports]
        for raw, source, receipt, acquired in imports:
            prepare_snapshot(raw, source, self.configured_cases, receipt)
            parsed = dated(acquired)
            if acquired and (parsed is None or parsed > now_dt + timedelta(minutes=5)):
                raise ValueError("获取时间需为带时区的 ISO 8601 时间，且不得晚于当前时间。")
        with self.store.lock():
            self.store.initialize()
            with contextlib.closing(self.store.open()) as con:
                self.load_case_metadata(con)
                if only_receipt is not None and not self.store.get(con, "official"):
                    return {"outcome": "no-source", "status": "案件已添加。导入 USCIS JSON 后会补齐相应字段。"}
                slot = stamp(next_or_latest_slot(now_dt))
                if scheduled and (self.store.get(con, "paused", False) or self.store.get(con, "last_slot") == slot):
                    return {"outcome": "paused-or-current"}
                if scheduled:
                    due = next_or_latest_slot(now_dt, digest=True)
                    installed = dated(self.store.get(con, "installed"))
                    previous_digest = dated(self.store.get(con, "last_digest"))
                    digest_due = due if due >= installed and (not previous_digest or due > previous_digest) else None
                else:
                    digest_due = None
                entries, results = [], {}
                with con:
                    run = self.begin(con, reason, now)
                    if scheduled:
                        self.store.set(con, "last_slot", slot)
                    for raw, source, receipt, acquired in imports:
                        entries.append(self.capture(con, run, raw, source, now, receipt, stamp(dated(acquired)) if acquired else None))
                    for message in messages:
                        self.add_mail(con, run, message, now)
                    if reason in {"manual", "scheduled"}:
                        results = self.poll(con, run, entries, now, now_dt, manual, only_receipt)
                    route = self.finalize_run(con, run, reason, now, entries, results, digest_due)
                self.flush_notices(con)
                self.store.persist(con)
                result = {"outcome": "ok", "run": run, "snapshots": len(entries), "sources": results, "analysis_route": route}
                if only_receipt is not None:
                    case = self.cases[only_receipt]
                    if not entries:
                        result["status"] = "案件已添加。官方 API 暂未返回结果，可查看来源状态或导入 JSON。"
                    elif case["form"] and case["submitted"]:
                        result["status"] = "案件已添加，已读取表格类型和收件日期。"
                    else:
                        result["status"] = "案件已添加。已保存官方状态，缺失字段可通过导入 USCIS JSON 补齐。"
                return result

    def poll(self, con, run, entries, now, now_dt, manual, only_receipt=None):
        results = {}
        config = self.store.get(con, "official")
        if config:
            fetcher = self.official_factory(config)
            global_block = None
            receipts = (only_receipt,) if only_receipt is not None else self.cases
            if only_receipt is not None:
                # Adding a receipt must also honor source-wide failures recorded by previous runs.
                blocked = con.execute("""
                    SELECT 1 FROM health WHERE source LIKE 'official/%' AND
                    (status IN ('authentication','forbidden') OR (status IN ('limited','network') AND retry_at > ?))
                    LIMIT 1
                """, (now,)).fetchone()
                if blocked:
                    return {f"official/{only_receipt}": "waiting"}
            for receipt in receipts:
                name = f"official/{receipt}"
                if not self.should_poll(con, name, now_dt, manual and only_receipt is None):
                    results[name] = "waiting"
                    continue
                error = global_block
                if not error:
                    try:
                        raw = fetcher.get(receipt)
                        checked = stamp(self.clock())
                        entries.append(self.capture(con, run, raw, "official", checked, receipt))
                    except SourceError as failure:
                        error = failure
                        if error.state in {"authentication", "forbidden", "limited", "network"}:
                            global_block = error
                    except (ValueError, TypeError, RecursionError):
                        error = SourceError("invalid", "响应与 USCIS 案件状态格式或收件号不符。")
                if error is global_block and error and results and error.state in {"authentication", "forbidden"}:
                    # A source-wide failure requires one alert, while each case remains marked stale.
                    self.health(con, run, name, now, error, alert=False)
                else:
                    self.health(con, run, name, now, error)
                results[name] = error.state if error else "ok"
        else:
            results["official"] = "未配置授权生产 API"
        if only_receipt is not None:
            return results
        config = self.store.get(con, "gmail")
        if config and self.should_poll(con, "gmail", now_dt, manual):
            try:
                deliveries, cursor, more = self.mail_fn(config, self.store.get(con, "gmail_cursor", {}), self.cases)
                for message in deliveries:
                    self.add_mail(con, run, message, now)
                self.store.set(con, "gmail_cursor", cursor)
                self.health(con, run, "gmail", now)
                results["gmail"] = "ok · 更多邮件留待下一次" if more else "ok"
            except SourceError as error:
                self.health(con, run, "gmail", now, error)
                results["gmail"] = error.state
        else:
            results["gmail"] = "waiting" if config else "未配置邮件"
        results["account-detail"] = "仅允许手动导入"
        results["account-status"] = "仅允许手动导入"
        return results

    def configure(self, key, value):
        with self.store.lock():
            self.store.initialize()
            with contextlib.closing(self.store.open()) as con:
                with con:
                    if key == "gmail" and self.store.get(con, key) != value:
                        self.store.set(con, "gmail_cursor", {})
                    self.store.set(con, key, value)
                    if key == "official":
                        con.execute("DELETE FROM health WHERE source LIKE 'official/%'")
                    if key == "gmail":
                        con.execute("DELETE FROM health WHERE source='gmail'")
                self.store.persist(con)

    def retry_auth(self, source):
        with self.store.lock():
            self.store.initialize()
            with contextlib.closing(self.store.open()) as con:
                with con:
                    where = "official/%" if source == "official" else "gmail"
                    con.execute(
                        "UPDATE health SET status='retry', retry_at=NULL, failures=0, last_attempt=NULL "
                        "WHERE source LIKE ? AND status IN ('authentication','forbidden')", (where,))
                self.store.persist(con)


def view(tracker, panel, snapshot=None):
    store = tracker.store
    from intelligence import init_ai, knowledge, build_history
    with contextlib.closing(store.open()) as con:
        tracker.load_case_metadata(con)
        if panel == "overview":
            now = tracker.clock()
            rows = []
            for receipt, case in tracker.cases.items():
                data, snapshots = tracker.most_recent_values(con, receipt)
                newest = snapshots[0]["acquired"] if snapshots else None
                status_row = next((row for row in snapshots if "statusTitle" in json.loads(row["normalized"])), None)
                detail_row = next((row for row in snapshots if row["source"] == "account-detail"), None)
                center_row = next((row for row in snapshots if "jurisdiction" in json.loads(row["normalized"])), None)
                detail_data = json.loads(detail_row["normalized"]) if detail_row else {}
                uscis = detail_data.get("updatedAtTimestamp") or detail_data.get("updatedAt") or data.get("officialModifiedDate")
                if not uscis:
                    uscis = case.get("baseline", {}).get("updatedAtTimestamp")
                last_uscis = dated(uscis)
                if last_uscis:
                    update_days = (now.astimezone(PT).date() - last_uscis.astimezone(PT).date()).days
                else:
                    try:
                        update_days = (now.astimezone(PT).date() - date.fromisoformat(uscis)).days
                    except (TypeError, ValueError):
                        update_days = None
                api = tracker.health_row(con, "official/" + receipt)
                stale = bool(not status_row or (api and api["status"] != "ok") or
                             now - dated(status_row["acquired"]) > timedelta(hours=4))
                sources = [{key: row[key] for key in ("id", "source", "acquired", "stored")} for row in snapshots]
                selection = next((json.loads(row["normalized"]) for row in snapshots if row["source"] == "account-detail"), {})
                submitted = case["submitted"]
                rows.append(dict(receipt=receipt, form=case["form"], submitted=submitted,
                                 filed_days=(now.astimezone(PT).date() - date.fromisoformat(submitted)).days if submitted else None,
                                 updated_days=update_days, uscis=uscis, newest=newest, stale=stale, sources=sources,
                                 status_observed=status_row["acquired"] if status_row else None,
                                 internal_observed=detail_row["acquired"] if detail_row else None,
                                 center_observed=center_row["acquired"] if center_row else None,
                                 status=data.get("statusTitle"), status_source=status_row["source"] if status_row else "历史基线",
                                 event_code=current_code(selection) or data.get("eventCode") or data.get("currentActionCode"),
                                 center=data.get("jurisdictionDescription") or data.get("jurisdiction")))
            latest = con.execute("SELECT id,started,finished,reason,report FROM runs ORDER BY id DESC LIMIT 1").fetchone()
            alerts = [dict(row) for row in con.execute("SELECT id,created,kind,title,body FROM notifications ORDER BY id DESC LIMIT 12")]
            return dict(cases=rows, paused=store.get(con, "paused", False), next=stamp(next_or_latest_slot(now, future=True)),
                        last=dict(latest) if latest else None, alerts=alerts)
        if panel == "settings":
            with con:
                init_ai(con)
            from local_model import diagnostics, settings
            ai = settings(store.get(con, "ai"))
            ai["model_info"] = diagnostics(store.path)
            return dict(settings={key: store.get(con, key) for key in ("paused", "official", "gmail", "installed", "last_slot", "last_digest")},
                        ai=ai, health=[dict(row) for row in con.execute("SELECT * FROM health")],
                        mail_inbox=str(store.path / "mail-inbox"), data_path=str(store.path),
                        account="账户内部接口：仅手动导入。浏览器会话由 USCIS 管理。", knowledge=knowledge(store.path))
        if panel == "timeline":
            history = build_history(con, tracker.cases)
            result = []
            for receipt, case in tracker.cases.items():
                engine = history[receipt]
                events = list(engine["events"].values()) + engine["references"]
                result.append(dict(form=case["form"], receipt=receipt, events=events, changes=engine["changes"]))
            return dict(cases=result, mail=[dict(row) for row in con.execute("SELECT * FROM mail_events ORDER BY observed DESC")])
        if panel == "snapshots":
            return dict(items=[dict(row) for row in con.execute(
                "SELECT id,run_id,receipt,source,acquired,stored FROM snapshots ORDER BY id DESC")])
        if panel == "snapshot":
            row = con.execute("SELECT id,receipt,source,acquired,stored,raw,analysis,diff FROM snapshots WHERE id=?", (snapshot,)).fetchone()
            if not row:
                raise ValueError("找不到 JSON 历史版本。")
            result = dict(row)
            result["raw"] = row["raw"].decode("utf-8-sig")
            result["analysis"], result["diff"] = json.loads(row["analysis"]), json.loads(row["diff"])
            return result
        if panel == "reports":
            with con:
                init_ai(con)
            entries = []
            for row in con.execute("SELECT * FROM runs WHERE json_array_length(report,'$.snapshots')>0 ORDER BY id DESC"):
                data = dict(row)
                data["report"] = json.loads(row["report"])
                data["changes"] = []
                for snapshot in con.execute("SELECT receipt,source,acquired,diff FROM snapshots WHERE run_id=? ORDER BY id", (row["id"],)):
                    for change in json.loads(snapshot["diff"]):
                        data["changes"].append({**change, "path": ".".join(change["path"]),
                            "form": tracker.cases[snapshot["receipt"]]["form"], "source": snapshot["source"], "observed": snapshot["acquired"]})
                data["ai"] = [dict(report) for report in con.execute(
                    "SELECT id,created,backend,status,body,sources,usage FROM deep_reports WHERE run_id=? ORDER BY id DESC", (row["id"],))]
                entries.append(data)
            from local_model import MODEL, diagnostics
            for entry in entries:
                entry["local_needed"] = entry["report"].get("deep") == "pending" or bool(entry["changes"])
                entry["can_review"] = entry["local_needed"] and any(
                    row["backend"] == MODEL and row["status"] == "complete" and row["body"].startswith('{"assessment":')
                    for row in entry["ai"])
            return dict(items=entries, model=diagnostics(store.path, scan=False))
        raise ValueError("未知视图。")


def mail_inbox(tracker):
    inbox = tracker.store.path / "mail-inbox"
    inbox.mkdir(exist_ok=True, mode=0o700)
    seen, deliveries = set(), []
    for item in sorted(inbox.glob("*.eml")):
        if item.is_symlink() or not item.is_file():
            continue
        with item.open("rb") as f:
            raw = f.read(MAX_EMAIL + 1)
        try:
            result = read_notice(raw, tracker.cases)
        except ValueError:
            continue
        if result:
            if result[0] not in seen:
                deliveries.append(result)
                seen.add(result[0])
    return deliveries


def detect_source(raw):
    payload = load_json(raw)
    if isinstance(payload, dict) and isinstance(payload.get("case_status"), dict):
        body = payload["case_status"]
        if "current_case_status_text_en" in body:
            return "official"
    body = account_body(payload, "account-detail") if isinstance(payload, dict) else {}
    if isinstance(body, dict) and body.keys() & {"currentActionCode", "statusTitle", "historicalCaseStatuses", "jurisdiction"} and "events" not in body:
        return "account-status"
    return "account-detail"


def parser():
    arg = argparse.ArgumentParser(prog="uscis-tracker")
    arg.add_argument("--data-dir", type=Path, default=HOME_DATA)
    arg.add_argument("--cases", type=Path)
    sub = arg.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run")
    run.add_argument("--scheduled", action="store_true")
    run.add_argument("--receipt", help="Manually check just this registered receipt through the authorized API")
    run.add_argument("--no-ai", action="store_true")
    snap = sub.add_parser("import")
    snap.add_argument("files", nargs="+", type=Path)
    snap.add_argument("--source", choices=("auto", *DATA_SOURCES), default="auto")
    snap.add_argument("--receipt")
    snap.add_argument("--acquired")
    snap.add_argument("--no-ai", action="store_true")
    mail = sub.add_parser("mail-import")
    mail.add_argument("files", nargs="+", type=Path)
    output = sub.add_parser("view")
    output.add_argument("panel", choices=("overview", "timeline", "snapshots", "snapshot", "reports", "settings"))
    output.add_argument("snapshot", type=int, nargs="?")
    for name in ("pause", "resume", "init", "sandbox-check"):
        child = sub.add_parser(name)
        if name == "sandbox-check":
            child.add_argument("client_id")
    ai = sub.add_parser("analyze")
    ai.add_argument("run_id", type=int, nargs="?")
    ai.add_argument("--automatic", action="store_true")
    sub.add_parser("model-status")
    review = sub.add_parser("chatgpt")
    review_sub = review.add_subparsers(dest="review_action", required=True)
    for name in ("status", "sign-in", "sign-out", "preview", "review"):
        command = review_sub.add_parser(name)
        if name in {"preview", "review"}:
            command.add_argument("run_id", type=int)
        if name == "review":
            command.add_argument("fingerprint")
    config = sub.add_parser("configure")
    config.add_argument("source", choices=("ai", "official", "gmail"))
    config.add_argument("values", nargs="*")
    retry = sub.add_parser("retry-auth")
    retry.add_argument("source", choices=("official", "gmail"))
    kb = sub.add_parser("knowledge-add")
    kb.add_argument("file", type=Path)
    return arg


def configure_action(tracker, args):
    key, values = args.source, args.values
    if key == "ai":
        from local_model import settings, WINDOWS
        if values == ["off"]:
            with contextlib.closing(tracker.store.open()) as con:
                current = settings(tracker.store.get(con, "ai"))
            tracker.configure(key, {**current, "enabled": False})
        elif (len(values) == 4 and values[0] in {"on", "off"} and values[1] in {"quiet", "all-hours"}
              and values[2] in {"defer", "compact", "normal"} and values[3].isdecimal()
              and int(values[3]) in WINDOWS):
            tracker.configure(key, {"enabled": values[0] == "on", "quiet": values[1] == "quiet",
                                    "low_power": values[2], "context": int(values[3])})
        else:
            raise ValueError("AI 设置只接受本机模型的启用、静音、低功耗和上下文选项。")
    elif values == ["off"]:
        tracker.configure(key, None)
    elif key == "gmail" and len(values) == 2 and re.fullmatch(r"[^\s@]+@gmail\.com", values[0]) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", values[1]):
        tracker.configure(key, dict(email=values[0], label=values[1]))
    elif key == "official" and len(values) == 4 and values[3] == "production-approved":
        tracker.configure(key, dict(client_id=values[0], base_url=validate_api_endpoint(values[1]),
                                    token_url=validate_api_endpoint(values[2])))
    else:
        raise ValueError("来源设置无效或尚未确认生产授权。")
    return {"status": "设置已保存"}


def cli():
    os.umask(0o077)
    args = parser().parse_args()
    if args.action == "model-status":
        from local_model import diagnostics
        return diagnostics(args.data_dir)
    selected_cases = args.cases or args.data_dir / "cases.json"
    executable = ROOT.parent / "MacOS" / "USCISTracker"
    def deliver(title, body):
        if executable.is_file():
            try:
                result = subprocess.run([str(executable), "--notify", title, body[:950]],
                                        capture_output=True, timeout=7)
                if not result.returncode:
                    return True
            except (OSError, subprocess.TimeoutExpired):
                pass
        return notify(title, body)
    tracker = Tracker(args.data_dir, selected_cases, notify_fn=deliver)
    action = args.action
    if action == "init":
        with tracker.store.lock():
            recovery = tracker.store.initialize()
            with contextlib.closing(tracker.store.open()) as con:
                tracker.store.persist(con)
        return {"status": recovery or "已初始化"}
    if action == "view":
        return view(tracker, args.panel, args.snapshot)
    if action in {"pause", "resume"}:
        tracker.configure("paused", action == "pause")
        return {"status": "已暂停" if action == "pause" else "已恢复"}
    if action == "configure":
        return configure_action(tracker, args)
    if action == "retry-auth":
        tracker.retry_auth(args.source)
        return {"status": "已恢复来源查询。可立即查询以验证。"}
    if action == "knowledge-add":
        from intelligence import update_knowledge
        from knowledge_store import add_public_sources
        data = read_json(args.file)
        with tracker.store.lock():
            if isinstance(data, list):
                add_public_sources(tracker.store.path, data)
            else:
                update_knowledge(tracker.store.path, data)
        return {"status": "知识库已更新"}
    if action == "sandbox-check":
        secret = keychain("sandbox", args.client_id)
        api = Official({"client_id": args.client_id, "base_url": "https://api-int.uscis.gov/case-status",
                        "token_url": "https://api-int.uscis.gov/oauth/accesstoken"}, secret=secret)
        result = {}
        for staging in ("EAC9999103403", "EAC9999103400", "invalid"):
            try:
                raw = api.get(staging)
                result[staging] = "有效 JSON" if load_json(raw) else "空 JSON"
            except SourceError as error:
                result[staging] = str(error)
        return result
    if action == "analyze":
        from intelligence import process_deep
        return process_deep(tracker, args.run_id, automatic=args.automatic)
    if action == "chatgpt":
        from chatgpt_oauth import ReviewError, info, sign_in, sign_out
        from chatgpt_review import perform, preview
        try:
            if args.review_action == "status":
                return info()
            if args.review_action == "sign-in":
                return sign_in(tracker.store)
            if args.review_action == "sign-out":
                return sign_out(tracker.store)
            if args.review_action == "preview":
                return preview(tracker, args.run_id)
            return perform(tracker, args.run_id, args.fingerprint)
        except ReviewError as error:
            return {"review_error": str(error), "kind": error.kind}

    if action == "import":
        uploads = []
        for path in args.files:
            with path.open("rb") as f:
                raw = f.read(MAX_JSON + 1)
            source = detect_source(raw) if args.source == "auto" else args.source
            uploads.append((raw, source, args.receipt, args.acquired))
        result = tracker.run("import", imports=uploads)
    elif action == "mail-import":
        matches = []
        for path in args.files:
            with path.open("rb") as f:
                message = read_notice(f.read(MAX_EMAIL + 1), tracker.cases)
            if message:
                matches.append(message)
        return tracker.run("mail-import", messages=matches)
    else:
        scheduled = args.scheduled
        if scheduled and args.receipt:
            raise ValueError("指定收件号只适用于立即查询。")
        deliveries = () if args.receipt else mail_inbox(tracker)
        result = tracker.run("scheduled" if scheduled else "manual", messages=deliveries, only_receipt=args.receipt)
    if result["outcome"] == "ok" and not args.no_ai:
        # The independent AI LaunchAgent watches this marker. Keep checking and reading apart from inference.
        if result.get("analysis_route") == "local":
            atomic_write(tracker.store.path / "ai-trigger", stamp().encode())
            result["deep"] = "本地分析队列已检查"
    return result


if __name__ == "__main__":
    try:
        print(dump(cli()))
    except BlockingIOError:
        print(dump({"status": "已有查询任务正在运行。"}))
    except (SourceError, ValueError, OSError, sqlite3.DatabaseError, TypeError, RecursionError) as error:
        message = str(error) if isinstance(error, (SourceError, ValueError)) and not isinstance(error, json.JSONDecodeError) else "无法完成操作，请检查输入和本地权限。"
        print(dump({"error": message}), file=sys.stderr)
        sys.exit(1)
