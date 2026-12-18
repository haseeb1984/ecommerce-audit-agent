from urllib.parse import unquote, urlsplit


_EXPECTED_SCHEMES = {
    "DATABASE_URL": "postgresql+asyncpg",
    "HOSTINGER_DATABASE_URL": "mysql+asyncmy",
}
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def validate_destructive_test_database_url(
    variable_name: str,
    value: str,
    allow_reset: str | None,
) -> None:
    if allow_reset != "1":
        raise RuntimeError(
            "The test suite drops and recreates database schemas. "
            "Set ALLOW_DESTRUCTIVE_TEST_DATABASE_RESET=1 only for isolated test databases."
        )

    parsed = urlsplit(value)
    if parsed.scheme != _EXPECTED_SCHEMES.get(variable_name):
        raise RuntimeError(f"{variable_name} must use its configured asynchronous test driver.")
    if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise RuntimeError(f"{variable_name} must target a loopback test database.")
    database_name = unquote(parsed.path).strip("/").rsplit("/", 1)[-1].lower()
    if not database_name.endswith("_test"):
        raise RuntimeError(f"{variable_name} must target a database whose name ends in '_test'.")
