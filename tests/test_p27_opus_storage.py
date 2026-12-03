"""Generated Ogg Opus only; actual storage transaction."""
import io
import random
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from mutagen.oggopus import OggOpus
from app import storage
from app.upstream import tags


class OpusStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='metafill-opus-storage-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'music'
        self.root.mkdir()
        self.data = Path(self.temp.name) / 'data'
        self.data.mkdir()
        self.backups = self.data / 'backups'
        self.backups.mkdir()

    def image(self, large=False):
        size = 768 if large else 24
        image = Image.new('RGB', (size, size), 'red')
        if large:
            image.frombytes(random.Random(12).randbytes(size * size * 3))
        buffer = io.BytesIO()
        image.save(buffer, 'JPEG', quality=90)
        return buffer.getvalue()

    def song(self, ext, codec='libopus', filename='한글 %20 원본'):
        path = self.root / (filename + '.' + ext)
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                        'sine=frequency=440:duration=1.3', '-c:a', codec, str(path)], check=True)
        return path

    def seed(self, path):
        tags.write_file(str(path), tags.Tags(title='Old', artist='Keep artist', album='Keep album',
                        album_artist='Keep album artist', year='2001', track='1/3', genre='Test'),
                        self.image(), ids=tags.Ids(mb_artist_ids=['11111111-1111-1111-1111-111111111111']),
                        lyrics='Keep lyrics')
        audio = OggOpus(path)
        audio['X-KEEP'] = ['preserve custom tag', 'second value']
        audio.save()

    def save(self, path, **kwargs):
        return storage.save(path, self.root, self.backups, {'title': '새 제목'}, ['title'], False,
                            kwargs.pop('expected', storage.revision(path)), rename=False,
                            asset_root=self.data, **kwargs)

    def test_opus_and_ogg_opus_preserve_audio_and_restore(self):
        for ext in ('opus', 'ogg'):
            with self.subTest(ext=ext):
                path = self.song(ext)
                self.seed(path)
                before = tags.read_file(str(path))
                self.assertEqual(before.fmt, 'OPUS')
                self.assertEqual(before.sample_rate, 48000)
                self.assertEqual(storage.resolve_music(self.root, path.name), path)
                original = path.read_bytes()
                _, _, layout = tags._layout(original, tags.format_of(str(path)))
                self.assertIn('opus_head', layout)
                self.assertEqual(self.save(path, cover=self.image(large=True), lyrics='New lyrics',
                                 replace_lyrics=True, ids=tags.Ids(mb_recording_id='22222222-2222-2222-2222-222222222222'))['status'], 'saved')
                after = tags.read_file(str(path))
                self.assertEqual(after.tags.title, '새 제목')
                for field in ('artist','album','album_artist','track','year','genre'):
                    self.assertEqual(getattr(after.tags,field),getattr(before.tags,field))
                self.assertEqual(after.lyrics, 'New lyrics')
                self.assertNotEqual(after.cover, before.cover)
                self.assertEqual(after.ids.mb_artist_ids, before.ids.mb_artist_ids)
                self.assertEqual(after.ids.mb_recording_id, '22222222-2222-2222-2222-222222222222')
                self.assertEqual(OggOpus(path)['X-KEEP'], ['preserve custom tag', 'second value'])
                self.assertEqual(tags._audio_bytes(path.read_bytes(), tags.format_of(str(path)), layout),
                                 tags._audio_bytes(original, tags.format_of(str(path)), layout))
                sidecar = Path(tags.backup_path(str(path)))
                first_backup = sidecar.read_bytes()
                self.assertEqual(storage.save(path, self.root, self.backups, {'title': 'Third title'}, ['title'], False,
                                              storage.revision(path), rename=False, asset_root=self.data)['status'], 'saved')
                self.assertEqual(sidecar.read_bytes(), first_backup)
                self.assertTrue(storage.restore(path, self.root, self.backups, storage.revision(path))['exact'])
                self.assertEqual(path.read_bytes(), original)

    def test_revision_conflict_no_write(self):
        path = self.song('opus')
        original = path.read_bytes()
        with self.assertRaises(storage.StorageError):
            self.save(path, expected='0' * 64)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(Path(tags.backup_path(str(path))).exists())

    def test_staged_audio_damage_prevents_publish(self):
        path = self.song('opus')
        self.seed(path)
        original = path.read_bytes()
        write = tags.write_file
        def corrupt_stage(stage, *args, **kwargs):
            write(stage, *args, **kwargs)
            staged = Path(stage)
            data = bytearray(staged.read_bytes())
            data[-1] ^= 1
            staged.write_bytes(data)
        with patch.object(tags, 'write_file', side_effect=corrupt_stage):
            with self.assertRaises((storage.StorageError, ValueError, tags.UnsupportedFile)):
                self.save(path)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(self.root.glob('.tagtxn-*')))

    def test_vorbis_ogg_still_supported(self):
        path = self.song('ogg', 'libvorbis')
        self.assertEqual(tags.read_file(str(path)).fmt, 'OGG')
        original = path.read_bytes()
        self.assertEqual(self.save(path)['status'], 'saved')
        self.assertEqual(tags.read_file(str(path)).tags.title, '새 제목')
        self.assertTrue(storage.restore(path, self.root, self.backups, storage.revision(path))['exact'])
        self.assertEqual(path.read_bytes(), original)

    def test_wrong_codec_with_opus_extension_rejected(self):
        path = self.song('ogg', 'libvorbis')
        target = path.with_suffix('.opus')
        path.rename(target)
        original = target.read_bytes()
        with self.assertRaises(tags.UnsupportedFile):
            tags.read_file(str(target))
        with self.assertRaises(tags.UnsupportedFile):
            self.save(target)
        self.assertEqual(target.read_bytes(), original)
