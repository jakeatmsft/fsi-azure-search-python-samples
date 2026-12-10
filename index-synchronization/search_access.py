"""Search API adapter and schema-aware document comparison primitives."""

import hashlib
import json
import math
import struct
from itertools import islice
from datetime import datetime, timezone

from azure.search.documents import SearchClient
from azure.search.documents.indexes import SearchIndexClient

MAX_REQUEST_BYTES = 15 * 1024 * 1024  # Leave room below the service's 16 MB limit.
TRANSIENT_STATUS = {408, 409, 422, 429, 500, 502, 503, 504}


def encoded(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def schema_fingerprint(schema):
    return digest(
        {k: v for k, v in schema.items() if k != "name" and not k.startswith("@")}
    )


def validate_pair(primary, dr, version_field="", single_page=False):
    def validate(fields):
        for field in fields:
            if (
                field.get("retrievable", True) is False
                or field.get("stored", True) is False
            ):
                raise ValueError(f"Field {field['name']} cannot be copied from Search")
            validate(field.get("fields", []))

    validate(primary["fields"])
    validate(dr["fields"])

    def shape(fields):
        return sorted(
            [
                {
                    "name": f["name"],
                    "type": f["type"],
                    "key": f.get("key", False),
                    "dimensions": f.get("dimensions"),
                    "fields": shape(f.get("fields", [])),
                }
                for f in fields
            ],
            key=lambda f: f["name"],
        )

    if shape(primary["fields"]) != shape(dr["fields"]):
        raise ValueError(
            "Primary and DR must have the same fields, types, key, and vector dimensions"
        )
    for schema in (primary, dr):
        keys = [f for f in schema["fields"] if f.get("key")]
        if (
            len(keys) != 1
            or keys[0]["type"] != "Edm.String"
            or (not single_page and (
                not keys[0].get("sortable") or not keys[0].get("filterable")))
        ):
            raise ValueError(
                "Both indexes need a sortable, filterable string key for keyset paging"
            )
    if version_field:
        field = next((f for f in primary["fields"] if f["name"] == version_field), None)
        if (
            field is None
            or field["type"].startswith("Collection(")
            or field.get("fields")
        ):
            raise ValueError("VERSION_FIELD must name a top-level scalar field")
    return keys[0]["name"]


def normalize_value(value, field):
    if value is None:
        return None
    kind = field["type"]
    if kind.startswith("Collection("):
        child = {**field, "type": kind[11:-1]}
        return [normalize_value(item, child) for item in value]
    if kind == "Edm.ComplexType":
        return normalize_document(value, field["fields"])
    if kind == "Edm.DateTimeOffset":
        dt = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(value.replace("Z", "+00:00"))
        )
        if dt.tzinfo is None:
            raise ValueError("DateTimeOffset values must include a timezone")
        return (
            dt.astimezone(timezone.utc)
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
    if kind in ("Edm.Single", "Edm.Half", "Edm.Double"):
        number = float(value)
        if kind in ("Edm.Single", "Edm.Half"):
            fmt = "f" if kind == "Edm.Single" else "e"
            number = struct.unpack(fmt, struct.pack(fmt, number))[0]
        if not math.isfinite(number):
            raise ValueError("Non-finite numbers cannot be hashed or uploaded")
        return 0.0 if number == 0 else number
    return value


def normalize_document(document, fields):
    names = {f["name"] for f in fields}
    unknown = set(document) - names
    if any(not name.startswith("@") for name in unknown):
        raise ValueError("Search returned a field outside the captured schema")
    return {f["name"]: normalize_value(document.get(f["name"]), f) for f in fields}


def record(document, fields, key, version_field=""):
    payload = normalize_document(document, fields)
    document_id = payload[key]
    if not isinstance(document_id, str) or not document_id:
        raise ValueError("Document key is missing or invalid")
    # Compare versions separately, allowing a version-only difference to be reported.
    content = {k: v for k, v in payload.items() if k != version_field}
    return {
        "id": document_id,
        "hash": digest(content),
        "version": payload.get(version_field),
        "document": payload,
    }


def classify(primary, dr):
    if primary is None:
        return "extra_in_target", "absent_from_primary"
    if dr is None:
        return "missing_in_target", "absent_from_dr"
    version_changed = primary["version"] != dr["version"]
    hash_changed = primary["hash"] != dr["hash"]
    if version_changed or hash_changed:
        reason = (
            "version_and_hash"
            if version_changed and hash_changed
            else "version"
            if version_changed
            else "hash"
        )
        return "outdated", reason
    return "unchanged", ""


def batches(documents, action, limit, byte_limit=MAX_REQUEST_BYTES):
    batch, size = [], len(encoded({"value": []}))
    for document in documents:
        # SDK uses ordinary JSON separators; budgeting that representation is conservative.
        item = {"@search.action": action, **document}
        item_size = (
            len(json.dumps(item, ensure_ascii=True, allow_nan=False).encode("utf-8"))
            + 2
        )
        if item_size + len(encoded({"value": []})) > byte_limit:
            raise ValueError(
                "An individual document exceeds the indexing request byte budget"
            )
        if batch and (len(batch) >= limit or size + item_size > byte_limit):
            yield batch
            batch, size = [], len(encoded({"value": []}))
        batch.append(document)
        size += item_size
    if batch:
        yield batch


class SearchPair:
    def __init__(self, config, credential):
        self.single_page_scan = config.single_page_scan
        self.index_names = {"primary": config.primary_index, "dr": config.dr_index}
        self.indexes, self.documents = {}, {}
        for side, url in (
            ("primary", config.primary_endpoint),
            ("dr", config.dr_endpoint),
        ):
            options = {"connection_timeout": 10, "read_timeout": 30, "retry_total": 0}
            self.indexes[side] = SearchIndexClient(url, credential, **options)
            self.documents[side] = SearchClient(
                url, self.index_names[side], credential, **options
            )

    def schema(self, side):
        return self.indexes[side].get_index(self.index_names[side]).serialize()

    def count(self, side):
        return self.documents[side].get_document_count()

    def page(self, side, key, fields, after, size):
        if self.single_page_scan:
            if size != 1000:
                raise ValueError("Single-page scans require a page size of 1000")
            if after is not None:
                return []
            count = self.count(side)
            if count > 1000:
                raise ValueError("Single-page scans support at most 1000 documents")
            results = self.documents[side].search(
                search_text="*", select=[f["name"] for f in fields],
                top=1000, include_total_count=True,
            )
            rows = list(islice(results, 1001))
            if len(rows) != count or results.get_count() != count:
                raise RuntimeError("Single-page scan is incomplete or source changed")
            return sorted(rows, key=lambda row: row[key])
        query = (
            None if after is None else key + " gt '" + after.replace("'", "''") + "'"
        )
        return list(
            self.documents[side].search(
                search_text="*",
                select=[f["name"] for f in fields],
                order_by=[f"{key} asc"],
                filter=query,
                top=size,
            )
        )

    def write(self, action, documents):
        method = (
            self.documents["dr"].upload_documents
            if action == "upload"
            else self.documents["dr"].delete_documents
        )
        return method(documents=documents)

    def close(self):
        for client in (*self.indexes.values(), *self.documents.values()):
            client.close()
