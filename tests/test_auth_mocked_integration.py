import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

import auth


class ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class FakeDatabase:
    def __init__(self, licenses=(), api_key_licenses=None):
        self.licenses = {license.license_key: license for license in licenses}
        self.api_key_licenses = api_key_licenses or {}
        self.queries = []

    def _resolve(self, statement):
        compiled = statement.compile()
        self.queries.append((str(statement), compiled.params))
        for name, value in compiled.params.items():
            if "license_key" in name:
                return self.licenses.get(value)
            if "api_key_hash" in name:
                return self.api_key_licenses.get(value)
        return None

    async def execute(self, statement):
        return ScalarResult(self._resolve(statement))

    async def scalar(self, statement):
        return self._resolve(statement)


class FakeOperationalSession:
    def __init__(self, sessions):
        self.sessions = sessions
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def execute(self, statement):
        params = statement.compile().params
        token_hash = next(
            (value for name, value in params.items() if "token_hash" in name),
            None,
        )
        return ScalarResult(self.sessions.get(token_hash))

    async def commit(self):
        self.commits += 1


class FakeOperationalSessionFactory:
    def __init__(self, sessions):
        self.session = FakeOperationalSession(sessions)

    def __call__(self):
        return self.session


def _license(key, *, active=True, expires_at=None, tier="business"):
    return SimpleNamespace(
        license_key=key,
        id=key,
        is_active=active,
        expires_at=expires_at,
        tier=tier,
    )


@pytest.mark.asyncio
async def test_customer_session_resolves_only_its_own_license(monkeypatch):
    license_a = _license("license-a")
    license_b = _license("license-b")
    token = "session-for-license-b"
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    session = SimpleNamespace(
        license_key=license_b.license_key,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        revoked_at=None,
        last_seen_at=None,
    )
    operational = FakeOperationalSessionFactory({token_hash: session})
    db = FakeDatabase((license_a, license_b))
    monkeypatch.setattr(auth, "HostingerAsyncSessionLocal", operational)

    result = await auth.verify_customer_account(
        credentials=HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials=token,
        ),
        api_key="",
        license_key="",
        db=db,
    )

    assert result is license_b
    assert len(db.queries) == 1
    assert "license-b" in db.queries[0][1].values()
    assert "license-a" not in db.queries[0][1].values()
    assert operational.session.commits == 1


@pytest.mark.asyncio
async def test_revoked_customer_session_is_rejected_before_license_lookup(monkeypatch):
    token = "revoked-session"
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    session = SimpleNamespace(
        license_key="license-a",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        revoked_at=datetime.now(timezone.utc),
        last_seen_at=None,
    )
    operational = FakeOperationalSessionFactory({token_hash: session})
    db = FakeDatabase((_license("license-a"),))
    monkeypatch.setattr(auth, "HostingerAsyncSessionLocal", operational)

    with pytest.raises(HTTPException) as raised:
        await auth.verify_customer_account(
            credentials=HTTPAuthorizationCredentials(
                scheme="Bearer",
                credentials=token,
            ),
            api_key="",
            license_key="",
            db=db,
        )

    assert raised.value.status_code == 401
    assert db.queries == []


@pytest.mark.asyncio
async def test_expired_account_can_manage_billing_but_cannot_use_customer_features():
    expired = _license(
        "expired-license",
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db = FakeDatabase((expired,))

    with pytest.raises(HTTPException) as raised:
        await auth.verify_customer_account(
            credentials=None,
            api_key="",
            license_key=expired.license_key,
            db=db,
        )
    assert raised.value.status_code == 402

    result = await auth.verify_customer_account_for_management(
        credentials=None,
        api_key="",
        license_key=expired.license_key,
        db=db,
    )
    assert result is expired


@pytest.mark.asyncio
async def test_api_key_authorization_rechecks_plan_entitlement():
    api_key = "api-key-for-starter"
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    starter = _license("starter-license", tier="starter")
    db = FakeDatabase(api_key_licenses={key_hash: starter})

    with pytest.raises(HTTPException) as raised:
        await auth.verify_license_or_api_key(
            api_key=api_key,
            license_key="",
            credentials=None,
            db=db,
        )

    assert raised.value.status_code == 403
    assert "Direct API access is not included" in raised.value.detail
