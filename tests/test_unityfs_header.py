import io
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import pack
import bundle_crc


def serialized(version, fmt):
    # Empty type, object, script, external and (since format 20) reference tables.
    meta = version.encode() + b'\0' + struct.pack('<i?iiii', 19, False, 0, 0, 0, 0)
    meta += (bytes(4) if fmt >= 20 else b'') + b'\0'
    if fmt < 22:
        head = struct.pack('>4I4x', len(meta), 144, fmt, 128)
    else:
        head = struct.pack('>4I4xIQQ8x', 0, 0, fmt, 0, len(meta), 144, 128)
    return (head + meta).ljust(144, b'\0')


class UnityHeaderTest(unittest.TestCase):
    def test_player_layouts(self):
        import UnityPy
        import lz4.block
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            src = Path(tmp) / 'example.resS'
            src.write_bytes(b'block content' * 20000)
            nodes = [(src.name, src, 0)]
            cases = [('5.6.7f1', 6), ('2017.4.10f1', 6), ('2018.4.36f1', 6),
                     ('2019.3.15f1', 6), ('2019.4.9f1', 6), ('2019.4.14f1', 6),
                     ('2019.4.15f1', 7), ('2019.4.41f2', 7), ('2020.1.0f1', 7),
                     ('2020.3.5f1c1', 7), ('2021.1.29f1', 7), ('2022.1.24f1', 7),
                     ('2022.2.0f1', 8), ('2022.3.5f1', 8), ('2023.2.20f1', 8),
                     ('6000.0.85f2', 8), ('6000.4.7f1', 8)]
            for version, fmt in cases:
                for codec in ('lz4hc', 'lzma'):
                    with self.subTest(version=version, codec=codec):
                        out = Path(tmp) / (version + codec)
                        pack.build_bundle(nodes, out, version, codec=codec)
                        pack.verify_bundle(out, nodes)
                        raw = out.read_bytes()
                        prefix = b'UnityFS\0' + struct.pack('>I', fmt) + b'5.x.x\0' + version.encode() + b'\0'
                        self.assertTrue(raw.startswith(prefix))
                        total, zlen, dlen, flags = struct.unpack_from('>QIII', raw, len(prefix))
                        self.assertEqual((total, flags), (len(raw), 0x42))
                        end = len(prefix) + 20
                        offset = end if fmt == 6 else ((end + 15) // 16) * 16
                        self.assertEqual(raw[end:offset], bytes(offset-end))
                        table = lz4.block.decompress(raw[offset:offset+zlen], uncompressed_size=dlen)
                        self.assertEqual(table[:16], bytes(16))
                        archive = UnityPy.load(raw).file
                        self.assertEqual(archive.version, fmt)
                        self.assertEqual(archive.files[src.name].bytes, src.read_bytes())

    def test_serialized_versions_and_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            gg = Path(tmp) / 'globalgamemanagers'
            level = Path(tmp) / 'level0'
            nodes = [(gg.name, gg, 4), (level.name, level, 4)]
            level.write_bytes(serialized('2017.4.10f1', 17))
            for version, fmt in [('5.6.7f1', 17), ('2019.4.41f2', 21), ('6000.3.9f1', 22)]:
                gg.write_bytes(serialized(version, fmt))
                self.assertEqual(pack.player_revision(nodes), version)
            gg.write_bytes(serialized('0.0.0', 22))
            self.assertEqual(pack.player_revision(nodes), '2017.4.10f1')
            with self.assertRaises(ValueError):
                pack.player_revision(nodes[:1])
            other = Path(tmp) / 'resources.assets'
            other.write_bytes(serialized('2018.1.0f1', 17))
            with self.assertRaises(ValueError):
                pack.player_revision(nodes + [(other.name, other, 4)])
            gg.write_bytes(serialized('2020.1.0f1', 22)[:-1])
            with self.assertRaises(ValueError):
                pack.player_revision(nodes[:1])

    def test_invalid_version(self):
        for revision in ('unknown', None, '0.0.0', '4.6.9f1', '2019.4', '2020.1.0fake', '2020.1.1f1\0'):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                pack.bundle_format(revision)


class LegacyArchiveTests(unittest.TestCase):
    def test_legacy_repack_and_unpack(self):
        import json
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp) / 'old'
            data = root / 'Test_Data'
            data.mkdir(parents=True)
            (root / 'Test.exe').write_bytes(b'fixture')
            src = Path(tmp) / 'globalgamemanagers'
            src.write_bytes(serialized('2017.4.10f1', 17))
            src2 = Path(tmp) / 'test.resS'
            src2.write_bytes(b'stream' * 30000)
            nodes = [(src.name, src, 4), (src2.name, src2, 0)]
            b = data / 'data.unity3d'
            # Simulate the old writer's wrong fallback (v7, Unity 2021).
            pack.build_bundle(nodes, b, '2021.1.29f1')
            original = b.read_bytes()
            (root / '_pack_info.json').write_text(json.dumps(dict(
                format='unityfs-container', version=1, crunch=False, container_codec='lz4hc')))
            def cli(path, *args):
                result = subprocess.run([sys.executable, '-B', pack.__file__, '--root', str(path),
                                         '--yes', *args], capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            cli(root, '--repack', '--lzma')
            new = pack.output_path(root, lzma=True)
            info = pack.inspect_packed(new)
            self.assertEqual((info['unityfs_version'], info['version']), (6, '2017.4.10f1'))
            cli(new, '--unpack')
            loose = pack.output_path(new, unpack=True)
            for name, path, _ in nodes:
                self.assertEqual((loose / data.name / name).read_bytes(), path.read_bytes())
            self.assertEqual(b.read_bytes(), original)

    def test_native_layout_and_legacy_flags(self):
        import UnityPy
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp)
            src = root / 'example.resS'
            src.write_bytes(b'payload' * 40000)
            nodes = [(src.name, src, 0)]
            for revision in ('2017.4.10f1', '2019.4.15f1', '2020.3.30f1', '2021.1.29f1', '6000.0.68f1'):
                bundle = root / revision
                pack.build_bundle(nodes, bundle, revision)
                if revision.startswith('2019.'):
                    raw = bytearray(bundle.read_bytes())
                    raw[11] = 6  # LTS exception: still v6, already padded.
                    bundle.write_bytes(raw)
                for codec in ('lz4hc', 'lzma'):
                    out = root / (revision + codec)
                    expected = bundle_crc.scan(bundle, out, codec)
                    self.assertEqual(bundle_crc.scan(out), expected)
                    self.assertEqual(UnityPy.load(out.read_bytes()).file.files[src.name].bytes, src.read_bytes())
                if revision.startswith('2017.'):
                    raw = bytearray(bundle.read_bytes())
                    raw[len(expected[2]) + 18] |= 2
                    bundle.write_bytes(raw)
                    with self.assertRaisesRegex(ValueError, '0x200'):
                        bundle_crc.scan(bundle)
