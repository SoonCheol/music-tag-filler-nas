"""Mobile edit tokens. Administration is authenticated by the reverse proxy."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

_LOCK = threading.RLock()
_FILENAME = 'mobile-tokens.json'
_TOKEN = re.compile(r'mtf_[A-Za-z0-9_-]{43}')
_HEADERS = {'Cache-Control': 'no-store', 'Pragma': 'no-cache',
            'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff'}


class CreateToken(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(default='Music Assistant KOR', min_length=1, max_length=80)


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _read(root):
    path = Path(root) / _FILENAME
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
        rows = doc['tokens']
        if doc['version'] != 1 or not isinstance(rows, list):
            raise ValueError('format')
        ids = set()
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {'id', 'name', 'created_at', 'sha256'}
                    or not all(isinstance(row[k], str) for k in row)
                    or not re.fullmatch(r'[0-9a-f]{32}', row['id'])
                    or not re.fullmatch(r'[0-9a-f]{64}', row['sha256'])
                    or row['id'] in ids):
                raise ValueError('record')
            ids.add(row['id'])
        return rows
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, '토큰 관리 기록을 읽을 수 없습니다') from exc


def _write(root, rows):
    path = Path(root) / _FILENAME
    name = None
    try:
        fd, name = tempfile.mkstemp(prefix='.mobile-tokens-', dir=path.parent)
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump({'version': 1, 'tokens': rows}, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        if os.name == 'posix':
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError as exc:
        raise HTTPException(503, '토큰 관리 기록을 저장할 수 없습니다') from exc
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


def authorized(root, authorization, legacy_token):
    if not authorization.startswith('Bearer '):
        return False
    value = authorization[7:]
    if legacy_token and hmac.compare_digest(value.encode(), legacy_token.encode()):
        return True
    if not _TOKEN.fullmatch(value):
        return False
    digest = _digest(value)
    with _LOCK:
        return any(hmac.compare_digest(digest, row['sha256']) for row in _read(root))


def _admin(request, *, mutate=False):
    # Only the authenticated reverse proxy may inject this secret header. Never
    # trust a Remote-User header supplied directly by a LAN client.
    key = os.getenv('MOBILE_TOKEN_ADMIN_PROXY_KEY', '').strip()
    supplied = request.headers.get('x-metafill-admin-key', '')
    if len(key) < 32 or not supplied or not hmac.compare_digest(key.encode(), supplied.encode()):
        raise HTTPException(403, '로그인한 MetaFill 웹 주소에서 접근하세요', headers=_HEADERS)
    if mutate and request.headers.get('x-requested-with') != 'MetaFill-Token-Admin':
        raise HTTPException(403, '허용되지 않은 토큰 관리 요청입니다', headers=_HEADERS)


def _public(row):
    return {k: row[k] for k in ('id', 'name', 'created_at')}


def router(data_root):
    routes = APIRouter()

    @routes.get('/mobile-tokens', include_in_schema=False)
    def page(request: Request):
        _admin(request)
        return FileResponse(Path(__file__).with_name('mobile_tokens.html'), headers={
            **_HEADERS, 'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
            'X-Frame-Options': 'DENY'})

    @routes.get('/api/mobile-token-admin')
    def list_tokens(request: Request):
        _admin(request)
        with _LOCK:
            rows = [_public(row) for row in _read(data_root())]
        return JSONResponse({'tokens': rows, 'legacy_enabled': bool(os.getenv('MOBILE_TAG_API_TOKEN', '').strip())}, headers=_HEADERS)

    @routes.post('/api/mobile-token-admin', status_code=201)
    def create_token(payload: CreateToken, request: Request):
        _admin(request, mutate=True)
        name = payload.name.strip()
        if not name:
            raise HTTPException(422, '토큰 이름을 입력하세요', headers=_HEADERS)
        token = 'mtf_' + secrets.token_urlsafe(32)
        row = {'id': secrets.token_hex(16), 'name': name,
               'created_at': datetime.now(timezone.utc).isoformat(), 'sha256': _digest(token)}
        with _LOCK:
            root = data_root()
            rows = _read(root)
            rows.append(row)
            _write(root, rows)
        return JSONResponse({**_public(row), 'token': token}, status_code=201, headers=_HEADERS)

    @routes.delete('/api/mobile-token-admin/{token_id}')
    def delete_token(token_id: str, request: Request):
        _admin(request, mutate=True)
        with _LOCK:
            root = data_root()
            rows = _read(root)
            remaining = [row for row in rows if row['id'] != token_id]
            if len(remaining) == len(rows):
                raise HTTPException(404, '토큰을 찾을 수 없습니다', headers=_HEADERS)
            _write(root, remaining)
        return JSONResponse({'deleted': True}, headers=_HEADERS)

    return routes
