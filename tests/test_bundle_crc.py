"""Synthetic UnityFS CRC coverage; no game assets or Addressables dependency."""
from pathlib import Path
import struct
import tempfile
import unittest
import zlib

import bundle_crc


class BundleCrcTests(unittest.TestCase):
    def test_crc_covers_padding_and_resource_nodes_across_codecs(self):
        raw = b'abc' + bytes(29) + b'resource' * 10000
        prefix = b'UnityFS\0' + struct.pack('>I', 7) + b'5.x.x\x002021.3.1f1\x00'
        # Tail block table and reversed directory order; CRC follows the block stream.
        table = bytes(16) + struct.pack('>IIIHI', 1, len(raw), len(raw), 0, 2)
        table += struct.pack('>QQI', 32, len(raw)-32, 0) + b'CAB-test.resS\0'
        table += struct.pack('>QQI', 0, 3, 4) + b'CAB-test\0'
        start = (len(prefix) + 35) & ~15
        header = prefix + struct.pack('>QIII', start+len(raw)+len(table), len(table), len(table), 0xc0)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root/'base.bundle'
            src.write_bytes(header.ljust(start, b'\0') + raw + table)
            baseline = bundle_crc.scan(src)
            self.assertEqual(baseline[0], zlib.crc32(raw))
            for codec in ('lz4hc', 'lzma'):
                with self.subTest(codec=codec):
                    out = root/(codec+'.bundle')
                    self.assertEqual(bundle_crc.scan(src, out, codec), baseline)
                    self.assertEqual(bundle_crc.scan(out), baseline)
                    self.assertNotEqual(out.read_bytes(), src.read_bytes())
            src.write_bytes(src.read_bytes()[:-1])
            with self.assertRaisesRegex(ValueError, 'file/table size'):
                bundle_crc.scan(src)
