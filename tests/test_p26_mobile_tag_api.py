"""Generated music only; actual storage, mocked MA."""
import base64
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

IMPORT_TMP = tempfile.TemporaryDirectory(prefix='mobile-tag-import-')
os.environ['MUSIC_ROOT'] = str(Path(IMPORT_TMP.name) / 'music')
os.environ['DATA_ROOT'] = str(Path(IMPORT_TMP.name) / 'data')
from fastapi import HTTPException
from PIL import Image
from app import main, storage
from app.request_models import MobileTrackRead, MobileTrackSave, MobileTrackRefresh
from app.upstream import tags


class MobileTagApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mobile-tag-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'music'; self.root.mkdir()
        self.data = Path(self.temp.name) / 'data'; self.data.mkdir()
        self.backup = self.data / 'backups'; self.backup.mkdir()
        for key, value in [('MUSIC_ROOT', self.root), ('DATA_ROOT', self.data), ('BACKUP_ROOT', self.backup)]:
            p = patch.object(main, key, value); p.start(); self.addCleanup(p.stop)
        p = patch.dict(os.environ, {'MOBILE_TAG_API_TOKEN':'test-only', 'MA_API_URL':'http://test-ma:8095',
                     'MA_API_TOKEN':'test-only-ma', 'MOBILE_TAG_PROVIDER_INSTANCE':'test-local'})
        p.start(); self.addCleanup(p.stop)
        self.request = SimpleNamespace(headers={'authorization':'Bearer test-only'})
        self.ma_commands = []
        self.track = None
        self.provider_track = None
        self.fail_refresh = False
        p = patch.object(main.requests, 'post', side_effect=self.ma_post); p.start(); self.addCleanup(p.stop)

    def ma_post(self, url, **kwargs):
        self.assertEqual(url, 'http://test-ma:8095/api')
        self.assertFalse(kwargs['allow_redirects'])
        command = kwargs['json']['command']; self.ma_commands.append(command)
        if command == 'music/tracks/get':
            return SimpleNamespace(status_code=200, json=lambda: self.provider_track)
        if command == 'music/refresh_item':
            if self.fail_refresh:
                raise main.requests.ConnectionError('mock offline')
            item = kwargs['json']['args']['media_item']
            self.assertEqual(item['provider'], 'test-local')
            self.assertEqual(len(item['provider_mappings']), 1)
            self.assertEqual(item['item_id'], item['provider_mappings'][0]['item_id'])
            return SimpleNamespace(status_code=200, json=lambda: item)
        if command == 'music/tracks/update':
            args = kwargs['json']['args']
            self.assertEqual(args['item_id'], '1')
            self.assertTrue(args['overwrite'])
            self.track = dict(self.track, provider_mappings=args['update']['provider_mappings'])
        return SimpleNamespace(status_code=200, json=lambda: self.track)

    def make_song(self, ext, codec):
        path = self.root / ('한글 %20 원본-' + codec + '.' + ext)
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i',
                        'sine=frequency=440:duration=0.5','-c:a',codec,str(path)],check=True)
        buf=io.BytesIO(); Image.new('RGB',(32,32),'red').save(buf,'JPEG')
        tags.write_file(str(path), tags.Tags(title='Old',artist='Keep Artist',album='Keep Album',
                        album_artist='Keep Album Artist',year='2001',track='1/3',genre='Test'),
                        buf.getvalue(), ids=tags.Ids(mb_artist_ids=['11111111-1111-1111-1111-111111111111']),
                        lyrics='Keep lyrics')
        self.track={'provider':'library','media_type':'track','uri':'library://track/1',
                    'provider_mappings':[{'provider_instance':'test-local','provider_domain':'filesystem_local',
                                         'item_id':path.name,'available':True}]}
        return path

    def payload(self,path):
        return {'provider_instance':'test-local','provider_item_id':path.name,'library_uri':'library://track/1',
                'expected_revision':storage.revision(path)}

    def test_supported_formats_preserve_audio_other_tags_and_exact_restore(self):
        for ext, codec in [('mp3','libmp3lame'),('flac','flac'),('m4a','aac'),('ogg','libvorbis'),('opus','libopus'),('ogg','libopus')]:
            with self.subTest(ext=ext, codec=codec):
                path=self.make_song(ext,codec); initial=path.read_bytes(); before=tags.read_file(str(path))
                original=main.mobile_tag_read(MobileTrackRead(provider_instance='test-local',provider_item_id=path.name),self.request)
                self.assertEqual(original['filename'],path.name)
                self.assertEqual(original['values']['year'],'2001')
                result=main.mobile_tag_save(MobileTrackSave(**self.payload(path), values={'title':'새 제목'}),self.request)
                self.assertEqual(result['file_status'],'saved'); self.assertEqual(result['ma_status'],'refreshed')
                self.assertEqual(result['file']['values']['title'],'새 제목')
                after=tags.read_file(str(path)); self.assertEqual(after.tags.artist,before.tags.artist)
                self.assertEqual(after.tags.album,before.tags.album); self.assertEqual(after.cover,before.cover)
                self.assertEqual(after.lyrics,before.lyrics); self.assertEqual(after.ids,before.ids)
                _,_,layout=tags._layout(initial,before.fmt)
                self.assertEqual(tags._audio_bytes(path.read_bytes(),before.fmt,layout),tags._audio_bytes(initial,before.fmt,layout))
                self.assertTrue(storage.restore(path,self.root,self.backup,storage.revision(path))['exact'])
                self.assertEqual(path.read_bytes(),initial)

    def test_revision_and_provider_checks_prevent_write(self):
        path=self.make_song('flac','flac'); original=path.read_bytes(); payload=self.payload(path)
        payload['expected_revision']='0'*64
        with self.assertRaises(HTTPException) as err:
            main.mobile_tag_save(MobileTrackSave(**payload,values={'title':'blocked'}),self.request)
        self.assertEqual(err.exception.status_code,409); self.assertEqual(path.read_bytes(),original)
        self.track['provider_mappings'][0]['item_id'] = 'unrelated.flac'
        with self.assertRaises(HTTPException):
            main.mobile_tag_save(MobileTrackSave(**self.payload(path),values={'title':'blocked'}),self.request)
        self.assertEqual(path.read_bytes(),original); self.assertNotIn('music/refresh_item',self.ma_commands)

    def test_unregistered_track_edit_uses_exact_provider_and_preserves_audio(self):
        path = self.make_song('mp3', 'libmp3lame')
        initial = path.read_bytes()
        _, _, layout = tags._layout(initial, tags.format_of(str(path)))
        self.provider_track = dict(self.track, provider='test-local', item_id=path.name)
        self.track = None
        payload = dict(self.payload(path), library_uri='')
        target = MobileTrackRead(provider_instance='test-local', provider_item_id=path.name)
        original = main.mobile_tag_read(target, self.request)
        self.assertEqual(original['library_uri'], '')
        self.assertEqual(original['filename'], path.name)
        result = main.mobile_tag_save(MobileTrackSave(**payload, values={'title':'Unregistered'}), self.request)
        self.assertEqual(result['file_status'], 'saved')
        self.assertEqual(result['ma_status'], 'not_in_library')
        self.assertEqual(tags.read_file(str(path)).tags.title, 'Unregistered')
        self.assertEqual(tags._audio_bytes(path.read_bytes(), tags.format_of(str(path)), layout),
                         tags._audio_bytes(initial, tags.format_of(str(path)), layout))
        self.assertNotIn('music/tracks/update', self.ma_commands)
        self.assertNotIn('music/refresh_item', self.ma_commands)

    def test_unregistered_track_rejects_wrong_provider_identity(self):
        path = self.make_song('flac', 'flac')
        initial = path.read_bytes()
        self.provider_track = dict(self.track, provider='test-local', item_id='other.flac')
        self.track = None
        with self.assertRaises(HTTPException):
            main.mobile_tag_save(MobileTrackSave(**dict(self.payload(path), library_uri=''),
                                                values={'title':'Blocked'}), self.request)
        self.assertEqual(path.read_bytes(), initial)

    def test_multiple_providers_and_local_paths_only_edit_selected_file(self):
        path = self.make_song('flac','flac')
        other = self.root / 'other.flac'
        other.write_bytes(path.read_bytes())
        other_before = other.read_bytes()
        self.track['provider_mappings'][0]['available'] = False
        other_mapping = dict(self.track['provider_mappings'][0], item_id=other.name, available=True)
        streaming_mapping = {'provider_instance':'test-stream', 'provider_domain':'spotify',
                             'item_id':'remote-track', 'available':True}
        self.track['provider_mappings'].extend([other_mapping, streaming_mapping])
        result = main.mobile_tag_read(MobileTrackRead(provider_instance='test-local',
                                    provider_item_id=path.name), self.request)
        self.assertEqual(result['filename'], path.name)
        saved = main.mobile_tag_save(MobileTrackSave(**self.payload(path),
                                    values={'title':'Only selected'}), self.request)
        self.assertEqual(saved['file_status'], 'saved')
        self.assertEqual(saved['ma_status'], 'refreshed')
        self.assertEqual(tags.read_file(str(path)).tags.title, 'Only selected')
        self.assertEqual(other.read_bytes(), other_before)
        self.assertIn(other_mapping, self.track['provider_mappings'])
        self.assertIn(streaming_mapping, self.track['provider_mappings'])
        self.assertIn('music/tracks/update', self.ma_commands)

    def test_ma_failure_and_retry_do_not_repeat_file_save(self):
        path=self.make_song('flac','flac'); self.fail_refresh=True
        result=main.mobile_tag_save(MobileTrackSave(**self.payload(path),values={'title':'Saved'}),self.request)
        self.assertEqual(result['file_status'],'saved'); self.assertEqual(result['ma_status'],'pending')
        after=path.read_bytes(); self.fail_refresh=False
        response=main.mobile_tag_refresh(MobileTrackRefresh(**self.payload(path)),self.request)
        self.assertEqual(response['ma_status'],'refreshed'); self.assertEqual(path.read_bytes(),after)

    def test_cover_lyrics_and_id_edit_preserve_audio(self):
        path=self.make_song('flac','flac'); initial=path.read_bytes(); before=tags.read_file(str(path))
        image=io.BytesIO(); Image.new('RGB',(32,32),'blue').save(image,'JPEG')
        result=main.mobile_tag_save(MobileTrackSave(**self.payload(path),lyrics='New lyrics',
            cover_base64=base64.b64encode(image.getvalue()).decode(),ids={'mb_recording_id':'22222222-2222-2222-2222-222222222222'}),self.request)
        self.assertEqual(result['file_status'],'saved'); after=tags.read_file(str(path))
        self.assertEqual(after.lyrics,'New lyrics'); self.assertNotEqual(after.cover,before.cover)
        self.assertEqual(after.ids.mb_recording_id,'22222222-2222-2222-2222-222222222222')
        self.assertEqual(after.ids.mb_artist_ids,before.ids.mb_artist_ids)
        _,_,layout=tags._layout(initial,before.fmt)
        self.assertEqual(tags._audio_bytes(path.read_bytes(),before.fmt,layout),tags._audio_bytes(initial,before.fmt,layout))
