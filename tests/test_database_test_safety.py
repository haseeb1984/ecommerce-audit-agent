import pytest

from scripts.database_test_safety import validate_destructive_test_database_url


@pytest.mark.parametrize(
    ("variable", "url"),
    [
        ("DATABASE_URL", "postgresql+asyncpg://user:pass@127.0.0.1/test_db"),
        ("HOSTINGER_DATABASE_URL", "mysql+asyncmy://user:pass@localhost/app_test"),
    ],
)
def test_destructive_test_database_requires_explicit_opt_in(variable, url):
    with pytest.raises(RuntimeError, match="drops and recreates database schemas"):
        validate_destructive_test_database_url(variable, url, None)


@pytest.mark.parametrize(
    ("variable", "url"),
    [
        ("DATABASE_URL", "postgresql+asyncpg://user:pass@db.example.com/app_test"),
        ("HOSTINGER_DATABASE_URL", "mysql+asyncmy://user:pass@192.168.1.5/app_test"),
        ("DATABASE_URL", "postgresql+asyncpg://user:pass@127.0.0.1/auditagent"),
        ("HOSTINGER_DATABASE_URL", "mysql+asyncmy://user:pass@localhost/auditagent"),
    ],
)
def test_destructive_test_database_rejects_nonlocal_or_non_test_targets(variable, url):
    with pytest.raises(RuntimeError):
        validate_destructive_test_database_url(variable, url, "1")


@pytest.mark.parametrize(
    ("variable", "url"),
    [
        ("DATABASE_URL", "postgresql+asyncpg://user:pass@127.0.0.1/app_test"),
        ("HOSTINGER_DATABASE_URL", "mysql+asyncmy://user:pass@localhost/app_test"),
    ],
)
def test_destructive_test_database_accepts_explicit_isolated_loopback_targets(variable, url):
    assert validate_destructive_test_database_url(variable, url, "1") is None
