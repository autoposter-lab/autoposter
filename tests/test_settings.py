from src.settings import DatabaseSettings


def test_database_settings_read_dotenv_without_other_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql://test:test@localhost/example\nOPENAI_API_KEY=\n",
        encoding="utf-8",
    )

    settings = DatabaseSettings()

    assert settings.database_url.drivername == "postgresql+psycopg"
    assert settings.database_url.database == "example"
    assert settings.database_url.password == "test"
