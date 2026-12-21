"""Combined game packing; only generated data, no game or catalog dependency."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import bundle_crc
import pack
from test_unityfs_header import serialized


class CombinedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'Game'
        self.data = self.root / 'Game_Data'
        self.data.mkdir(parents=True)
        (self.root / 'Game.exe').write_bytes(b'fixture')
        self.payload = self.data / 'test.resS'
        self.payload.write_bytes(b'0123456789' * 15000)
        self.stream = self.data / 'StreamingAssets'
        self.stream.mkdir()
        self.asset = self.stream / 'base.bundle'
        pack.build_bundle([('test.resS', self.payload, 0)], self.asset, '2021.1.29f1', codec='lzma')

    def run_pack(self, root, *flags):
        result = subprocess.run([sys.executable, '-B', pack.__file__, '--root', str(root), '--yes', *flags],
                                capture_output=True, encoding='utf-8', errors='replace', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_combined_and_legacy(self):
        original = self.asset.read_bytes()
        (self.data / 'globalgamemanagers').write_bytes(serialized('2021.1.29f1', 22))
        self.run_pack(self.root)
        old = pack.output_path(self.root)
        rel = self.asset.relative_to(self.root)
        self.assertEqual((old / rel).read_bytes(), original)
        self.run_pack(old, '--with-bundles', '--dry-run')
        combined = pack.bundle_destination(old, old)
        self.run_pack(old, '--repack', '--with-bundles')
        self.assertEqual(pack.inspect_packed(combined)['info']['bundles']['processed'], 1)
        self.assertNotEqual((combined / rel).read_bytes(), original)
        self.assertEqual(bundle_crc.scan(combined / rel), bundle_crc.scan(self.asset))
        self.assertEqual((old / rel).read_bytes(), original)
        self.assertEqual(self.asset.read_bytes(), original)
        self.assertEqual(pack.output_path(combined, lzma=True), pack.output_path(self.root, lzma=True))

    def test_bad_crc_and_unknown_input_are_not_rewritten(self):
        aa = self.stream / 'aa'
        aa.mkdir()
        cat = aa / 'catalog.bin'
        cat.write_bytes(bytes(8))
        file = self.asset.rename(aa / self.asset.name)
        old = file.read_bytes()
        bad = self.stream / 'other.bundle'
        bad.write_bytes(b'not UnityFS')
        record = (0, 1234, 0, '', '', 'UnityEngine.ResourceManagement.ResourceProviders.AssetBundleProvider', False)
        key = '{UnityEngine.AddressableAssets.Addressables.RuntimePath}/' + file.name
        with patch.object(bundle_crc, 'index', return_value={key: record}):
            result = bundle_crc.recompress_game(self.data, [file, bad], 'lz4hc', lambda _: None)
        self.assertEqual(len(result['skipped']), 2)
        self.assertEqual(file.read_bytes(), old)
        self.assertEqual(cat.read_bytes(), bytes(8))
        self.assertEqual(bad.read_bytes(), b'not UnityFS')
