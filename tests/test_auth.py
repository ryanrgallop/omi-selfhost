"""Unit and container integration tests for native self-hosted auth.

Unit tests run directly against ``utils.selfhost_auth`` and ``utils.other.endpoints``
with an in-memory Firestore double (no network or external services required).

Container integration tests run when ``OMI_AUTH_TEST_BASE_URL`` is set, exercising
a live ``postgres:16`` + ``kor`` + ``redis`` + ``omi-backend`` Compose stack with
zero Firebase Auth emulator running.
"""

from __future__ import annotations

import copy
import os
import sys
import time
from typing import Any, Dict, Optional

import httpx
import jwt
import pytest
from google.api_core.exceptions import AlreadyExists

# Support running unit tests from either repo root or inside /app in omi-backend container.
if '/app' in sys.path or os.path.isdir('/app/utils'):
    if '/app' not in sys.path:
        sys.path.insert(0, '/app')

TEST_JWT_SECRET = 'test-jwt-signing-secret-for-ci-only-not-for-production'
BASE_URL = (os.getenv('OMI_AUTH_TEST_BASE_URL') or '').rstrip('/')
SINGLE_USER_URL = (os.getenv('OMI_AUTH_TEST_SINGLE_USER_URL') or '').rstrip('/')


class _FakeSnapshot:
    def __init__(self, doc_id: str, data: Optional[Dict[str, Any]]):
        self.id = doc_id
        self._data = copy.deepcopy(data) if data is not None else None
        self.exists = data is not None

    def to_dict(self) -> Optional[Dict[str, Any]]:
        return copy.deepcopy(self._data)


class _FakeDocumentRef:
    def __init__(self, store: Dict[str, Dict[str, Any]], path: str, doc_id: str):
        self._store = store
        self._path = path
        self.id = doc_id

    def get(self) -> _FakeSnapshot:
        return _FakeSnapshot(self.id, self._store.get(self._path))

    def create(self, data: Dict[str, Any]) -> None:
        if self._path in self._store:
            raise AlreadyExists(f'Document already exists: {self._path}')
        self._store[self._path] = copy.deepcopy(data)

    def set(self, data: Dict[str, Any], merge: bool = False) -> None:
        if merge and self._path in self._store:
            merged = copy.deepcopy(self._store[self._path])
            merged.update(copy.deepcopy(data))
            self._store[self._path] = merged
        else:
            self._store[self._path] = copy.deepcopy(data)

    def update(self, data: Dict[str, Any]) -> None:
        if self._path not in self._store:
            raise KeyError(f'Missing document: {self._path}')
        self._store[self._path].update(copy.deepcopy(data))

    def delete(self) -> None:
        self._store.pop(self._path, None)

    def collection(self, name: str) -> '_FakeCollectionRef':
        return _FakeCollectionRef(self._store, f'{self._path}/{name}')


class _FakeCollectionRef:
    def __init__(self, store: Dict[str, Dict[str, Any]], prefix: str):
        self._store = store
        self._prefix = prefix

    def document(self, doc_id: str) -> _FakeDocumentRef:
        return _FakeDocumentRef(self._store, f'{self._prefix}/{doc_id}', doc_id)

    def list_documents(self):
        prefix = f'{self._prefix}/'
        seen = []
        for key in list(self._store.keys()):
            if key.startswith(prefix):
                rest = key[len(prefix) :]
                if '/' not in rest:
                    seen.append(_FakeDocumentRef(self._store, key, rest))
        return seen


class FakeFirestoreClient:
    def __init__(self) -> None:
        self._store: Dict[str, Dict[str, Any]] = {}

    def collection(self, name: str) -> _FakeCollectionRef:
        return _FakeCollectionRef(self._store, name)


def _import_selfhost_auth():
    try:
        from utils import selfhost_auth
    except ImportError:
        pytest.skip('utils.selfhost_auth is only importable inside the patched omi-backend image')
    return selfhost_auth


def _native_env(**overrides: str) -> Dict[str, str]:
    env = {
        'OMI_AUTH_MODE': 'native',
        'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET,
        'OMI_AUTH_ALLOW_SIGNUP': 'true',
        'OMI_AUTH_SINGLE_USER': 'false',
    }
    env.update(overrides)
    return env


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


