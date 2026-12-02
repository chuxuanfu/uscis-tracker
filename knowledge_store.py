"""Local, reproducible retrieval of public sources and verified observation definitions."""

import contextlib
import json
import re
import sqlite3
from urllib.parse import urlsplit

from tracker import ROOT, atomic_write, dump

FIELDS = {
    "updatedAt": "账户详情记录的更新日期，精度通常为天。",
    "updatedAtTimestamp": "账户详情记录的更新时间；如只有时间戳变化，与同期正式状态一起评估 Silent Update。",
    "events": "账户返回的事件集合。补录、增删或修改均可改变集合。数组重排忽略。",
    "eventCode": "内部事件标识。释义须按证据来源及可信度标注。",
    "eventTimestamp": "JSON 所列事件时间。精度以值为准。",
    "createdAtTimestamp": "记录的创建时间，可能晚于业务事件本身。",
    "currentActionCode": "状态响应所列当前动作标识。与详情中的最新事件可以不同。",
    "currentActionCodeDate": "状态响应所列当前动作日期。没有时区时保留原值。",
    "statusTitle": "当前对外状态标题。",
    "statusText": "对外状态说明，可能包含官方下一步。",
    "historicalCaseStatuses": "该来源返回的历史对外状态。",
    "jurisdiction": "JSON 中标明的管辖代码，需和正式转移通知分别核对。",
    "jurisdictionDescription": "JSON 所列机构名称。",
    "notices": "通知元数据。以实际通知中的要求和截止日期为准。",
    "evidenceRequests": "账户返回的补件记录。实际答复要求取自 USCIS 通知。",
    "documents": "响应中的文件元数据。",
    "concurrentCases": "账户响应列出的并行申请关系。只证明数据中存在链接。",
    "actionRequired": "账户响应中的行动标志。true 时核对官方通知。",
    "closed": "内部关闭标志，匹配正式状态后再解释结果。",
    "cmsFailure": "内部失败标志。它对实体审理的影响没有公开定义。",
    "ackedByAdjudicatorAndCms": "内部确认标志。公开资料未建立与背景调查、审理完成或批准的映射。",
    "areAllGroupStatusesComplete": "组级内部聚合旗标，不能单独确认每案结论。",
    "areAllGroupMembersAuthorizedForTravel": "组级内部出行旗标，不能代替有效出行文件。",
    "officialModifiedDate": "正式 API 的记录时间；未标明时区的值保持原样。",
    "submissionDate": "响应中的收件日期。",
    "receiptNumber": "USCIS 收件识别号。",
    "formType": "表格编号。",
}


def source_rows(path, code_entries):
    sources = json.loads((ROOT / "knowledge_sources.json").read_text())
    local_sources = path / "knowledge-notes.json"
    if local_sources.exists():
        sources.extend(json.loads(local_sources.read_text()))
    sources.extend({
        "id": "F-" + key, "title": key, "kind": "字段观察", "date": "2026-12-01",
        "confidence": "中" if key not in {"eventCode", "cmsFailure", "ackedByAdjudicatorAndCms"} else "待验证",
        "tags": key, "url": None, "body": value,
    } for key, value in FIELDS.items())
    for code, entry in code_entries.items():
        for index, reference in enumerate(entry["sources"]):
            sources.append({"id": f"E-{code}-{index + 1}", "title": code, "kind": reference["kind"],
                            "date": entry.get("updatedAt", "2026-12-01")[:10], "confidence": entry["confidence"],
                            "tags": code + " eventCode currentActionCode", "url": reference.get("url"),
                            "body": entry["meaning"] + " 适用范围：" + entry["scope"]})
    return {row["id"]: row for row in sources}


def retrieve(path, code_entries, fields, codes, forms, limit=12):
    documents = source_rows(path, code_entries)
    database = path / "knowledge.sqlite3"
    columns = ("id", "title", "kind", "date", "confidence", "tags", "url", "body")
    with contextlib.closing(sqlite3.connect(database, timeout=5)) as con, con:
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE IF NOT EXISTS docs (id TEXT PRIMARY KEY,title TEXT,kind TEXT,date TEXT,confidence TEXT,tags TEXT,url TEXT,body TEXT)")
        try:
            con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(id UNINDEXED,title,tags,body)")
            fts = True
        except sqlite3.OperationalError as error:
            if "no such module: fts5" not in str(error).lower():
                raise
            fts = False
        existing = {row["id"]: dict(row) for row in con.execute("SELECT * FROM docs")}
        removed = existing.keys() - documents.keys()
        updated = [row for key, row in documents.items() if row != existing.get(key)]
        for key in removed:
            con.execute("DELETE FROM docs WHERE id=?", (key,))
        con.executemany("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?,?,?)",
                        ([row[name] for name in columns] for row in updated))
        if fts:
            if removed or updated or con.execute("SELECT count(*) FROM docs_fts").fetchone()[0] != len(documents):
                con.execute("DELETE FROM docs_fts")
                con.execute("INSERT INTO docs_fts SELECT id,title,tags,body FROM docs")
            terms = sorted(set(re.findall(r"[A-Za-z0-9_]+", " ".join([*fields, *codes, *forms]))))
            result = con.execute("""SELECT id FROM docs_fts WHERE docs_fts MATCH ?
                                  ORDER BY rank LIMIT ?""",
                                 (" OR ".join('"' + term + '"' for term in terms), limit)).fetchall() if terms else []
            matched = [row["id"] for row in result]
        else:
            match = {term.lower() for term in [*fields, *codes, *forms]}
            matched = sorted(documents, key=lambda key: -len(match & set(documents[key]["tags"].lower().split())))
    preferred = ["K-status", "K-timing"]
    preferred += [f"K-{form[2:]}" for form in forms if form in {"I-485", "I-765", "I-131"}]
    preferred += [key for key in documents if key.startswith("E-") and documents[key]["title"] in codes]
    selected = [*preferred, *matched]
    return [documents[key] for key in list(dict.fromkeys(selected))[:limit] if key in documents]


def add_public_sources(path, rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("知识来源应为非空 JSON 数组。")
    target = path / "knowledge-notes.json"
    present = {item["id"]: item for item in json.loads(target.read_text())} if target.exists() else {}
    for row in rows:
        keys = ("id", "title", "kind", "date", "confidence", "tags", "url", "body")
        safe = isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key].strip() for key in keys)
        if not safe or not re.fullmatch(r"U-[A-Za-z0-9_-]{1,60}", row["id"]):
            raise ValueError("知识来源需提供 U- 标识、标题、来源类型、日期、可信度、标签、网址和摘要。")
        site = urlsplit(row["url"])
        if site.scheme != "https" or not site.hostname or site.username or site.password:
            raise ValueError("请输入由本人核实的公开 HTTPS 资料网址。")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["date"]):
            raise ValueError("知识来源的日期应是 YYYY-MM-DD。")
        present[row["id"]] = {key: row[key] for key in keys}
    atomic_write(target, (dump(list(present.values())) + "\n").encode())
