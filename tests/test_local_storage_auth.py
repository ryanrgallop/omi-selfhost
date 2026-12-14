"""Unit and container integration tests for /_local/storage auth and HTTPS proxy link rewriting."""

from __future__ import annotations

import datetime
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
import httpx
import pytest

TEST_JWT_SECRET = 'test-jwt-signing-secret-for-local-storage-auth-unit-tests-only'
INTERNAL_BASE = 'http://omi-backend:8080/_local/storage'


def _configure_local_storage(monkeypatch, tmp_path: Path, *, with_auth: bool = True) -> Path:
    state_root = tmp_path / 'state'
    storage_root = state_root / 'storage'
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('OMI_HARNESS_STATE_ROOT', str(state_root))
    monkeypatch.setenv('OMI_LOCAL_STORAGE_ROOT', str(storage_root))
    monkeypatch.setenv('OMI_LOCAL_STORAGE_BASE_URL', INTERNAL_BASE)
    monkeypatch.setenv('FIREBASE_PROJECT_ID', 'demo-omi-selfhost')
    monkeypatch.setenv('FIRESTORE_EMULATOR_HOST', 'kor:6565')
    monkeypatch.delenv('OMI_LOCAL_STORAGE_AUTH', raising=False)
    monkeypatch.delenv('OMI_LOCAL_STORAGE_SIGNING_SECRET', raising=False)
    if with_auth:
        monkeypatch.setenv('OMI_AUTH_MODE', 'native')
        monkeypatch.setenv('OMI_AUTH_JWT_SECRET', TEST_JWT_SECRET)
    else:
        monkeypatch.delenv('OMI_AUTH_MODE', raising=False)
        monkeypatch.delenv('OMI_AUTH_JWT_SECRET', raising=False)
    return storage_root


def _make_storage_app(storage_root: Path, *, token_map: dict[str, str] | None = None) -> FastAPI:
    from utils.other.local_storage_auth import AuthenticatedLocalStorage

    tokens = token_map or {}

    def verify(token: str) -> str | None:
        if token not in tokens:
            raise ValueError('invalid token')
        return tokens[token]

    app = FastAPI()
    app.mount(
        '/_local/storage',
        AuthenticatedLocalStorage(StaticFiles(directory=storage_root), token_verifier=verify),
        name='local-storage',
    )
    return app


def test_signed_url_roundtrip_and_expiry(monkeypatch, tmp_path: Path):
    from utils.other.local_storage import LocalStorageClient

    storage_root = _configure_local_storage(monkeypatch, tmp_path, with_auth=True)
    client = LocalStorageClient(storage_root)
    blob = client.bucket('speech-profiles').blob('user-1/speech profile.wav')
    payload = b'RIFF-test-wav-payload-bytes'
    blob.upload_from_string(payload, content_type='audio/wav')

    signed_url = blob.generate_signed_url(expiration=datetime.timedelta(minutes=10))
    parsed = urlsplit(signed_url)
    qs = parse_qs(parsed.query)
    assert 'exp' in qs and 'sig' in qs
    assert parsed.path == '/_local/storage/speech-profiles/user-1/speech%20profile.wav'

    app = _make_storage_app(storage_root, token_map={'tok-1': 'user-1', 'tok-2': 'user-2'})
    http = TestClient(app)

    # Unsigned fails closed.
    r_unsigned = http.get(parsed.path)
    assert r_unsigned.status_code == 401

    # Valid signed URL succeeds without Authorization header.
    r_signed = http.get(f'{parsed.path}?{parsed.query}')
    assert r_signed.status_code == 200
    assert r_signed.content == payload

    # Range request succeeds for mobile audio seeking.
    r_range = http.get(f'{parsed.path}?{parsed.query}', headers={'Range': 'bytes=0-3'})
    assert r_range.status_code == 206
    assert r_range.content == payload[:4]

    # Tampered signature fails closed.
    bad_sig = qs['sig'][0][:-2] + ('AA' if not qs['sig'][0].endswith('AA') else 'BB')
    r_tampered = http.get(f"{parsed.path}?exp={qs['exp'][0]}&sig={bad_sig}")
    assert r_tampered.status_code == 401

    # Expired signature fails closed.
    expired_url = blob.generate_signed_url(expiration=datetime.timedelta(seconds=-10))
    exp_parsed = urlsplit(expired_url)
    r_expired = http.get(f'{exp_parsed.path}?{exp_parsed.query}')
    assert r_expired.status_code == 401


