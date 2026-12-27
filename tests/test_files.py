from cryptography.fernet import Fernet
from moto import mock_aws
from src.config import settings
from src.files import storage, put, get


def test_private(monkeypatch):
    monkeypatch.setattr(settings, "file_key", Fernet.generate_key().decode())
    with mock_aws():
        storage().create_bucket(Bucket=settings.bucket)
        put("one", b"private")
        assert get("one") == b"private"
        assert (
            b"private" not in storage().get_object(Bucket=settings.bucket, Key="one")["Body"].read()
        )
        assert len(storage().get_bucket_acl(Bucket=settings.bucket)["Grants"]) == 1
