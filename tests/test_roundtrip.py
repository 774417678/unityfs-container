"""Isolated UnityFS regression tests; no game files or Crunch binary required.

Run from the repository root: python -m unittest discover -s tests -v
Requires the application's lz4 and UnityPy dependencies.
"""

import hashlib
import json
import os
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile
import unittest

import lz4.block

import pack


VERSION = '2021.1.29f1'


class SilentProgress:
    def add(self, *args):
        pass

    def finish(self):
        pass


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_hashes(root):
    return {p.relative_to(root).as_posix(): sha256(p)
            for p in root.rglob('*') if p.is_file()}


class BundleRoundtripTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='UnityFS test (A&B) ')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.source = self.base / 'source' / 'Test Game_Data'
        self.source.mkdir(parents=True)
        self.root = self.base / 'packed game'
        self.data = self.root / self.source.name
        self.data.mkdir(parents=True)
        (self.root / 'Test Game.exe').write_bytes(b'fixture only')
        self.bundle = self.data / 'data.unity3d'
        self.output = self.base / 'extracted files'
        self.progress = SilentProgress()

        # Compressible multi-block entry, deterministic small raw fallback, and
        # nested Unicode entry. Flags are writer metadata, not SerializedFile data.
        contents = {
            'globalgamemanagers': (b'UnityFS roundtrip\x00' * 262144, 4),
            'shared assets.resS': (random.Random(42).randbytes(31), 0),
            'Resources/测试 assets': (b'nested\x00payload' * 80, 4),
        }
        self.nodes = []
        for name, (payload, flag) in contents.items():
            src = self.source / name
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_bytes(payload)
            self.nodes.append((name, src, flag))

    def build(self, codec='lz4hc', nodes=None):
        self.bundle.unlink(missing_ok=True)
        pack.build_bundle(self.nodes if nodes is None else nodes, self.bundle,
                          VERSION, codec=codec, progress=self.progress)

    def block_codecs(self):
        raw = self.bundle.read_bytes()
        # Skip signature, version integer, and the two version strings.
        start = 12
        for _ in range(2):
            start = raw.index(b'\0', start) + 1
        version, = struct.unpack_from('>I', raw, 8)
        _, compressed, size, _ = struct.unpack_from('>QIII', raw, start)
        # Only format 7 and newer align the block table.
        block_info = (start + 20 + 15) // 16 * 16 if version >= 7 else start + 20
        info = lz4.block.decompress(raw[block_info:block_info + compressed],
                                    uncompressed_size=size)
        count, = struct.unpack_from('>I', info, 16)
        return [flags & 0x3F for _, _, flags in
                struct.iter_unpack('>IIH', info[20:20 + count * 10])]

    def test_build_and_verify(self):
        for codec, code in (('lz4hc', 3), ('lzma', 1)):
            with self.subTest(codec=codec):
                self.build(codec)
                block_codecs = self.block_codecs()
                self.assertGreaterEqual(block_codecs.count(code), 2)
                self.assertIn(0, block_codecs)
                pack.verify_bundle(self.bundle, self.nodes, progress=self.progress)
                self.bundle.unlink()

    def test_extract_lz4_and_lzma_matches_source_sha256(self):
        expected = file_hashes(self.source)
        for codec in ('lz4hc', 'lzma'):
            with self.subTest(codec=codec):
                self.build(codec)
                original_bundle_hash = sha256(self.bundle)
                dest = self.output / codec
                dest.mkdir(parents=True)
                info = pack.extract_bundle(self.bundle, dest, progress=self.progress)
                self.assertEqual(codec, info['codec'])
                self.assertEqual(7, info['version'])  # UnityFS format, not Unity revision.
                self.assertEqual(len(expected), info['nodes'])
                self.assertCountEqual(expected, info['files'])
                self.assertEqual(expected, file_hashes(dest))
                self.assertEqual(original_bundle_hash, sha256(self.bundle))
                self.assertEqual(expected, file_hashes(self.source))
                self.bundle.unlink()

    def test_extract_refuses_unsafe_paths(self):
        # Every possible write target stays inside this disposable fixture.
        outside = self.base / 'outside.bin'
        outside.write_bytes(b'leave this alone')
        original_hash = sha256(outside)
        self.output.mkdir()
        source_hashes = file_hashes(self.source)
        _, src, flag = self.nodes[1]
        for name in ('../outside.bin', '..\\outside.bin', outside.as_posix()):
            with self.subTest(name=name):
                self.build(nodes=[(name, src, flag)])
                bundle_hash = sha256(self.bundle)
                with self.assertRaises(ValueError):
                    pack.extract_bundle(self.bundle, self.output, progress=self.progress)
                self.assertEqual(original_hash, sha256(outside))
                self.assertEqual(bundle_hash, sha256(self.bundle))
                self.assertEqual(source_hashes, file_hashes(self.source))
                self.assertFalse(file_hashes(self.output))
                self.bundle.unlink()

    def test_extract_refuses_empty_and_damaged_bundles(self):
        self.build()
        good = self.bundle.read_bytes()
        for label, payload in (('empty file', b''), ('bad signature', b'not UnityFS'),
                               ('truncated header', good[:12]),
                               ('truncated block data', good[:-1])):
            with self.subTest(case=label):
                self.bundle.write_bytes(payload)
                dest = self.output / label
                dest.mkdir(parents=True)
                with self.assertRaises(ValueError):
                    pack.extract_bundle(self.bundle, dest, progress=self.progress)
                self.assertFalse(file_hashes(dest))

    def test_extract_refuses_bundle_with_no_nodes(self):
        self.build(nodes=[])
        self.output.mkdir()
        with self.assertRaises(ValueError):
            pack.extract_bundle(self.bundle, self.output, progress=self.progress)
        self.assertFalse(file_hashes(self.output))

    def test_extract_does_not_overwrite_existing_files(self):
        self.build()
        self.output.mkdir()
        (self.output / self.nodes[0][0]).write_bytes(b'keep existing file')
        before = file_hashes(self.output)
        with self.assertRaises((FileExistsError, ValueError)):
            pack.extract_bundle(self.bundle, self.output, progress=self.progress)
        self.assertEqual(before, file_hashes(self.output))

    def write_legacy_marker(self, codec, crunch):
        (self.root / '_pack_info.json').write_text(json.dumps({
            'format': 'unityfs-container', 'version': 1,
            'root': str(self.source.parent), 'dest': str(self.root),
            'container_codec': codec, 'crunch': crunch, 'nodes': len(self.nodes),
        }), encoding='utf-8')

    def test_parser_accepts_zero_length_nodes(self):
        empty = self.source / 'empty.resS'
        empty.write_bytes(b'')
        payload = self.source / 'globalgamemanagers'
        payload.write_bytes(b'UnityFS data' * 256)
        nodes = [('empty.resS', empty, 0), ('globalgamemanagers', payload, 4)]
        path = self.root / 'empty-node.bundle'
        pack.build_bundle(nodes, path, '2022.3.19f1', codec='lz4hc')
        meta = pack.parse_bundle(path)
        self.assertEqual([n['size'] for n in meta['nodes']], [0, payload.stat().st_size])
        out = self.root / 'empty-node-out'
        pack.extract_bundle(path, out)
        self.assertEqual((out / 'empty.resS').read_bytes(), b'')
        self.assertEqual((out / 'globalgamemanagers').read_bytes(), payload.read_bytes())

    def test_inspect_requires_valid_tool_marker(self):
        bundle = self.root / 'vendor' / 'data.unity3d'
        bundle.parent.mkdir()
        vendor_data = self.source / 'vendor-globalgamemanagers'
        vendor_data.write_bytes(b'vendor data' * 20)
        pack.build_bundle([('globalgamemanagers', vendor_data, 4)],
                          bundle, '2022.3.19f1', codec='lz4hc')
        self.assertIsNone(pack.inspect_packed(bundle.parent))

    def test_extract_failure_removes_new_partial_output(self):
        payload = self.source / 'corrupt me'
        payload.write_bytes(b'corrupt me' * 64)
        nodes = [('globalgamemanagers', payload, 4)]
        path = self.root / 'corrupt-payload.bundle'
        pack.build_bundle(nodes, path, '2022.3.19f1', codec='lz4hc')
        data = bytearray(path.read_bytes())
        meta = pack.parse_bundle(path)
        data[meta['data_start']] ^= 0xFF
        path.write_bytes(data)
        out = self.root / 'partial-output'
        with self.assertRaises(Exception):
            pack.extract_bundle(path, out)
        self.assertFalse(out.exists())

    def test_inspect_packed_reads_legacy_codec_and_crunch_marker(self):
        # Legacy v1.1.0 marker shape: Crunch and container codec are independent.
        # Extraction of a Crunch-marked bundle only recovers stored node bytes;
        # there is no original texture in these synthetic bytes to reconstruct.
        self.build('lzma')
        self.write_legacy_marker('lzma', True)
        info = pack.inspect_packed(self.root)
        self.assertIsNotNone(info)
        self.assertEqual(info['container_codec'], 'lzma')
        self.assertIs(info['crunch'], True)
        self.assertIs(info['crunch_known'], True)
        self.assertEqual(VERSION, info['version'])
        self.output.mkdir()
        pack.extract_bundle(self.bundle, self.output, progress=self.progress)
        self.assertEqual(file_hashes(self.source), file_hashes(self.output))

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, '-B', str(Path(pack.__file__).resolve()),
             '--root', str(self.root), *args],
            input='', capture_output=True,
            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
            encoding='utf-8', timeout=30,
        )

    def test_cli_requires_confirmation_before_mode_change_writes(self):
        self.build('lz4hc')
        self.write_legacy_marker('lz4hc', False)
        before = file_hashes(self.base)
        siblings = sorted(p.name for p in self.base.iterdir())
        result = self.cli('--repack', '--lzma')
        self.assertEqual(7, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, file_hashes(self.base))
        self.assertEqual(siblings, sorted(p.name for p in self.base.iterdir()))

    def test_cli_repack_lz4_bundle_as_lzma_without_touching_source(self):
        (self.source / 'shared assets.resS').write_bytes(b'resource stream\x00' * 131072)
        self.nodes = [(name, self.source / name, flag) for name, _, flag in self.nodes]
        self.build('lz4hc')
        self.write_legacy_marker('lz4hc', False)
        original_root_hashes = file_hashes(self.root)
        temp_before = {p.name for p in Path(tempfile.gettempdir()).glob('unityfs-repack-*')}
        code = (
            'import pathlib,sys; import pack; '
            'sys.argv=[pack.__file__,"--root",sys.argv[1],"--repack","--lzma","--yes"]; '
            'root=pathlib.Path(sys.argv[2]); '
            'pack.classify=lambda data: ([(p.relative_to(data).as_posix(),p, '
            '4 if p.name in ("globalgamemanagers", "测试 assets") else 0) '
            'for p in sorted(data.rglob("*")) if p.is_file()], [], None); '
            'raise SystemExit(pack.main())'
        )
        result = subprocess.run(
            [sys.executable, '-B', '-c', code, str(self.root), str(self.data)],
            input='', capture_output=True, env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
            encoding='utf-8', timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(original_root_hashes, file_hashes(self.root))
        dest = self.base / 'packed game_容器LZMA版'
        out_bundle = dest / 'Test Game_Data' / 'data.unity3d'
        meta = pack.parse_bundle(out_bundle)
        self.assertEqual('lzma', meta['codec'], result.stdout)
        self.assertEqual(VERSION, meta['revision'])
        self.assertTrue(any(block[2] == 1 for block in meta['blocks']))
        self.assertCountEqual(
            [(name, flag) for name, _, flag in self.nodes],
            [(node['name'], node['flag']) for node in meta['nodes']],
        )
        extracted = self.output / 'repacked-final'
        extracted.mkdir(parents=True)
        pack.extract_bundle(out_bundle, extracted, progress=self.progress)
        expected = {name: sha256(path) for name, path, _ in self.nodes}
        self.assertEqual(expected, file_hashes(extracted))
        self.assertFalse((self.base / 'packed game_拆包版').exists())
        temp_after = {p.name for p in Path(tempfile.gettempdir()).glob('unityfs-repack-*')}
        self.assertEqual(temp_before, temp_after)

    def test_cli_repack_dry_run_is_read_only_and_reports_destination(self):
        self.build('lz4hc')
        self.write_legacy_marker('lz4hc', False)
        before = file_hashes(self.base)
        siblings = sorted(p.name for p in self.base.iterdir())
        result = self.cli('--repack', '--lzma', '--dry-run')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn('packed game_容器LZMA版', result.stdout)
        self.assertEqual(before, file_hashes(self.base))
        self.assertEqual(siblings, sorted(p.name for p in self.base.iterdir()))

    def test_cli_repack_existing_target_fails_before_extraction(self):
        self.build('lz4hc')
        self.write_legacy_marker('lz4hc', False)
        dest = self.base / 'packed game_容器LZMA版'
        dest.mkdir()
        sentinel = dest / 'keep.bin'
        sentinel.write_bytes(b'keep')
        before = file_hashes(self.base)
        siblings = sorted(p.name for p in self.base.iterdir())
        result = self.cli('--repack', '--lzma', '--yes')
        self.assertEqual(5, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, file_hashes(self.base))
        self.assertEqual(siblings, sorted(p.name for p in self.base.iterdir()))

    def test_markerless_vendor_bundle_is_not_operated_on_and_dry_run_is_read_only(self):
        self.build('lz4hc')
        before = file_hashes(self.base)
        siblings = sorted(p.name for p in self.base.iterdir())
        result = self.cli('--repack', '--lzma', '--dry-run', '--yes')
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn('既不是容器包', result.stdout)
        self.assertEqual(before, file_hashes(self.base))
        self.assertEqual(siblings, sorted(p.name for p in self.base.iterdir()))

    def test_repack_ignores_unsafe_marker_data_dir(self):
        self.build('lz4hc')
        self.write_legacy_marker('lz4hc', False)
        marker = json.loads((self.root / '_pack_info.json').read_text(encoding='utf-8'))
        marker['data_dir'] = '../outside'
        (self.root / '_pack_info.json').write_text(json.dumps(marker), encoding='utf-8')
        result = self.cli('--repack', '--lzma', '--dry-run')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn('packed game_容器LZMA版', result.stdout)

    def test_repack_copy_collision_does_not_overwrite_stage_file(self):
        source = self.base / 'collision-source'
        stage = self.base / 'collision-stage'
        source.mkdir()
        stage.mkdir()
        (source / 'GLOBALGAMEMANAGERS').write_bytes(b'loose collision')
        (stage / 'globalgamemanagers').write_bytes(b'archive node')
        before = file_hashes(stage)
        with self.assertRaises(ValueError):
            pack._copy_rest(source, stage, {'data.unity3d'},
                            archive_nodes=['globalgamemanagers'])
        self.assertEqual(before, file_hashes(stage))

    def test_cli_cannot_restore_original_textures_from_crunch(self):
        self.build('lzma')
        self.write_legacy_marker('lzma', True)
        before = file_hashes(self.base)
        siblings = sorted(p.name for p in self.base.iterdir())
        result = self.cli('--repack', '--yes', '--lzma')
        self.assertEqual(8, result.returncode, result.stdout + result.stderr)
        self.assertEqual(before, file_hashes(self.base))
        self.assertEqual(siblings, sorted(p.name for p in self.base.iterdir()))


class UnityFSFormatVersionTests(unittest.TestCase):
    """容器格式版本必须跟着引擎走。

    Unity 2019.4.15 之前的引擎只认 UnityFS 6（块表紧接头部、不对齐）；
    之后的引擎用 7（块表 16 字节对齐）。混用会让播放器读错块表，
    表现为启动即弹 "Failed to initialize player"。
    """

    OLD_ENGINE = '2018.4.22f1'
    NEW_ENGINE = '2021.1.29f1'

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='UnityFS format version ')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.data = self.base / 'game' / 'Game_Data'
        self.data.mkdir(parents=True)
        self.bundle = self.data / 'data.unity3d'
        self.progress = SilentProgress()
        payloads = {
            'globalgamemanagers': (b'player settings\x00' * 65536, 4),
            'sharedassets0.assets.resS': (random.Random(7).randbytes(4096), 0),
        }
        self.nodes = []
        self.expected = {}
        for name, (payload, flag) in payloads.items():
            src = self.data / name
            src.write_bytes(payload)
            self.nodes.append((name, src, flag))
            self.expected[name] = sha256(src)

    def build(self, engine):
        self.bundle.unlink(missing_ok=True)
        pack.build_bundle(self.nodes, self.bundle, engine, progress=self.progress)
        return self.bundle.read_bytes()

    @staticmethod
    def header(raw):
        """返回 (格式版本, 块表偏移, 头部固定字段结束偏移, 总长)。"""
        version, = struct.unpack_from('>I', raw, 8)
        pos = 12
        for _ in range(2):
            pos = raw.index(b'\0', pos) + 1
        end = pos + 20
        total, _, _, _ = struct.unpack_from('>QIII', raw, pos)
        return version, end, total

    def test_layout_follows_engine_version(self):
        for engine, version, aligned in ((self.OLD_ENGINE, 6, False),
                                         (self.NEW_ENGINE, 7, True)):
            with self.subTest(engine=engine):
                raw = self.build(engine)
                fmt, end, total = self.header(raw)
                self.assertEqual(version, fmt)
                self.assertEqual(len(raw), total)
                table = (end + 15) // 16 * 16 if aligned else end
                self.assertEqual(b'\0' * (table - end), raw[end:table])
                # 块表就落在这里，且能解出全部块
                zlen, dlen = struct.unpack_from('>II', raw, end - 12)
                info = lz4.block.decompress(raw[table:table + zlen],
                                            uncompressed_size=dlen)
                count, = struct.unpack_from('>I', info, 16)
                self.assertGreaterEqual(count, 2)
                pack.verify_bundle(self.bundle, self.nodes, progress=self.progress)
                self.assertEqual(version, pack.parse_bundle(self.bundle)['version'])

    def test_old_engine_table_starts_right_after_header(self):
        """格式 6 的块表必须紧接头部：多一个填充字节，旧播放器就会读错。"""
        raw = self.build(self.OLD_ENGINE)
        fmt, end, _ = self.header(raw)
        self.assertEqual(6, fmt)
        zlen, dlen = struct.unpack_from('>II', raw, end - 12)
        lz4.block.decompress(raw[end:end + zlen], uncompressed_size=dlen)
        self.assertNotEqual(0, end % 16)      # 头部长度本来就不是 16 的倍数

    def test_extract_roundtrips_both_versions(self):
        for engine in (self.OLD_ENGINE, self.NEW_ENGINE):
            with self.subTest(engine=engine):
                self.build(engine)
                dest = self.base / ('unpacked ' + engine)
                dest.mkdir()
                info = pack.extract_bundle(self.bundle, dest, progress=self.progress)
                self.assertEqual(self.expected, file_hashes(dest))
                self.assertEqual(6 if engine == self.OLD_ENGINE else 7, info['version'])

    def test_archive_layout_thresholds(self):
        for engine, expected in (('2018.4.22f1', (6, False)),
                                 ('2019.4.14f1', (6, False)),
                                 ('2019.4.15f1', (7, True)),
                                 ('2020.3.34f1', (7, True)),
                                 ('2021.1.29f1', (7, True)),
                                 ('2022.3.10f1', (7, True)),
                                 ('', (6, False)),
                                 (None, (6, False))):
            with self.subTest(engine=engine):
                self.assertEqual(expected, pack.archive_layout(engine))


if __name__ == '__main__':
    unittest.main()
