import time

import pytest
from fastapi import HTTPException

from app.main import _check_file_access
from app.ranges import InvalidRange, parse_range_header
from app.security import create_owner_playback_url, generate_api_key, hash_api_key, sign_playback, verify_playback


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, (0, 99)),
        ("bytes=0-9", (0, 9)),
        ("bytes=90-", (90, 99)),
        ("bytes=-10", (90, 99)),
        ("bytes=1-500", (1, 99)),
    ],
)
def test_parse_range_header(header, expected):
    assert parse_range_header(header, 100) == expected


@pytest.mark.parametrize("header", ["bytes=100-", "bytes=9-3", "bytes=-0", "bytes=0-1,4-5", "items=0-1"])
def test_rejects_invalid_ranges(header):
    with pytest.raises(InvalidRange):
        parse_range_header(header, 100)


def test_empty_file_without_range():
    assert parse_range_header(None, 0) == (0, 0)


def test_api_keys_are_random_and_hashes_are_one_way():
    first = generate_api_key()
    second = generate_api_key()
    assert first.startswith("hrs_")
    assert first != second
    assert hash_api_key(first) != first
    assert hash_api_key(first) == hash_api_key(first)


def test_signed_playback_expires_and_is_bound_to_file_and_key():
    expiry = int(time.time()) + 60
    signature = sign_playback("file-1", "key-1", expiry, "secret")
    assert verify_playback("file-1", "key-1", expiry, signature, "secret")
    assert not verify_playback("file-2", "key-1", expiry, signature, "secret")
    assert not verify_playback("file-1", "key-2", expiry, signature, "secret")
    assert not verify_playback("file-1", "key-1", int(time.time()) - 1, signature, "secret")


def test_owner_playback_url_is_expiring_and_scoped():
    expires = int(time.time()) + 60
    url = create_owner_playback_url("file-1", 42, "https://stream.example", expires, "secret")
    assert url.startswith("https://stream.example/api/v1/stream/file-1?")
    assert "owner=42" in url
    signature = url.split("sig=", 1)[1]
    assert verify_playback("file-1", "owner:42", expires, signature, "secret")
    assert not verify_playback("file-1", "owner:7", expires, signature, "secret")


def test_file_access_is_limited_by_owner_and_file_ids():
    file_record = {"owner_id": 42, "file_id": "file-1"}
    _check_file_access({"owner_id": 42}, file_record)
    _check_file_access({"allowed_file_ids": ["file-1"]}, file_record)
    with pytest.raises(HTTPException) as owner_error:
        _check_file_access({"owner_id": 9}, file_record)
    assert owner_error.value.status_code == 403
    with pytest.raises(HTTPException) as file_error:
        _check_file_access({"allowed_file_ids": ["file-2"]}, file_record)
    assert file_error.value.status_code == 403