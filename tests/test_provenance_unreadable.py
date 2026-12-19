"""来源校验：元数据形态异常必须收敛为 ``core_provenance_unreadable``。

空元数据与空哈希保持兼容（放行），错误哈希仍然拒绝，任何非映射结构都不得
泄漏原始内容或以裸异常逃逸——跳过日志只允许固定原因码。
"""

from __future__ import annotations

import importlib
import importlib.metadata as metadata
import json

import pytest

import core_shadow
from core_shadow import CORE_EXPECTED_WHEEL_SHA256, CoreProvenanceError


class _FakeDist:
    def __init__(self, real, version=None, payload=None, raise_oserror=False):
        self._real = real
        self.version = version or real.version
        self._payload = payload
        self._raise = raise_oserror

    def locate_file(self, part):
        return self._real.locate_file(part)

    def read_text(self, _name):
        if self._raise:
            raise OSError("missing direct_url.json")
        return self._payload


@pytest.fixture(scope="module")
def core_module():
    return importlib.import_module("cyrene_mind")


@pytest.fixture(scope="module")
def real_dist():
    return metadata.distribution("cyrene-mind")


def _verify(monkeypatch, real_dist, fake):
    monkeypatch.setattr(metadata, "distribution", lambda name=None: fake)
    core_shadow._verify_provenance(importlib.import_module("cyrene_mind"))


@pytest.mark.parametrize(
    "payload",
    [
        '{"archive_info":"oops"}',          # archive_info 是字符串
        '{"archive_info":{"hashes":"oops"}}',  # hashes 是字符串
        '{"archive_info":{"hashes":["x"]}}',   # hashes 是列表
        '{"archive_info":[]}',                # archive_info 是列表
        '["archive_info"]',                   # 顶层不是对象
        '{"archive_info":',                   # 非法 JSON
        "null",                               # 顶层为 null
    ],
)
def test_non_mapping_metadata_is_unreadable(monkeypatch, real_dist, payload):
    fake = _FakeDist(real_dist, payload=payload)
    with pytest.raises(CoreProvenanceError) as excinfo:
        _verify(monkeypatch, real_dist, fake)
    assert str(excinfo.value) == "core_provenance_unreadable"


def test_empty_archive_info_still_accepted(monkeypatch, real_dist):
    _verify(monkeypatch, real_dist, _FakeDist(real_dist, payload='{"archive_info":{}}'))


def test_missing_direct_url_still_accepted(monkeypatch, real_dist):
    _verify(monkeypatch, real_dist, _FakeDist(real_dist, raise_oserror=True))


def test_expected_hash_accepted(monkeypatch, real_dist):
    payload = json.dumps({"archive_info": {"hashes": {"sha256": CORE_EXPECTED_WHEEL_SHA256}}})
    _verify(monkeypatch, real_dist, _FakeDist(real_dist, payload=payload))


def test_wrong_hash_still_rejected(monkeypatch, real_dist):
    payload = json.dumps({"archive_info": {"hashes": {"sha256": "deadbeef"}}})
    with pytest.raises(CoreProvenanceError) as excinfo:
        _verify(monkeypatch, real_dist, _FakeDist(real_dist, payload=payload))
    assert str(excinfo.value) == "core_artifact_mismatch"


def test_exception_message_has_no_raw_value(monkeypatch, real_dist):
    """固定原因码，异常消息不得回显原始结构内容。"""
    sentinel = "sentinel-0123456789"
    payload = json.dumps({"archive_info": sentinel})
    with pytest.raises(CoreProvenanceError) as excinfo:
        _verify(monkeypatch, real_dist, _FakeDist(real_dist, payload=payload))
    assert str(excinfo.value) == "core_provenance_unreadable"
    assert sentinel not in str(excinfo.value)
