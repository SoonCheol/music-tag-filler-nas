import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
try:
    from app import mobile_tokens
except ImportError:
    import mobile_tokens


class Response:
    def __init__(self, messages):
        start = messages[0]
        self.status_code = start['status']
        self.headers = {k.decode(): v.decode() for k, v in start['headers']}
        self.text = b''.join(m.get('body', b'') for m in messages[1:]).decode()

    def json(self):
        return json.loads(self.text)


class AsgiClient:
    """In-process HTTP test without an extra httpx dependency."""
    def __init__(self, app):
        self.app = app

    def request(self, method, path, headers=None, json=None):
        async def run():
            import json as codec
            body = codec.dumps(json).encode() if json is not None else b''
            values = {'host': 'test', **(headers or {})}
            if json is not None:
                values['content-type'] = 'application/json'
            scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
                     'http_version': '1.1', 'scheme': 'http', 'method': method,
                     'path': path, 'raw_path': path.encode(), 'root_path': '', 'query_string': b'',
                     'headers': [(k.lower().encode(), v.encode()) for k, v in values.items()],
                     'client': ('127.0.0.1', 12345), 'server': ('test', 80)}
            messages = []

            async def receive():
                return {'type': 'http.request', 'body': body, 'more_body': False}

            async def send(message):
                messages.append(message)

            await self.app(scope, receive, send)
            return Response(messages)
        return asyncio.run(run())

    def get(self, path, **kwargs):
        return self.request('GET', path, **kwargs)

    def post(self, path, **kwargs):
        return self.request('POST', path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request('DELETE', path, **kwargs)


class MobileTokensTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = 'test-admin-key-' + 'x' * 32
        env = patch.dict(os.environ, {'MOBILE_TOKEN_ADMIN_PROXY_KEY': self.key,
                                     'MOBILE_TAG_API_TOKEN': 'test-legacy'})
        env.start(); self.addCleanup(env.stop)
        app = FastAPI()
        app.include_router(mobile_tokens.router(lambda: self.root))
        self.client = AsgiClient(app)
        self.admin = {'x-metafill-admin-key': self.key,
                      'x-requested-with': 'MetaFill-Token-Admin'}
        self.endpoint = '/api/mobile-token-admin'

    def test_direct_access_and_csrf_denied(self):
        for path in ('/mobile-tokens', self.endpoint):
            self.assertEqual(self.client.get(path).status_code, 403)
            self.assertEqual(self.client.get(path, headers={'remote-user':'admin'}).status_code, 403)
        self.assertEqual(self.client.post(self.endpoint, json={'name':'Phone'}).status_code, 403)
        self.assertEqual(self.client.post(self.endpoint, headers={'x-metafill-admin-key':self.key}, json={'name':'Phone'}).status_code, 403)
        self.assertFalse((self.root / 'mobile-tokens.json').exists())
        with patch.dict(os.environ, {'MOBILE_TOKEN_ADMIN_PROXY_KEY':''}):
            self.assertEqual(self.client.get(self.endpoint, headers=self.admin).status_code, 403)

    def test_create_copy_list_and_revoke(self):
        response = self.client.post(self.endpoint, headers=self.admin, json={'name':'Phone'})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        row = response.json(); token = row['token']
        self.assertTrue(mobile_tokens.authorized(self.root, 'Bearer ' + token, 'test-legacy'))
        self.assertTrue(mobile_tokens.authorized(self.root, 'Bearer test-legacy', 'test-legacy'))
        self.assertFalse(mobile_tokens.authorized(self.root, 'Bearer ' + token + 'x', 'test-legacy'))
        stored = (self.root / 'mobile-tokens.json').read_text()
        self.assertNotIn(token, stored)
        self.assertEqual(len(json.loads(stored)['tokens']), 1)
        listing = self.client.get(self.endpoint, headers=self.admin)
        self.assertNotIn(token, listing.text)
        self.assertNotIn('sha256', listing.text)
        self.assertTrue(listing.json()['legacy_enabled'])
        second = self.client.post(self.endpoint, headers=self.admin, json={'name':'Tablet'}).json()
        self.assertEqual(self.client.delete(self.endpoint + '/' + row['id'], headers=self.admin).status_code, 200)
        self.assertFalse(mobile_tokens.authorized(self.root, 'Bearer ' + token, 'test-legacy'))
        self.assertTrue(mobile_tokens.authorized(self.root, 'Bearer ' + second['token'], 'test-legacy'))
        self.assertTrue(mobile_tokens.authorized(self.root, 'Bearer test-legacy', 'test-legacy'))

    def test_page_no_cache_and_copy_button(self):
        response = self.client.get('/mobile-tokens', headers=self.admin)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertIn('id="copy"', response.text)
        self.assertIn('frame-ancestors', response.headers['content-security-policy'])

    def test_corrupt_store_does_not_break_legacy_or_overwrite(self):
        file = self.root / 'mobile-tokens.json'; file.write_text('invalid')
        self.assertTrue(mobile_tokens.authorized(self.root, 'Bearer test-legacy', 'test-legacy'))
        response = self.client.post(self.endpoint, headers=self.admin, json={'name':'Phone'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(file.read_text(), 'invalid')
