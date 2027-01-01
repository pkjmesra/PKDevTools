"""PKEnvironment must fall back to process env vars when .env.dev is not found (CI steps that cd away)."""
import os

from PKDevTools.classes.Environment import PKEnvironment


def _fresh(monkeypatch, tmp_path, env):
    monkeypatch.chdir(tmp_path)  # no .env.dev here
    for k in ("TDU", "TAT", "PK_BACKUP_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    # a dev checkout may have a real .env.dev that find_dotenv() would walk up to
    monkeypatch.setattr("PKDevTools.classes.Environment.find_dotenv", lambda *a, **k: "")
    e = PKEnvironment.__new__(PKEnvironment)
    e._load_secrets()
    return e


def test_process_env_supplies_turso_credentials(monkeypatch, tmp_path):
    e = _fresh(monkeypatch, tmp_path, {"TDU": "libsql://x", "TAT": "tok"})
    assert e.allSecrets["TDU"] == "libsql://x"
    assert e.allSecrets["TAT"] == "tok"


def test_dotenv_file_wins_over_process_env(monkeypatch, tmp_path):
    (tmp_path / ".env.dev").write_text("TDU=from-file\n")
    e = _fresh(monkeypatch, tmp_path, {})
    monkeypatch.setenv("TDU", "from-env")
    e._load_secrets()
    assert e.allSecrets["TDU"] == "from-file"


def test_missing_everywhere_stays_absent(monkeypatch, tmp_path):
    e = _fresh(monkeypatch, tmp_path, {})
    assert not e.allSecrets.get("TDU")
