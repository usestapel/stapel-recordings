"""Byte sizes in the public contract are declared ``format: int64``.

An ``integer`` without a format is 32-bit to a typed client generator, and the
default upload ceilings do not fit in one. Fields are found by a rule on their
names, so a new byte size is checked without anyone remembering this file.
"""
import json
from pathlib import Path

import pytest
from rest_framework.test import APIClient

ROOT = Path(__file__).resolve().parent.parent
OPENAPI = ("docs/schema.json", "docs/schema.v2.json")

_PAYLOADS = [
    "FinalizeUploadRequest.file_size_bytes",
    "MultipartManifestDTO.part_size_bytes",
    "MultipartStartDTO.part_size_bytes",
    "MultipartStartRequest.file_size_bytes",
    "StoredPartDTO.size",
    "UploadLimitsDTO.max_stored_bytes",
    "UploadLimitsDTO.max_upload_bytes",
    "UploadLimitsDTO.multipart_part_size",
    "UploadLimitsDTO.stored_bytes_per_hour",
    "UploadLookupDTO.part_size_bytes",
    "UploadSessionDTO.max_size_bytes",
]
EXPECTED = sorted(
    [f"{doc}:{field}" for doc in OPENAPI for field in _PAYLOADS]
    + ["schemas/emits/recording.uploaded.json:recording.uploaded.file_size_bytes"]
)

_RANGES = {None: 2**31, "int32": 2**31, "int64": 2**63}


def _is_byte_size(name):
    """``*_bytes``, ``bytes_*``, ``size`` and ``*_size`` — not counts
    (``total_parts``) and not page limits."""
    return "bytes" in name.split("_") or name == "size" or name.endswith("_size")


def _is_integer(schema):
    kind = schema.get("type")
    return "integer" in (kind if isinstance(kind, list) else [kind])


def _integer_fields(node, owner):
    """``(owner.name, schema)`` for every integer property or parameter."""
    if isinstance(node, list):
        for item in node:
            yield from _integer_fields(item, owner)
        return
    if not isinstance(node, dict):
        return
    for name, schema in (node.get("properties") or {}).items():
        if _is_integer(schema):
            yield f"{owner}.{name}", schema
        yield from _integer_fields(schema, f"{owner}.{name}")
    if "in" in node and _is_integer(node.get("schema") or {}):
        yield f"{owner}.{node['name']}", node["schema"]
    for key, child in node.items():
        if key != "properties":
            yield from _integer_fields(child, owner)


def _contract_byte_sizes():
    found = {}
    for doc in OPENAPI:
        spec = json.loads((ROOT / doc).read_text())
        roots = list(spec["components"]["schemas"].items()) + list(spec["paths"].items())
        for owner, node in roots:
            for field, schema in _integer_fields(node, owner):
                if _is_byte_size(field.rsplit(".", 1)[-1]):
                    found[f"{doc}:{field}"] = schema
    for path in sorted((ROOT / "schemas").rglob("*.json")):
        spec = json.loads(path.read_text())
        for field, schema in _integer_fields(spec, path.stem):
            if _is_byte_size(field.rsplit(".", 1)[-1]):
                found[f"{path.relative_to(ROOT).as_posix()}:{field}"] = schema
    return found


def test_every_byte_size_in_the_contract_is_int64():
    found = _contract_byte_sizes()
    assert found, "the name rule matched nothing: the walk is blind"
    assert sorted(found) == EXPECTED
    assert [k for k, v in found.items() if v.get("format") != "int64"] == []


@pytest.mark.django_db
@pytest.mark.parametrize("doc", OPENAPI)
def test_default_upload_limits_fit_the_declared_formats(doc, user):
    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get("/recordings/api/v1/recordings/upload-limits")
    assert response.status_code == 200
    body = response.json()

    spec = json.loads((ROOT / doc).read_text())
    declared = spec["components"]["schemas"]["UploadLimitsDTO"]["properties"]
    numbers = {k: v for k, v in body.items() if _is_integer(declared[k])}
    assert numbers["max_upload_bytes"] > 2**31 - 1, "defaults no longer exercise int64"
    overflowing = {
        name: value
        for name, value in numbers.items()
        if not value < _RANGES[declared[name].get("format")]
    }
    assert overflowing == {}