def test_bearer_jwt_owner_isolation_and_dotfile_block(monkeypatch, tmp_path: Path):
    from utils.other.local_storage import LocalStorageClient

    storage_root = _configure_local_storage(monkeypatch, tmp_path, with_auth=True)
    client = LocalStorageClient(storage_root)

    profile_blob = client.bucket('speech-profiles').blob('user-a/speech_profile.wav')
    profile_blob.upload_from_string(b'user-a-profile')

    playback_blob = client.bucket('audio-derived').blob('playback/user-a/conv-1/audio.mp3')
    playback_blob.upload_from_string(b'user-a-mp3')

    logo_blob = client.bucket('plugins-logos').blob('app-1.png')
    logo_blob.upload_from_string(b'png-bytes')

    app = _make_storage_app(storage_root, token_map={'tok-a': 'user-a', 'tok-b': 'user-b'})
    http = TestClient(app)

    # Owner Bearer token works on direct and prefixed user buckets.
    r_owner = http.get('/_local/storage/speech-profiles/user-a/speech_profile.wav', headers={'Authorization': 'Bearer tok-a'})
    assert r_owner.status_code == 200
    assert r_owner.content == b'user-a-profile'

    r_owner_pb = http.get(
        '/_local/storage/audio-derived/playback/user-a/conv-1/audio.mp3',
        headers={'Authorization': 'Bearer tok-a'},
    )
    assert r_owner_pb.status_code == 200
    assert r_owner_pb.content == b'user-a-mp3'

    # Different user Bearer token is rejected with 403.
    r_other = http.get('/_local/storage/speech-profiles/user-a/speech_profile.wav', headers={'Authorization': 'Bearer tok-b'})
    assert r_other.status_code == 403

    r_other_pb = http.get(
        '/_local/storage/audio-derived/playback/user-a/conv-1/audio.mp3',
        headers={'Authorization': 'Bearer tok-b'},
    )
    assert r_other_pb.status_code == 403

    # Invalid Bearer token is rejected with 401.
    r_bad_tok = http.get('/_local/storage/speech-profiles/user-a/speech_profile.wav', headers={'Authorization': 'Bearer nope'})
    assert r_bad_tok.status_code == 401

    # Unowned shared bucket requires signed URL (Bearer alone is rejected with 403).
    r_logo_bearer = http.get('/_local/storage/plugins-logos/app-1.png', headers={'Authorization': 'Bearer tok-a'})
    assert r_logo_bearer.status_code == 403
    logo_signed = urlsplit(logo_blob.public_url)
    r_logo_signed = http.get(f'{logo_signed.path}?{logo_signed.query}')
    assert r_logo_signed.status_code == 200
    assert r_logo_signed.content == b'png-bytes'

    # Internal .metadata files are always blocked with 403.
    r_meta = http.get(
        '/_local/storage/.metadata/speech-profiles/user-a/speech_profile.wav.json',
        headers={'Authorization': 'Bearer tok-a'},
    )
    assert r_meta.status_code == 403

    # Non-GET/HEAD methods are rejected with 405.
    r_post = http.post('/_local/storage/speech-profiles/user-a/speech_profile.wav', headers={'Authorization': 'Bearer tok-a'})
    assert r_post.status_code == 405