def test_config_mode_resolution_and_fail_closed_secret():
    sa = _import_selfhost_auth()

    assert sa.is_enabled({'OMI_AUTH_MODE': 'native', 'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET}) is True
    assert sa.is_enabled({'OMI_AUTH_MODE': 'firebase', 'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET}) is False
    assert sa.is_enabled({'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET}) is True
    assert sa.is_enabled({'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET, 'FIREBASE_AUTH_EMULATOR_HOST': '127.0.0.1:9099'}) is False
    assert sa.is_enabled({}) is False

    with pytest.raises(sa.AuthConfigError):
        sa.is_enabled({'OMI_AUTH_MODE': 'bogus'})

    with pytest.raises(sa.AuthConfigError):
        sa.load_config({'OMI_AUTH_MODE': 'native', 'OMI_AUTH_JWT_SECRET': ''})

    with pytest.raises(sa.AuthConfigError):
        sa.load_config({'OMI_AUTH_MODE': 'native', 'OMI_AUTH_JWT_SECRET': 'too-short'})


def test_password_hashing_and_verification():
    sa = _import_selfhost_auth()

    h1 = sa.hash_password('correct-horse-battery-staple')
    h2 = sa.hash_password('correct-horse-battery-staple')
    assert h1 != h2  # unique random salt per hash
    assert sa.verify_password('correct-horse-battery-staple', h1) is True
    assert sa.verify_password('wrong-password', h1) is False
    assert sa.verify_password('correct-horse-battery-staple', 'invalid-hash') is False


def test_register_login_verify_refresh_rotate_and_replay_revocation():
    sa = _import_selfhost_auth()
    from firebase_admin import auth as firebase_auth

    db = FakeFirestoreClient()
    env = _native_env()

    reg = sa.register_user('Alice@Example.com', 'supersecret123', display_name='Alice', environ=env, firestore_client=db)
    uid = reg['uid']
    assert reg['email'] == 'alice@example.com'
    assert reg['display_name'] == 'Alice'
    assert reg['access_token'] == reg['id_token']
    assert reg['token_type'] == 'bearer'

    # Profile doc was seeded for GET /v1/users/profile
    assert db.collection('users').document(uid).get().exists

    # Duplicate email (case-insensitive) rejected with 409
    with pytest.raises(sa.EmailAlreadyExistsError) as dup_exc:
        sa.register_user('alice@example.com', 'anotherpass123', environ=env, firestore_client=db)
    assert dup_exc.value.status_code == 409

    # Valid JWT verifies cleanly
    claims = sa.verify_id_token(reg['access_token'], environ=env, firestore_client=db)
    assert claims['uid'] == uid
    assert claims['sub'] == uid
    assert claims['email'] == 'alice@example.com'
    assert sa.verify_access_token(reg['access_token'], environ=env, firestore_client=db) == uid

    # Wrong password rejected; right password succeeds
    with pytest.raises(sa.InvalidCredentialsError):
        sa.login_user('alice@example.com', 'wrong-password', environ=env, firestore_client=db)
    with pytest.raises(sa.InvalidCredentialsError):
        sa.login_user('nobody@example.com', 'supersecret123', environ=env, firestore_client=db)

    logged = sa.login_user('ALICE@example.com', 'supersecret123', environ=env, firestore_client=db)
    assert logged['uid'] == uid

    # Refresh rotates the refresh token and yields working access + refresh tokens
    refreshed = sa.refresh_session(logged['refresh_token'], environ=env, firestore_client=db)
    assert refreshed['uid'] == uid
    assert refreshed['refresh_token'] != logged['refresh_token']
    assert sa.verify_access_token(refreshed['access_token'], environ=env, firestore_client=db) == uid

    # Replaying the already-rotated refresh token fails AND revokes active tokens
    with pytest.raises(sa.InvalidRefreshTokenError):
        sa.refresh_session(logged['refresh_token'], environ=env, firestore_client=db)

    with pytest.raises(firebase_auth.RevokedIdTokenError):
        sa.verify_access_token(refreshed['access_token'], environ=env, firestore_client=db)

    with pytest.raises(sa.InvalidRefreshTokenError):
        sa.refresh_session(refreshed['refresh_token'], environ=env, firestore_client=db)


def test_tampered_expired_and_wrong_secret_tokens_fail_closed():
    sa = _import_selfhost_auth()
    from firebase_admin import auth as firebase_auth

    db = FakeFirestoreClient()
    env = _native_env()
    reg = sa.register_user('bob@example.com', 'password1234', environ=env, firestore_client=db)
    uid = reg['uid']
    token = reg['access_token']

    # Tampered signature
    head, body, sig = token.split('.')
    tampered_sig = ('A' if sig[0] != 'A' else 'B') + sig[1:]
    with pytest.raises(firebase_auth.InvalidIdTokenError):
        sa.verify_access_token(f'{head}.{body}.{tampered_sig}', environ=env, firestore_client=db)

    # Signed with wrong secret
    wrong_secret_jwt = jwt.encode(
        {
            'sub': uid,
            'uid': uid,
            'typ': 'access',
            'ver': 1,
            'iss': 'omi-selfhost',
            'aud': 'omi-selfhost',
            'iat': int(time.time()),
            'exp': int(time.time()) + 3600,
        },
        'wrong-jwt-signing-secret-for-ci-only-not-for-production',
        algorithm='HS256',
    )
    with pytest.raises(firebase_auth.InvalidIdTokenError):
        sa.verify_access_token(wrong_secret_jwt, environ=env, firestore_client=db)

    # alg=none unsigned token
    none_jwt = jwt.encode(
        {
            'sub': uid,
            'uid': uid,
            'typ': 'access',
            'ver': 1,
            'iss': 'omi-selfhost',
            'aud': 'omi-selfhost',
            'iat': int(time.time()),
            'exp': int(time.time()) + 3600,
        },
        None,
        algorithm='none',
    )
    with pytest.raises(firebase_auth.InvalidIdTokenError):
        sa.verify_access_token(none_jwt, environ=env, firestore_client=db)

    # Expired token raises ExpiredIdTokenError (subclass of InvalidIdTokenError)
    expired_jwt = jwt.encode(
        {
            'sub': uid,
            'uid': uid,
            'typ': 'access',
            'ver': 1,
            'iss': 'omi-selfhost',
            'aud': 'omi-selfhost',
            'iat': int(time.time()) - 7200,
            'exp': int(time.time()) - 3600,
        },
        TEST_JWT_SECRET,
        algorithm='HS256',
    )
    with pytest.raises(firebase_auth.ExpiredIdTokenError):
        sa.verify_access_token(expired_jwt, environ=env, firestore_client=db)

    # Refresh token passed as Bearer access token fails
    with pytest.raises(firebase_auth.InvalidIdTokenError):
        sa.verify_access_token(reg['refresh_token'], environ=env, firestore_client=db)

    # Empty string fails
    with pytest.raises(firebase_auth.InvalidIdTokenError):
        sa.verify_access_token('', environ=env, firestore_client=db)


def test_single_user_and_allow_signup_policies_and_delete_cleanup():
    sa = _import_selfhost_auth()
    from firebase_admin import auth as firebase_auth

    db = FakeFirestoreClient()

    # Single-user mode allows only 1 active user until deleted
    single_env = _native_env(OMI_AUTH_SINGLE_USER='true')
    assert sa.get_auth_mode_info(environ=single_env, firestore_client=db)['can_register'] is True

    first = sa.register_user('owner@example.com', 'ownerpass123', environ=single_env, firestore_client=db)
    assert sa.get_auth_mode_info(environ=single_env, firestore_client=db)['can_register'] is False

    with pytest.raises(sa.SignupDisabledError) as exc:
        sa.register_user('second@example.com', 'secondpass123', environ=single_env, firestore_client=db)
    assert exc.value.status_code == 403

    # Delete owner -> tokens immediately fail, login fails, single-user slot freed
    sa.delete_user(first['uid'], delete_profile_doc=True, firestore_client=db)
    with pytest.raises(firebase_auth.RevokedIdTokenError):
        sa.verify_access_token(first['access_token'], environ=single_env, firestore_client=db)
    with pytest.raises(sa.InvalidRefreshTokenError):
        sa.refresh_session(first['refresh_token'], environ=single_env, firestore_client=db)
    with pytest.raises(sa.InvalidCredentialsError):
        sa.login_user('owner@example.com', 'ownerpass123', environ=single_env, firestore_client=db)

    # New owner can now register (even reusing the same email)
    assert sa.get_auth_mode_info(environ=single_env, firestore_client=db)['can_register'] is True
    replacement = sa.register_user('owner@example.com', 'newownerpass123', environ=single_env, firestore_client=db)
    assert replacement['uid'] != first['uid']

    # Disabling signup blocks public register, while bootstrap user works
    closed_db = FakeFirestoreClient()
    closed_env = _native_env(
        OMI_AUTH_ALLOW_SIGNUP='false',
        OMI_AUTH_BOOTSTRAP_EMAIL='admin@example.com',
        OMI_AUTH_BOOTSTRAP_PASSWORD='adminpassword123',
        OMI_AUTH_BOOTSTRAP_NAME='Admin',
    )
    with pytest.raises(sa.SignupDisabledError):
        sa.register_user('public@example.com', 'publicpass123', environ=closed_env, firestore_client=closed_db)
    boot_uid = sa.ensure_bootstrap_user_if_configured(environ=closed_env, firestore_client=closed_db)
    assert boot_uid is not None
    assert sa.ensure_bootstrap_user_if_configured(environ=closed_env, firestore_client=closed_db) == boot_uid
    boot_login = sa.login_user('admin@example.com', 'adminpassword123', environ=closed_env, firestore_client=closed_db)
    assert boot_login['uid'] == boot_uid


def test_endpoints_verify_token_fails_closed_even_with_local_development(monkeypatch):
    sa = _import_selfhost_auth()
    from firebase_admin import auth as firebase_auth

    db = FakeFirestoreClient()
    monkeypatch.setenv('ENCRYPTION_SECRET', 'test-encryption-secret-for-ci-only-not-for-production')
    monkeypatch.setenv('FIRESTORE_EMULATOR_HOST', '127.0.0.1:6565')
    monkeypatch.setenv('GOOGLE_CLOUD_PROJECT', 'omi-selfhost-unit')
    monkeypatch.setenv('OMI_AUTH_MODE', 'native')
    monkeypatch.setenv('OMI_AUTH_JWT_SECRET', TEST_JWT_SECRET)
    monkeypatch.setenv('LOCAL_DEVELOPMENT', 'true')
    monkeypatch.delenv('FIREBASE_AUTH_EMULATOR_HOST', raising=False)
    monkeypatch.setattr(sa, 'get_firestore_client', lambda: db)

    from utils.other import endpoints

    with pytest.raises(firebase_auth.InvalidIdTokenError):
        endpoints.verify_token('not-a-valid-jwt')

    reg = sa.register_user('failclosed@example.com', 'password1234', firestore_client=db)
    assert endpoints.verify_token(reg['access_token']) == reg['uid']
    assert endpoints.get_user(reg['uid']).email == 'failclosed@example.com'

    endpoints.delete_account(reg['uid'])
    with pytest.raises(firebase_auth.RevokedIdTokenError):
        endpoints.verify_token(reg['access_token'])


def test_firebase_auth_bridge_routes_to_native_store(monkeypatch):
    sa = _import_selfhost_auth()

    class _DummyAuthModule:
        pass

    db = FakeFirestoreClient()
    monkeypatch.setenv('OMI_AUTH_MODE', 'native')
    monkeypatch.setenv('OMI_AUTH_JWT_SECRET', TEST_JWT_SECRET)
    monkeypatch.delenv('FIREBASE_AUTH_EMULATOR_HOST', raising=False)
    monkeypatch.setattr(sa, 'get_firestore_client', lambda: db)

    dummy_mod = _DummyAuthModule()
    assert sa.install_firebase_auth_bridge(auth_module=dummy_mod) is True

    reg = sa.register_user('bridge@example.com', 'bridgepass123', display_name='Bridge', firestore_client=db)
    uid = reg['uid']

    claims = dummy_mod.verify_id_token(reg['access_token'])
    assert claims['uid'] == uid
    assert dummy_mod.get_user(uid).display_name == 'Bridge'
    assert dummy_mod.get_user_by_email('bridge@example.com').uid == uid

    updated = dummy_mod.update_user(uid, display_name='Bridge Updated')
    assert updated.display_name == 'Bridge Updated'

    dummy_mod.revoke_refresh_tokens(uid)
    from firebase_admin import auth as firebase_auth

    with pytest.raises(firebase_auth.RevokedIdTokenError):
        dummy_mod.verify_id_token(reg['access_token'])

    dummy_mod.delete_user(uid)
    with pytest.raises(firebase_auth.UserNotFoundError):
        dummy_mod.get_user(uid)


def test_selfhost_unlimited_env_resolution():
    sa = _import_selfhost_auth()

    assert sa.is_unlimited_selfhost({'OMI_AUTH_MODE': 'native', 'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET}) is False
    assert (
        sa.is_unlimited_selfhost(
            {'OMI_AUTH_MODE': 'native', 'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET, 'OMI_SELFHOST_UNLIMITED': 'false'}
        )
        is False
    )
    assert (
        sa.is_unlimited_selfhost(
            {'OMI_AUTH_MODE': 'native', 'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET, 'OMI_SELFHOST_UNLIMITED': 'true'}
        )
        is True
    )
    assert sa.is_unlimited_selfhost({'OMI_AUTH_MODE': 'firebase', 'OMI_SELFHOST_UNLIMITED': 'true'}) is False
    assert sa.is_unlimited_selfhost({'OMI_AUTH_MODE': 'bogus', 'OMI_SELFHOST_UNLIMITED': 'true'}) is False

    unlimited_env = {'OMI_AUTH_MODE': 'native', 'OMI_AUTH_JWT_SECRET': TEST_JWT_SECRET, 'OMI_SELFHOST_UNLIMITED': 'true'}
    assert sa.is_unlimited_selfhost_user('random-uuid-123', unlimited_env) is True
    assert sa.is_unlimited_selfhost_user('   ', unlimited_env) is False
    assert sa.is_unlimited_selfhost_user(None, unlimited_env) is False


def test_selfhost_unlimited_allowances_and_ui_flags(monkeypatch):
    sa = _import_selfhost_auth()

    db = FakeFirestoreClient()
    monkeypatch.setenv('ENCRYPTION_SECRET', 'test-encryption-secret-for-ci-only-not-for-production')
    monkeypatch.setenv('FIRESTORE_EMULATOR_HOST', '127.0.0.1:6565')
    monkeypatch.setenv('GOOGLE_CLOUD_PROJECT', 'omi-selfhost-unit')
    monkeypatch.setenv('OMI_AUTH_MODE', 'native')
    monkeypatch.setenv('OMI_AUTH_JWT_SECRET', TEST_JWT_SECRET)
    monkeypatch.setenv('OMI_SELFHOST_UNLIMITED', 'true')
    monkeypatch.delenv('FIREBASE_AUTH_EMULATOR_HOST', raising=False)
    monkeypatch.setattr(sa, 'get_firestore_client', lambda: db)

    reg = sa.register_user('unlimited@example.com', 'password1234', firestore_client=db)
    uid = reg['uid']

    from database import app_review_config
    from models.users import PlanType, SubscriptionStatus
    from routers import users as users_router
    from utils import funded_processing, screen_vector_entitlements, subscription as sub_utils
    from utils.stt import allowance_watch

    for platform in ('android', 'ios', 'macos', 'web', None):
        assert app_review_config.should_hide_subscription_ui(uid, platform, '1.0.0') is True

    tx_allowance = sub_utils.resolve_transcription_allowance(uid, source='android')
    assert tx_allowance.mode == 'managed'
    assert tx_allowance.managed is True
    assert tx_allowance.remaining_seconds is None
    assert tx_allowance.limit_seconds is None
    assert tx_allowance.reason == 'selfhost_unlimited'
    assert sub_utils.has_transcription_credits(uid, source='android') is True
    assert sub_utils.get_remaining_transcription_seconds(uid, source='android') is None

    proc_allowance = sub_utils.resolve_conversation_processing_allowance(uid, source='android')
    assert proc_allowance.allowed is True
    assert proc_allowance.remaining_seconds is None
    assert proc_allowance.reason == 'selfhost_unlimited'
    assert sub_utils.has_conversation_processing_credits(uid, source='android') is True
    assert sub_utils.should_skip_omi_paid_postprocessing(uid, uses_custom_stt=True) is False
    assert sub_utils.should_defer_desktop_processing(uid) is False

    chat_snapshot = sub_utils.get_chat_quota_snapshot(uid, platform='android')
    assert chat_snapshot['plan'] == PlanType.unlimited
    assert chat_snapshot['limit'] is None
    assert chat_snapshot['allowed'] is True
    assert chat_snapshot['is_overage_plan'] is False
    sub_utils.enforce_chat_quota(uid, platform='android')

    assert funded_processing.allowance(uid).reason == 'selfhost_unlimited'
    assert funded_processing.paid_owner(uid) is True
    assert allowance_watch.entitlement(uid) == ('exempt', None)
    assert screen_vector_entitlements.resolve_subscription(uid, None)['capabilities']['cloud_screen_vectors'] is True

    already_read: Dict[str, Any] = {}
    resp = users_router._user_subscription_response(uid, 'android', '1.0.0', already_read, None)
    assert resp.show_subscription_ui is False
    assert resp.trial_eligible is False
    assert resp.available_plans == []
    assert resp.transcription_seconds_limit == 0
    assert resp.subscription.plan == PlanType.unlimited
    assert resp.subscription.status == SubscriptionStatus.active
    assert resp.subscription.limits.transcription_seconds is None
    assert resp.subscription.limits.chat_questions_per_month is None
    assert resp.chat_quota_allowed is True
    assert resp.phone_call_quota is not None
    assert resp.phone_call_quota.has_access is True
    assert resp.phone_call_quota.is_paid is True

    # Opt-in guard: disabling OMI_SELFHOST_UNLIMITED restores standard checks.
    monkeypatch.setenv('OMI_SELFHOST_UNLIMITED', 'false')
    monkeypatch.setattr(app_review_config, 'get_review_config', lambda _platform: {})
    assert app_review_config.should_hide_subscription_ui(uid, 'android', '1.0.0') is False
    assert sub_utils.resolve_transcription_allowance(uid, source='android', subscription=None).reason != 'selfhost_unlimited'


# ---------------------------------------------------------------------------
# Container integration tests (real postgres:16 + kor + redis + omi-backend,
# zero Firebase Auth emulator)
# ---------------------------------------------------------------------------


def _require_integration_url() -> str:
    if not BASE_URL:
        pytest.skip('OMI_AUTH_TEST_BASE_URL not set; skipping container integration test')
    return BASE_URL


@pytest.mark.integration
def test_integration_health_and_mode():
    url = _require_integration_url()
    with httpx.Client(base_url=url, timeout=15.0) as client:
        r_health = client.get('/v1/health')
        assert r_health.status_code == 200
        assert r_health.json()['status'] == 'ok'

        r_mode = client.get('/v1/auth/mode')
        assert r_mode.status_code == 200
        body = r_mode.json()
        assert body['mode'] == 'native'
        assert body['allow_signup'] is True
        assert body['can_register'] is True


@pytest.mark.integration
def test_integration_missing_and_tampered_tokens_return_401():
    url = _require_integration_url()
    with httpx.Client(base_url=url, timeout=15.0) as client:
        # Missing Authorization header
        assert client.get('/v1/auth/me').status_code == 401
        assert client.get('/v1/users/profile').status_code == 401

        # Malformed headers
        for bad_header in ('', 'Bearer', 'Bearer invalid', 'Basic dXNlcjpwYXNz', 'Token abc.def.ghi'):
            headers = {'Authorization': bad_header} if bad_header else {}
            assert client.get('/v1/auth/me', headers=headers).status_code == 401
            assert client.get('/v1/users/profile', headers=headers).status_code == 401

        # Wrong-secret JWT
        forged = jwt.encode(
            {
                'sub': 'forged-user',
                'uid': 'forged-user',
                'typ': 'access',
                'ver': 1,
                'iss': 'omi-selfhost',
                'aud': 'omi-selfhost',
                'iat': int(time.time()),
                'exp': int(time.time()) + 3600,
            },
            'attacker-wrong-jwt-secret-for-ci-only-not-for-production',
            algorithm='HS256',
        )
        assert client.get('/v1/auth/me', headers={'Authorization': f'Bearer {forged}'}).status_code == 401
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {forged}'}).status_code == 401

        # alg=none JWT
        unsigned = jwt.encode(
            {
                'sub': 'forged-user',
                'uid': 'forged-user',
                'typ': 'access',
                'ver': 1,
                'iss': 'omi-selfhost',
                'aud': 'omi-selfhost',
                'iat': int(time.time()),
                'exp': int(time.time()) + 3600,
            },
            None,
            algorithm='none',
        )
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {unsigned}'}).status_code == 401


@pytest.mark.integration
def test_integration_register_login_refresh_access_and_delete_account():
    url = _require_integration_url()
    email = f'auth-flow-{int(time.time() * 1000)}@example.com'
    password = 'strong-password-1234'

    with httpx.Client(base_url=url, timeout=20.0) as client:
        # 1. Register
        r_reg = client.post('/v1/auth/register', json={'email': email, 'password': password, 'name': 'Integration User'})
        assert r_reg.status_code == 201, r_reg.text
        reg = r_reg.json()
        uid = reg['uid']
        access_1 = reg['access_token']
        refresh_1 = reg['refresh_token']
        assert reg['id_token'] == access_1
        assert reg['token_type'] == 'bearer'

        # Duplicate registration rejected
        r_dup = client.post('/v1/auth/register', json={'email': email.upper(), 'password': password})
        assert r_dup.status_code == 409

        # 2. Valid JWT accesses protected routes (/v1/auth/me and Omi's /v1/users/profile)
        r_me = client.get('/v1/auth/me', headers={'Authorization': f'Bearer {access_1}'})
        assert r_me.status_code == 200, r_me.text
        assert r_me.json()['uid'] == uid
        assert r_me.json()['email'] == email

        r_profile = client.get('/v1/users/profile', headers={'Authorization': f'Bearer {access_1}'})
        assert r_profile.status_code == 200, r_profile.text
        assert r_profile.json()['uid'] == uid

        # Tampered live JWT rejected with 401
        head, body, sig = access_1.split('.')
        bad_sig = ('Z' if sig[-1] != 'Z' else 'Y')
        tampered = f'{head}.{body}.{sig[:-1]}{bad_sig}'
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {tampered}'}).status_code == 401

        # Refresh token cannot be used as Bearer access token
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {refresh_1}'}).status_code == 401

        # 3. Login (wrong password -> 401, right password -> 200)
        assert client.post('/v1/auth/login', json={'email': email, 'password': 'wrong-password'}).status_code == 401
        r_login = client.post('/v1/auth/login', json={'email': email, 'password': password})
        assert r_login.status_code == 200, r_login.text
        login_data = r_login.json()
        assert login_data['uid'] == uid
        refresh_2 = login_data['refresh_token']

        # 4. Refresh rotates refresh token and issues new working JWT
        r_ref = client.post('/v1/auth/refresh', json={'refresh_token': refresh_2})
        assert r_ref.status_code == 200, r_ref.text
        ref_data = r_ref.json()
        access_3 = ref_data['access_token']
        refresh_3 = ref_data['refresh_token']
        assert refresh_3 != refresh_2
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {access_3}'}).status_code == 200

        # Replaying old rotated refresh token fails with 401 and invalidates active tokens
        assert client.post('/v1/auth/refresh', json={'refresh_token': refresh_2}).status_code == 401
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {access_3}'}).status_code == 401

        # Re-login to obtain fresh token before deleting account
        r_login2 = client.post('/v1/auth/login', json={'email': email, 'password': password})
        assert r_login2.status_code == 200
        access_4 = r_login2.json()['access_token']
        refresh_4 = r_login2.json()['refresh_token']

        # 5. Delete account via /v1/auth/account
        r_del = client.delete('/v1/auth/account', headers={'Authorization': f'Bearer {access_4}'})
        assert r_del.status_code == 200, r_del.text
        assert r_del.json()['deleted'] is True

        # Old JWT, refresh token, and password login all fail with 401 immediately
        assert client.get('/v1/auth/me', headers={'Authorization': f'Bearer {access_4}'}).status_code == 401
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {access_4}'}).status_code == 401
        assert client.post('/v1/auth/refresh', json={'refresh_token': refresh_4}).status_code == 401
        assert client.post('/v1/auth/login', json={'email': email, 'password': password}).status_code == 401


@pytest.mark.integration
def test_integration_omi_users_delete_account_endpoint():
    """Verify Omi's standard DELETE /v1/users/delete-account revokes and deletes the native auth account."""
    url = _require_integration_url()
    email = f'omi-delete-{int(time.time() * 1000)}@example.com'
    password = 'delete-me-password-123'

    with httpx.Client(base_url=url, timeout=20.0) as client:
        r_reg = client.post('/v1/auth/register', json={'email': email, 'password': password, 'name': 'Delete Test'})
        assert r_reg.status_code == 201, r_reg.text
        access_token = r_reg.json()['access_token']
        refresh_token = r_reg.json()['refresh_token']

        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {access_token}'}).status_code == 200

        r_del = client.request(
            'DELETE',
            '/v1/users/delete-account',
            headers={'Authorization': f'Bearer {access_token}'},
            json={'reason': 'integration-test'},
        )
        assert r_del.status_code == 200, r_del.text
        assert r_del.json()['status'] == 'ok'

        # Synchronous revocation: access and refresh tokens are invalid immediately
        assert client.get('/v1/users/profile', headers={'Authorization': f'Bearer {access_token}'}).status_code == 401
        assert client.post('/v1/auth/refresh', json={'refresh_token': refresh_token}).status_code == 401

        # Wait briefly for inline background wipe to remove native auth record
        deleted_in_store = False
        for _ in range(30):
            r_login = client.post('/v1/auth/login', json={'email': email, 'password': password})
            if r_login.status_code == 401:
                deleted_in_store = True
                break
            time.sleep(0.25)
        assert deleted_in_store, 'Expected inline account deletion wipe to remove native auth user'


@pytest.mark.integration
def test_integration_unlimited_selfhost_subscription():
    """Verify freshly registered random-UUID native user receives unlimited entitlements and hidden paywall."""
    url = _require_integration_url()
    email = f'unlimited-flow-{int(time.time() * 1000)}@example.com'
    password = 'strong-password-1234'

    with httpx.Client(base_url=url, timeout=20.0) as client:
        r_reg = client.post('/v1/auth/register', json={'email': email, 'password': password, 'name': 'Unlimited User'})
        assert r_reg.status_code == 201, r_reg.text
        reg = r_reg.json()
        access_token = reg['access_token']
        headers = {'Authorization': f'Bearer {access_token}', 'X-App-Platform': 'android', 'X-App-Version': '1.0.531'}

        r_sub = client.get('/v1/users/me/subscription', headers=headers)
        assert r_sub.status_code == 200, r_sub.text
        body = r_sub.json()
        assert body['show_subscription_ui'] is False
        assert body['trial_eligible'] is False
        assert body['available_plans'] == []
        assert body['transcription_seconds_limit'] == 0
        assert body['subscription']['plan'] == 'unlimited'
        assert body['subscription']['status'] == 'active'
        assert body['subscription']['limits']['transcription_seconds'] is None
        assert body['subscription']['limits']['chat_questions_per_month'] is None
        assert body['transcription_allowance'] == {
            'mode': 'managed',
            'remaining_seconds': None,
            'reason': 'selfhost_unlimited',
        }
        assert body['chat_quota_allowed'] is True
        assert body['phone_call_quota']['has_access'] is True
        assert body['phone_call_quota']['is_paid'] is True
        assert body['cloud_screen_vectors'] is True

        # Without mobile headers (e.g. generic HTTP client), subscription UI must still remain hidden.
        r_sub_plain = client.get('/v1/users/me/subscription', headers={'Authorization': f'Bearer {access_token}'})
        assert r_sub_plain.status_code == 200, r_sub_plain.text
        assert r_sub_plain.json()['show_subscription_ui'] is False
        assert r_sub_plain.json()['trial_eligible'] is False

        r_quota = client.get('/v1/users/me/usage-quota', headers=headers)
        assert r_quota.status_code == 200, r_quota.text
        quota = r_quota.json()
        assert quota['allowed'] is True
        assert quota['limit'] is None
        assert quota['plan_type'] == 'unlimited'

        assert client.delete('/v1/auth/account', headers={'Authorization': f'Bearer {access_token}'}).status_code == 200


@pytest.mark.integration
def test_integration_single_user_mode():
    if not SINGLE_USER_URL:
        pytest.skip('OMI_AUTH_TEST_SINGLE_USER_URL not set; skipping single-user container integration test')

    with httpx.Client(base_url=SINGLE_USER_URL, timeout=20.0) as client:
        r_mode1 = client.get('/v1/auth/mode')
        assert r_mode1.status_code == 200
        assert r_mode1.json()['single_user'] is True
        assert r_mode1.json()['can_register'] is True

        r_owner = client.post(
            '/v1/auth/register',
            json={'email': 'solo-owner@example.com', 'password': 'solo-owner-pass-123', 'name': 'Solo Owner'},
        )
        assert r_owner.status_code == 201, r_owner.text
        owner_token = r_owner.json()['access_token']

        # Single-user test service leaves OMI_SELFHOST_UNLIMITED unset, verifying opt-in behavior.
        r_sub_opt_out = client.get(
            '/v1/users/me/subscription',
            headers={'Authorization': f'Bearer {owner_token}', 'X-App-Platform': 'android'},
        )
        assert r_sub_opt_out.status_code == 200, r_sub_opt_out.text
        opt_out_body = r_sub_opt_out.json()
        assert opt_out_body['show_subscription_ui'] is True
        assert opt_out_body['subscription']['plan'] == 'basic'
        assert opt_out_body['transcription_allowance']['reason'] != 'selfhost_unlimited'

        r_mode2 = client.get('/v1/auth/mode')
        assert r_mode2.status_code == 200
        assert r_mode2.json()['has_users'] is True
        assert r_mode2.json()['can_register'] is False

        r_second = client.post(
            '/v1/auth/register',
            json={'email': 'intruder@example.com', 'password': 'second-user-password'},
        )
        assert r_second.status_code == 403

        # Delete owner -> single-user slot opens again
        assert client.delete('/v1/auth/account', headers={'Authorization': f'Bearer {owner_token}'}).status_code == 200
        r_new_owner = client.post(
            '/v1/auth/register',
            json={'email': 'new-solo-owner@example.com', 'password': 'new-owner-pass-123'},
        )
        assert r_new_owner.status_code == 201
        assert client.delete(
            '/v1/auth/account',
            headers={'Authorization': f'Bearer {r_new_owner.json()["access_token"]}'},
        ).status_code == 200
