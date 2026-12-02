"""Self-contained report snapshots that can be restored without a new audit."""

import base64
import binascii
import hashlib
import json
import shutil
import uuid

import pymupdf

from . import config, db, sources

FORMAT = "chartaudit.report"
TERMINAL_STATES = {"completed", "awaiting_review", "failed"}
MAX_BUNDLE_BYTES = config.MAX_UPLOAD_BYTES * 2
OPTION_FIELDS = ("demo", "demo_scope")
VIEW_FIELDS = ("finding_id", "pdf_rect", "source_key", "sheet", "layout", "timeline_visible",
               "timeline_collapsed", "detail_open", "filter_status", "search")


def _pack(data):
    return {"sha256": hashlib.sha256(data).hexdigest(), "base64": base64.b64encode(data).decode("ascii")}


def _unpack(blob, limit):
    if not isinstance(blob, dict) or not isinstance(blob.get("base64"), str):
        raise ValueError("报告中的附件格式无效")
    try:
        data = base64.b64decode(blob["base64"], validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("报告中的附件无法解码") from exc
    if len(data) > limit or hashlib.sha256(data).hexdigest() != blob.get("sha256"):
        raise ValueError("报告中的附件大小或校验值无效")
    return data


def _view(raw):
    if not isinstance(raw, dict):
        return {}
    return {key: value for key, value in raw.items() if key in VIEW_FIELDS and
            (type(value) in (int, bool) or isinstance(value, str) and len(value) <= 200)}


def _options(raw):
    if not isinstance(raw, dict):
        return {}
    return {key: raw[key] for key in OPTION_FIELDS if key in raw}


def export(audit):
    if audit["status"] not in TERMINAL_STATES:
        raise ValueError("请在核验暂停或完成后导出")
    with db.connect() as conn:
        conn.execute("BEGIN")
        audit = dict(conn.execute("SELECT * FROM audits WHERE id = ?", (audit["id"],)).fetchone())
        options = json.loads(audit.get("options_json") or "{}")
        bindings = (audit["id"],)
        findings = [json.loads(row["data_json"]) for row in conn.execute(
            "SELECT data_json FROM findings WHERE audit_id=? ORDER BY seq", bindings)]
        events = [dict(row) for row in conn.execute(
            "SELECT actor,state,title,detail,finding_id,created_at FROM events WHERE audit_id=? ORDER BY seq", bindings)]
        resolutions = [dict(row) for row in conn.execute(
            "SELECT finding_id,action,choice,detail,created_at FROM resolutions WHERE audit_id=? ORDER BY created_at", bindings)]
    folder = config.audit_dir(audit["id"])
    pdf = (folder / "paper.pdf").read_bytes()
    source = (folder / "source.bin").read_bytes() if audit.get("source_name") else None
    fields = ("created_at", "updated_at", "status", "error", "pdf_name", "source_name", "mode")
    return {"format": FORMAT, "version": 1,
            "audit": {key: audit[key] for key in fields}, "options": _options(options),
            "view_state": _view(options.get("view_state")),
            "findings": findings, "events": events, "resolutions": resolutions,
            "files": {"pdf": _pack(pdf), "source": _pack(source) if source is not None else None}}


def _entries(bundle, key, limit, required):
    entries = bundle.get(key)
    if not isinstance(entries, list) or len(entries) > limit or any(
            not isinstance(entry, dict) or any(not isinstance(entry.get(field), str)
            for field in required) for entry in entries):
        raise ValueError(f"报告的 {key} 数据无效")
    return entries


def restore(bundle, safe_name):
    if not isinstance(bundle, dict) or bundle.get("format") != FORMAT or bundle.get("version") != 1:
        raise ValueError("请选择 ChartAudit 导出的完整报告 JSON")
    metadata, files = bundle.get("audit"), bundle.get("files")
    if not isinstance(metadata, dict) or not isinstance(files, dict):
        raise ValueError("报告缺少任务或附件信息")
    status, mode = metadata.get("status"), metadata.get("mode")
    if status not in TERMINAL_STATES or mode not in ("manual", "auto"):
        raise ValueError("报告任务状态无效")
    if any(not isinstance(metadata.get(key), str) for key in ("created_at", "updated_at", "pdf_name")):
        raise ValueError("报告任务信息无效")
    if metadata.get("error") is not None and not isinstance(metadata["error"], str):
        raise ValueError("报告错误信息无效")
    if metadata.get("source_name") is not None and not isinstance(metadata["source_name"], str):
        raise ValueError("报告源表名称无效")
    pdf_name = safe_name(metadata["pdf_name"], "paper.pdf")
    source_name = safe_name(metadata["source_name"], "source.xlsx") if metadata.get("source_name") else None
    pdf = _unpack(files.get("pdf"), config.MAX_UPLOAD_BYTES)
    source = _unpack(files.get("source"), config.MAX_SOURCE_BYTES) if source_name else None
    if not pdf.startswith(b"%PDF-"):
        raise ValueError("报告 PDF 附件无效")
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        page_count = document.page_count
    if not 0 < page_count <= config.MAX_PDF_PAGES:
        raise ValueError("报告 PDF 页数无效")
    if source is not None:
        sources.load_source(source, source_name)
    findings = _entries(bundle, "findings", 10000, ("id", "title", "status"))
    events = _entries(bundle, "events", 30000, ("actor", "state", "title", "created_at"))
    resolutions = _entries(bundle, "resolutions", 10000, ("finding_id", "action", "created_at"))
    ids = {item["id"] for item in findings}
    if len(ids) != len(findings) or len({r["finding_id"] for r in resolutions}) != len(resolutions):
        raise ValueError("报告包含重复的核验记录")
    for entry in events + resolutions:
        if any(entry.get(key) is not None and not isinstance(entry[key], str)
               for key in ("finding_id", "detail", "choice")):
            raise ValueError("报告处理记录无效")
    if any(item["finding_id"] not in ids or item["action"] not in ("human", "ai") for item in resolutions):
        raise ValueError("报告的人工或 AI 决定无效")
    for item in findings:
        if item["status"] not in ("pass", "fail", "review", "no_source"):
            raise ValueError("报告核验项状态无效")
        for key in ("pdf", "source"):
            refs = item.get(key, [])
            if not isinstance(refs, list) or any(not isinstance(ref, dict) for ref in refs):
                raise ValueError("报告证据列表无效")
        for ref in item.get("pdf", []):
            if type(ref.get("page")) is not int or not 1 <= ref["page"] <= page_count:
                raise ValueError("报告 PDF 证据页码无效")
    options = _options(bundle.get("options"))
    options["view_state"] = _view(bundle.get("view_state"))
    audit_id = uuid.uuid4().hex
    folder = config.audit_dir(audit_id)
    try:
        (folder / "paper.pdf").write_bytes(pdf)
        if source is not None:
            (folder / "source.bin").write_bytes(source)
        with db.write_tx() as conn:
            conn.execute("INSERT INTO audits (id,created_at,updated_at,status,error,pdf_name,source_name,mode,options_json)"
                         " VALUES (?,?,?,?,?,?,?,?,?)",
                         (audit_id, metadata["created_at"], metadata["updated_at"], status,
                          metadata.get("error"), pdf_name, source_name, mode, json.dumps(options, ensure_ascii=False)))
            conn.executemany("INSERT INTO findings (audit_id,seq,id,data_json) VALUES (?,?,?,?)",
                             [(audit_id, i, f["id"], json.dumps(f, ensure_ascii=False, allow_nan=False))
                              for i, f in enumerate(findings)])
            conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
                             [("evt-" + uuid.uuid4().hex, audit_id, i, e["actor"], e["state"], e["title"],
                               e.get("detail"), e.get("finding_id"), e["created_at"]) for i, e in enumerate(events)])
            conn.executemany("INSERT INTO resolutions VALUES (?,?,?,?,?,?)",
                             [(audit_id, r["finding_id"], r["action"], r.get("choice"),
                               r.get("detail"), r["created_at"]) for r in resolutions])
    except Exception:
        shutil.rmtree(folder)
        raise
    return {"id": audit_id, "status": status}
