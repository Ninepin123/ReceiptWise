"""ml-download 的下載邏輯：MD5 驗證、已存在就跳過（monkeypatch 網路，不真的連網）。"""
import hashlib

import pytest

from app.services import model_store


def _fake_manifest(monkeypatch, content: bytes):
    """把模型表換成單一測試檔（MD5 由 content 算出）。"""
    manifest = {"test.bin": ("test.bin", hashlib.md5(content).hexdigest())}
    monkeypatch.setattr(model_store, "WECHAT_MODELS", manifest)
    return manifest


def test_downloads_missing_file_with_md5_check(tmp_path, monkeypatch):
    content = b"fake-caffemodel-bytes"
    _fake_manifest(monkeypatch, content)
    calls = []

    def fake_fetch(url):
        calls.append(url)
        return content

    monkeypatch.setattr(model_store, "_fetch", fake_fetch)

    downloaded = model_store.ensure_wechat_models(str(tmp_path))
    assert downloaded == ["test.bin"]
    assert (tmp_path / "wechat_qrcode" / "test.bin").read_bytes() == content
    assert calls == [f"{model_store.WECHAT_BASE_URL}/test.bin"]


def test_skips_existing_file_with_correct_md5(tmp_path, monkeypatch):
    content = b"already-there"
    _fake_manifest(monkeypatch, content)

    def fail_fetch(url):
        raise AssertionError("檔案已存在且正確，不應該下載")

    monkeypatch.setattr(model_store, "_fetch", fail_fetch)
    folder = tmp_path / "wechat_qrcode"
    folder.mkdir()
    (folder / "test.bin").write_bytes(content)

    assert model_store.ensure_wechat_models(str(tmp_path)) == []


def test_existing_file_with_wrong_md5_is_deleted_and_raises(tmp_path, monkeypatch):
    manifest = _fake_manifest(monkeypatch, b"correct")
    folder = tmp_path / "wechat_qrcode"
    folder.mkdir()
    (folder / "test.bin").write_bytes(b"corrupted")

    with pytest.raises(model_store.ModelDownloadError):
        model_store.ensure_wechat_models(str(tmp_path))
    assert not (folder / "test.bin").exists()


def test_downloaded_content_with_wrong_md5_raises_and_leaves_no_tmp(tmp_path, monkeypatch):
    _fake_manifest(monkeypatch, b"expected-content")
    monkeypatch.setattr(model_store, "_fetch", lambda url: b"wrong-content")

    with pytest.raises(model_store.ModelDownloadError):
        model_store.ensure_wechat_models(str(tmp_path))
    assert list((tmp_path / "wechat_qrcode").iterdir()) == []  # 暫存檔也清掉