def test_proxy_https_link_rewriting_with_public_url(monkeypatch):
    from utils.other.local_storage_phone_links import LocalStoragePhoneLinksMiddleware, install_phone_links

    sample_signed = f'{INTERNAL_BASE}/audio-derived/playback/u1/c1/a.mp3?exp=1999999999&sig=abc123'

    def _build(public_url: str | None = 'https://omi.example.com', phone_hosts: frozenset[str] = frozenset({'localhost:8000', '127.0.0.1:8000'})):
        app = FastAPI()

        @app.get('/urls')
        def urls():
            return {'signed_url': sample_signed}

        app.add_middleware(
            LocalStoragePhoneLinksMiddleware,
            internal_base=INTERNAL_BASE,
            phone_hosts=phone_hosts,
            public_url=public_url,
        )
        return app

    # Host matches OMI_PUBLIC_URL + X-Forwarded-Proto: https -> https://omi.example.com/...
    client = TestClient(_build(), base_url='http://omi.example.com')
    resp = client.get('/urls', headers={'X-Forwarded-Proto': 'https'})
    assert resp.status_code == 200
    assert resp.json()['signed_url'] == 'https://omi.example.com/_local/storage/audio-derived/playback/u1/c1/a.mp3?exp=1999999999&sig=abc123'
    assert int(resp.headers['content-length']) == len(resp.content)

    # Proxy preserves internal Host or loopback Host, sets X-Forwarded-Proto: https -> uses OMI_PUBLIC_URL.
    client_internal = TestClient(_build(), base_url='http://omi-backend:8080')
    resp_xfp = client_internal.get('/urls', headers={'X-Forwarded-Proto': 'https'})
    assert resp_xfp.json()['signed_url'].startswith('https://omi.example.com/_local/storage/')

    client_loopback = TestClient(_build(), base_url='http://127.0.0.1:8000')
    resp_lb_xfp = client_loopback.get('/urls', headers={'X-Forwarded-Proto': 'https'})
    assert resp_lb_xfp.json()['signed_url'].startswith('https://omi.example.com/_local/storage/')

    # Internal service call over plain HTTP (no X-Forwarded-Proto) keeps internal base untouched.
    resp_plain_internal = client_internal.get('/urls')
    assert resp_plain_internal.json()['signed_url'] == sample_signed

    # Untrusted Host without OMI_PUBLIC_URL is never reflected.
    client_no_pub = TestClient(_build(public_url=None), base_url='http://evil.example')
    assert client_no_pub.get('/urls', headers={'X-Forwarded-Proto': 'https'}).json()['signed_url'] == sample_signed

    # Untrusted Host WITH OMI_PUBLIC_URL + X-Forwarded-Proto never reflects evil.example.
    client_evil = TestClient(_build(), base_url='http://evil.example')
    assert client_evil.get('/urls', headers={'X-Forwarded-Proto': 'https'}).json()['signed_url'].startswith(
        'https://omi.example.com/_local/storage/'
    )

    # install_phone_links enables middleware when only OMI_PUBLIC_URL is configured.
    monkeypatch.delenv('OMI_LOCAL_STORAGE_PHONE_HOSTS', raising=False)
    monkeypatch.setenv('OMI_LOCAL_STORAGE_BASE_URL', INTERNAL_BASE)
    monkeypatch.setenv('OMI_PUBLIC_URL', 'https://omi.example.com')
    app = FastAPI()
    assert install_phone_links(app) is True
    assert any(m.cls is LocalStoragePhoneLinksMiddleware for m in app.user_middleware)


