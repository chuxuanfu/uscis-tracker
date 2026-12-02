"""JSON schemas for the fields used by USCIS Tracker and Qwen reports."""

RECORD = {"type": "object"}
TEXT = {"type": "string", "minLength": 1, "maxLength": 600}
OPTIONAL_TEXT = {"type": ["string", "null"]}
OPTIONAL_BOOL = {"type": ["boolean", "null"]}


def object_schema(properties, required=(), *, allow_extra=True):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": allow_extra}


def list_schema(item, limit=12):
    return {"type": "array", "items": item, "maxItems": limit}


def entry(properties):
    return object_schema(properties, properties, allow_extra=False)


EVENT = object_schema({name: OPTIONAL_TEXT for name in (
    "eventId", "eventCode", "eventTimestamp", "createdAtTimestamp", "updatedAtTimestamp",
)})
ACCOUNT = object_schema({
    **{name: OPTIONAL_TEXT for name in (
        "receiptNumber", "receipt_number", "formType", "form_type", "updatedAt", "updatedAtTimestamp",
        "submissionDate", "submissionTimestamp",
        "eventCode", "currentActionCode", "currentActionCodeDate", "statusTitle", "statusText",
        "jurisdiction", "jurisdictionDescription",
    )},
    **{name: OPTIONAL_BOOL for name in (
        "actionRequired", "closed", "cmsFailure", "ackedByAdjudicatorAndCms",
        "areAllGroupStatusesComplete", "areAllGroupMembersAuthorizedForTravel",
    )},
    **{name: {"type": ["array", "null"], "items": RECORD} for name in (
        "notices", "evidenceRequests", "documents", "historicalCaseStatuses",
    )},
    "events": {"type": ["array", "null"], "items": EVENT},
    "concurrentCases": {"type": ["array", "null"], "items": {"type": ["object", "string"]}},
})
OFFICIAL = object_schema({
    **{name: OPTIONAL_TEXT for name in (
        "receiptNumber", "receipt_number", "formType", "form_type", "submittedDate", "modifiedDate",
        "current_case_status_desc_en",
    )},
    "current_case_status_text_en": TEXT,
    "hist_case_status": {"type": ["array", "null"], "items": RECORD},
}, ("current_case_status_text_en",))
SCHEMA_TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: type(value) is bool,
    "null": lambda value: value is None,
}


def validate(schema, value, position="$"):
    names = schema["type"]
    names = (names,) if isinstance(names, str) else names
    if not any(SCHEMA_TYPES[name](value) for name in names):
        raise ValueError(f"JSON Schema：{position} 类型无效。")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"JSON Schema：{position} 值超出允许范围。")
    if isinstance(value, dict):
        expected = schema.get("properties", {})
        missing = [key for key in schema.get("required", ()) if key not in value]
        if missing:
            raise ValueError(f"JSON Schema：{position} 缺少 {', '.join(missing)}。")
        if not schema.get("additionalProperties", True) and value.keys() - expected.keys():
            raise ValueError(f"JSON Schema：{position} 有额外字段。")
        for key, spec in expected.items():
            if key in value:
                validate(spec, value[key], f"{position}.{key}")
    if isinstance(value, list):
        if len(value) > schema.get("maxItems", len(value)):
            raise ValueError(f"JSON Schema：{position} 数组过长。")
        if "items" in schema:
            for index, item in enumerate(value):
                validate(schema["items"], item, f"{position}[{index}]")
    if isinstance(value, str) and not schema.get("minLength", 0) <= len(value.strip()) <= schema.get("maxLength", len(value)):
        raise ValueError(f"JSON Schema：{position} 字符串长度无效。")


REFS = list_schema({"type": "string", "maxLength": 30}, 6)
CLAIM = entry({"text": TEXT, "refs": REFS})
ESTIMATE = entry({"text": TEXT, "confidence": {"type": "string", "enum": ["高", "中", "低", "无法确认"]}, "refs": REFS})
REPORT = entry({
    "summary": TEXT,
    "confirmed_facts": list_schema(CLAIM, 9),
    "field_explanations": list_schema(entry({"field": TEXT, "text": TEXT, "refs": REFS}), 10),
    "possible_mechanisms": list_schema(ESTIMATE, 6),
    "stages": list_schema(entry({"form": {"type": "string", "enum": ["I-485", "I-765", "I-131"]},
                                 "text": TEXT, "confidence": ESTIMATE["properties"]["confidence"], "refs": REFS}), 3),
    "processing_impact": list_schema(ESTIMATE, 5),
    "anomalies": list_schema(ESTIMATE, 5),
    "actions": list_schema(CLAIM, 5),
    "uncertainty": list_schema(CLAIM, 6),
})
