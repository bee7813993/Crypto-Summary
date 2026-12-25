"""配備まわりの Web テスト（ヘルスチェックとセッション鍵）"""
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from crypto_summary.web import app as web_app  # noqa: E402


def test_health_needs_no_auth(tmp_path):
    """クラウドのヘルスチェックはログイン前に叩かれるので認証を通さない。"""
    r = TestClient(web_app.create_app(str(tmp_path / "web.db"))).get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_session_key_is_generated_and_persisted(tmp_path, monkeypatch):
    """SECRET_KEY 未設定でも固定値へフォールバックせず、生成して保存する。"""
    from crypto_summary.web.app import _session_secret

    monkeypatch.delenv("SECRET_KEY", raising=False)
    base = tmp_path / "data"
    base.mkdir()

    first = _session_secret(str(base))
    assert len(first) == 64
    assert "dev-secret" not in first
    # 再起動してもログインが切れないよう、同じ鍵を読み直す
    assert _session_secret(str(base)) == first
    assert (base / "_session_key").read_text(encoding="utf-8").strip() == first


def test_session_key_prefers_env(tmp_path, monkeypatch):
    from crypto_summary.web.app import _session_secret

    monkeypatch.setenv("SECRET_KEY", "explicit-key")
    base = tmp_path / "data"
    base.mkdir()
    assert _session_secret(str(base)) == "explicit-key"
    assert not (base / "_session_key").exists()