@pytest.mark.integration
def test_live_container_storage_auth_and_https_proxy_rewrite():
    base_url = os.environ['OMI_STORAGE_TEST_BASE_URL'].rstrip('/')
    storage_root = Path(os.environ['OMI_STORAGE_TEST_ROOT'])
    expected_public = os.environ.get('OMI_STORAGE_TEST_PUBLIC_URL', 'https://omi.example.com').rstrip('/')

    with httpx.Client(base_url=base_url, timeout=20.0) as client:
        # Register two isolated native users.
        reg_a = client.post(
            '/v1/auth/register',
            json={'email': 'storage-owner@example.com', 'password': 'StrongPassword123!', 'name': 'Owner'},
        )
        assert reg_a.status_code == 201, reg_a.text
        user_a = reg_a.json()
        uid_a = user_a['uid']
        tok_a = user_a['access_token']

        reg_b = client.post(
            '/v1/auth/register',
            json={'email': 'storage-other@example.com', 'password': 'StrongPassword123!', 'name': 'Other'},
        )
        assert reg_b.status_code == 201, reg_b.text
        tok_b = reg_b.json()['access_token']

        # Seed real files in the shared omi_state volume for user A.
        wav_bytes = b'RIFF\x24\x00\x00\x00WAVEfmt-live-container-test-bytes'
        wav_path = storage_root / 'speech-profiles' / uid_a / 'speech_profile.wav'
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        wav_path.write_bytes(wav_bytes)

        meta_path = storage_root / '.metadata' / 'speech-profiles' / uid_a / 'speech_profile.wav.json'
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text('{"secret": "internal"}')

        mp3_bytes = b'ID3-playback-audio-bytes-for-container-test'
        mp3_path = storage_root / 'audio-derived' / 'playback' / uid_a / 'conv-1' / 'clip.mp3'
        mp3_path.parent.mkdir(parents=True, exist_ok=True)
        mp3_path.write_bytes(mp3_bytes)

        # 1. Proxied HTTPS request rewrites storage link to https://omi.example.com/_local/storage/...
        r_https = client.get(
            '/v4/speech-profile',
            headers={
                'Authorization': f'Bearer {tok_a}',
                'Host': 'omi.example.com',
                'X-Forwarded-Proto': 'https',
            },
        )
        assert r_https.status_code == 200, r_https.text
        signed_https_url = r_https.json()['url']
        assert signed_https_url is not None
        assert signed_https_url.startswith(f'{expected_public}/_local/storage/speech-profiles/{uid_a}/speech_profile.wav?'), (
            f'Unexpected rewritten URL: {signed_https_url}'
        )
        parsed = urlsplit(signed_https_url)
        qs = parse_qs(parsed.query)
        assert 'exp' in qs and 'sig' in qs

        # Also verify X-Forwarded-Proto: https with internal Host rewrites to OMI_PUBLIC_URL.
        r_https_internal_host = client.get(
            '/v4/speech-profile',
            headers={
                'Authorization': f'Bearer {tok_a}',
                'X-Forwarded-Proto': 'https',
            },
        )
        assert r_https_internal_host.status_code == 200, r_https_internal_host.text
        assert r_https_internal_host.json()['url'].startswith(f'{expected_public}/_local/storage/')

        # Internal plain-HTTP request keeps internal base URL untouched.
        r_internal = client.get('/v4/speech-profile', headers={'Authorization': f'Bearer {tok_a}'})
        assert r_internal.status_code == 200, r_internal.text
        assert r_internal.json()['url'].startswith(f'{INTERNAL_BASE}/speech-profiles/{uid_a}/speech_profile.wav?')

        # 2. Unsigned GET /_local/storage/... fails closed (401).
        r_unsigned = client.get(parsed.path)
        assert r_unsigned.status_code == 401, f'Expected 401 unsigned, got {r_unsigned.status_code}'

        # 3. Signed URL (without Authorization header) returns 200 with exact bytes.
        r_signed = client.get(f'{parsed.path}?{parsed.query}')
        assert r_signed.status_code == 200, f'Expected 200 signed, got {r_signed.status_code} {r_signed.text}'
        assert r_signed.content == wav_bytes

        # 4. Signed URL supports HTTP Range requests (206).
        r_range = client.get(f'{parsed.path}?{parsed.query}', headers={'Range': 'bytes=0-3'})
        assert r_range.status_code == 206
        assert r_range.content == wav_bytes[:4]

        # 5. Tampered signature and expired timestamp fail closed (401).
        r_tampered = client.get(f"{parsed.path}?exp={qs['exp'][0]}&sig=tampered")
        assert r_tampered.status_code == 401
        r_expired = client.get(f"{parsed.path}?exp=1&sig={qs['sig'][0]}")
        assert r_expired.status_code == 401

        # 6. Bearer JWT matching owning uid returns 200; other user's Bearer JWT returns 403.
        r_owner = client.get(parsed.path, headers={'Authorization': f'Bearer {tok_a}'})
        assert r_owner.status_code == 200
        assert r_owner.content == wav_bytes

        r_other = client.get(parsed.path, headers={'Authorization': f'Bearer {tok_b}'})
        assert r_other.status_code == 403

        # 7. Prefixed audio-derived playback path enforces owner isolation.
        pb_path = f'/_local/storage/audio-derived/playback/{uid_a}/conv-1/clip.mp3'
        assert client.get(pb_path).status_code == 401
        r_pb_owner = client.get(pb_path, headers={'Authorization': f'Bearer {tok_a}'})
        assert r_pb_owner.status_code == 200
        assert r_pb_owner.content == mp3_bytes
        assert client.get(pb_path, headers={'Authorization': f'Bearer {tok_b}'}).status_code == 403

        # 8. Internal .metadata directory is blocked with 403 even with owner Bearer JWT.
        r_meta = client.get(
            f'/_local/storage/.metadata/speech-profiles/{uid_a}/speech_profile.wav.json',
            headers={'Authorization': f'Bearer {tok_a}'},
        )
        assert r_meta.status_code == 403
