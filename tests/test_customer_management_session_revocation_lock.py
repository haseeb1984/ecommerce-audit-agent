import inspect

import auth


def test_customer_management_auth_locks_session_before_reading_revocation_state():
    source = inspect.getsource(auth.verify_customer_account_for_management)

    session_lookup = source.index("select(CustomerSession).where(CustomerSession.token_hash == token_hash)")
    row_lock = source.index(".with_for_update()", session_lookup)
    last_seen_update = source.index("session.last_seen_at = datetime.now(timezone.utc)")
    commit = source.index("await operational_db.commit()")
    revocation_check = source.index("session.revoked_at is not None")

    assert session_lookup < row_lock < last_seen_update < commit < revocation_check
    assert "concurrent logout" in source


def test_license_or_api_key_auth_locks_customer_session_before_revocation_check():
    source = inspect.getsource(auth.verify_license_or_api_key)
    session_lookup = source.index("select(CustomerSession).where(")
    row_lock = source.index(".with_for_update()", session_lookup)
    last_seen_update = source.index("session.last_seen_at = datetime.now(timezone.utc)")
    commit = source.index("await operational_db.commit()")
    revocation_check = source.index("session.revoked_at is not None")
    assert session_lookup < row_lock < last_seen_update < commit < revocation_check


def test_customer_account_auth_locks_session_before_revocation_check():
    source = inspect.getsource(auth.verify_customer_account)
    session_lookup = source.index("select(CustomerSession).where(")
    row_lock = source.index(".with_for_update()", session_lookup)
    last_seen_update = source.index("session.last_seen_at = datetime.now(timezone.utc)")
    commit = source.index("await operational_db.commit()")
    revocation_check = source.index("session.revoked_at is not None")
    assert session_lookup < row_lock < last_seen_update < commit < revocation_check
