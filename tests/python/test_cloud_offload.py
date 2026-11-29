"""Tests for verified cloud sync, post-backup local file offload and transparent cloud-read fallback."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from shiguangji.collect.archive import Collector
from shiguangji.media.media_recovery import RecoveryEngine
from shiguangji.storage import cloud_backup as cloud
from shiguangji.storage import cloud_media
from shiguangji.storage.backup_library import backup_collection, collection_needs_backup
from shiguangji.storage.cloud_offload import cloud_offloaded_valid, offload_collection, offload_synced_library, read_ledger
from shiguangji.storage.storage_service import StorageService
from shiguangji.web import routes_get, routes_post
from test_archive import FixtureClient


def _wait_storage_idle(service, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = service.snapshot()
        if not state['running']:
            return state
        time.sleep(0.02)
    raise AssertionError('storage service did not finish')


class CloudOffloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = self.root / 'collections'
        self.base.mkdir()
        self.destination = self.root / 'cloud-115' / '时光集备份'
        self.destination.parent.mkdir()
        self.control = cloud.backup_root(self.base) / '.cloud'
        self.mount = patch.object(cloud, 'check_mount')
        self.mount.start()
        self.addCleanup(self.mount.stop)

    def test_default_destination_and_cleanup_local_config_roundtrip(self):
        initial = cloud.config(self.base)
        self.assertEqual(cloud.DEFAULT_DESTINATION, r'H:\时光集备份')
        self.assertFalse(initial['cleanup_local'])
        saved = cloud.save_config(self.base, {
            'enabled': True,
            'destination': str(self.destination),
            'cleanup_local': True,
        })
        self.assertTrue(saved['cleanup_local'])
        service = cloud.CloudBackup(self.base)
        snap = service.snapshot()
        self.assertTrue(snap['cleanup_local'])
        self.assertEqual(snap['default_destination'], r'H:\时光集备份')

    def test_sync_all_and_cleanup_local_offloads_media_raw_and_synced_objects_while_protecting_unsynced(self):
        Collector('alice', base=self.base, client=FixtureClient()).run()
        # Export zip should also be cleaned up when offloading alice.
        export_zip = self.base / 'alice-合集.zip'
        export_zip.write_bytes(b'zip-placeholder')
        settings = cloud.save_config(self.base, {
            'enabled': True,
            'destination': str(self.destination),
            'cleanup_local': True,
        })
        # Sync all without manual backup_collection first; copy_round backs up alice and offloads it.
        state = cloud.copy_round(
            self.base, self.destination, settings['library_id'], self.control,
            sync_all=True, cleanup_local=True,
        )
        self.assertEqual(state['state'], 'submitted')
        self.assertEqual(state['submitted'], 1)
        self.assertGreater(state['offload']['total_bytes_freed'], 0)
        self.assertIn('已释放本地空间', state['message'])

        # Metadata & browse files remain; local media, raw and export zip are removed.
        alice_dir = self.base / 'alice'
        self.assertTrue((alice_dir / 'archive.sqlite').is_file())
        self.assertTrue((alice_dir / 'manifest.json').is_file())
        self.assertTrue((alice_dir / '.cloud-offloaded.json').is_file())
        self.assertEqual([p for p in (alice_dir / 'media').rglob('*') if p.is_file()], [])
        self.assertEqual([p for p in (alice_dir / 'raw').rglob('*') if p.is_file()], [])
        self.assertFalse(export_zip.exists())
        self.assertFalse(collection_needs_backup(self.base, 'alice', cloud.backup_root(self.base)))

        # Unsynced bob's backup objects must NOT be pruned during offload.
        Collector('bob', base=self.base, client=FixtureClient()).run()
        backup_collection(self.base, 'bob', cloud.backup_root(self.base))
        bob_snap = json.loads((cloud.backup_root(self.base) / 'bob.json').read_text(encoding='utf-8'))
        bob_hashes = {r['sha256'] for r in bob_snap['files'].values()}
        res = offload_synced_library(self.base, self.destination, settings['library_id'], self.control)
        self.assertEqual(res['collections_verified'], 1)
        objects_root = cloud.backup_root(self.base) / 'objects'
        for sha in bob_hashes:
            candidates = [objects_root / sha[:2] / sha, objects_root / sha[:2] / (sha + '.gz')]
            self.assertTrue(any(p.is_file() for p in candidates))

    def test_corrupt_or_missing_cloud_bundle_refuses_to_delete_any_local_file(self):
        Collector('alice', base=self.base, client=FixtureClient()).run()
        settings = cloud.save_config(self.base, {'enabled': True, 'destination': str(self.destination)})
        index = Path(backup_collection(self.base, 'alice', cloud.backup_root(self.base))['path'])
        cloud.copy_round(self.base, self.destination, settings['library_id'], self.control)
        receipt = cloud.read_json(self.control / 'receipts.json')['alice']
        snapshot = json.loads(index.read_text(encoding='utf-8'))
        bindings, _, key = cloud.destination_binding(self.control, self.destination)
        dest_id = bindings[key]['destination_id']

        # Corrupt bundle size on simulated cloud drive.
        bundle_path = self.destination / receipt['bundle']
        original_bytes = bundle_path.read_bytes()
        bundle_path.write_bytes(original_bytes[:-10])
        media_before = sorted(p.relative_to(self.base).as_posix() for p in (self.base / 'alice/media').rglob('*') if p.is_file())
        self.assertTrue(media_before)
        with self.assertRaisesRegex(ValueError, '大小与校验记录不一致'):
            offload_collection(self.base, 'alice', self.destination, settings['library_id'], dest_id, receipt, snapshot)
        media_after = sorted(p.relative_to(self.base).as_posix() for p in (self.base / 'alice/media').rglob('*') if p.is_file())
        self.assertEqual(media_after, media_before)
        self.assertFalse((self.base / 'alice/.cloud-offloaded.json').exists())

    def test_offloaded_collection_skips_redownload_and_serves_transparent_cloud_readback(self):
        Collector('alice', base=self.base, client=FixtureClient()).run()
        settings = cloud.save_config(self.base, {
            'enabled': True,
            'destination': str(self.destination),
            'cleanup_local': True,
        })
        cloud.copy_round(
            self.base, self.destination, settings['library_id'], self.control,
            sync_all=True, cleanup_local=True,
        )
        manifest = json.loads((self.base / 'alice/manifest.json').read_text(encoding='utf-8'))
        saved_items = [m for p in manifest['posts'] for m in p['media'] if m.get('status') == 'saved']
        self.assertTrue(saved_items)
        for item in saved_items:
            self.assertTrue(cloud_offloaded_valid(self.base / 'alice', item))

        # Re-running Collector in repair mode or RecoveryEngine must not re-download offloaded media.
        failing_client = FixtureClient()
        failing_client.download = Mock(side_effect=AssertionError('offloaded media must not re-download'))
        Collector('alice', {'mode': 'repair'}, base=self.base, client=failing_client).run()
        failing_client.download.assert_not_called()

        collector = Collector('alice', {'mode': 'rescue'}, base=self.base, client=failing_client)
        try:
            engine = RecoveryEngine(collector, discover=Mock(side_effect=AssertionError('should not query')))
            engine.run()
            self.assertEqual(engine.stats['recovered'], 0)
        finally:
            collector.store.close()

        # Even if a newer incremental backup snapshot is created later with 0 local files,
        # cloud_media.descriptor still resolves offloaded items via .cloud-offloaded.json!
        backup_collection(self.base, 'alice', cloud.backup_root(self.base))
        cloud.copy_round(self.base, self.destination, settings['library_id'], self.control)
        target_rel = saved_items[0]['path']
        desc = cloud_media.descriptor(self.base, 'alice', target_rel)
        self.assertEqual(desc['sha256'], saved_items[0]['sha256'])
        self.assertEqual(desc['bundle'], read_ledger(self.base / 'alice')[target_rel]['bundle'])

        # Transparent HTTP GET /collections/alice/media/... fallback via env.open_media.
        def fake_extract(command, **kwargs):
            req = json.loads(Path(command[command.index('--request') + 1]).read_bytes())
            cloud_media.extract_worker(req, Path(command[command.index('--target') + 1]))
            return Mock(returncode=0)

        served = {}
        handler = Mock()
        handler.file.side_effect = lambda p, mime=None, **kw: served.update(bytes=Path(p).read_bytes(), mime=mime)
        env = Mock()
        env.TASKS.base = self.base
        env.open_media = cloud_media.open_media
        with patch.object(cloud_media.subprocess, 'run', side_effect=fake_extract):
            routes_get.collection_files(handler, env, f'/collections/alice/{target_rel}')
        self.assertEqual(len(served['bytes']), saved_items[0]['bytes'])

    def test_storage_service_offload_action_and_post_routes(self):
        Collector('alice', base=self.base, client=FixtureClient()).run()
        settings = cloud.save_config(self.base, {'enabled': True, 'destination': str(self.destination)})
        cloud.copy_round(self.base, self.destination, settings['library_id'], self.control, sync_all=True)

        # Route requires confirm_offload_local=True.
        env = Mock()
        env.TASKS.job = {'running': False}
        env.TASKS.stopping = threading.Event()
        env.CLOUD = cloud.CloudBackup(self.base)
        service = StorageService(self.base)
        env.storage_service = lambda: service
        with self.assertRaisesRegex(ValueError, '确认'):
            routes_post.storage_action(env, {'operation': 'offload_local'})

        resp, code = routes_post.storage_action(env, {'operation': 'offload_local', 'confirm_offload_local': True})
        self.assertEqual(code, 200)
        self.assertTrue(resp['ok'])
        done = _wait_storage_idle(service)
        self.assertEqual(done['result']['collections_verified'], 1)
        self.assertGreater(done['result']['total_bytes_freed'], 0)

        sync_resp, sync_code = routes_post.cloud_backup_sync(env, {})
        self.assertEqual(sync_code, 200)
        self.assertTrue(sync_resp['ok'])
        self.assertEqual(sync_resp['cloud_backup']['state'], 'copying')


if __name__ == '__main__':
    unittest.main()
