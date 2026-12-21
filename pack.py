#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unity 松散资源 -> UnityFS 容器打包；可选 Crunch 纹理重编码。

默认只做容器压缩（无损、画质不变）；--crunch 才会重新编码纹理（有损、功耗上升）。
只读源目录，输出到同级新目录，绝不原地修改。
"""
import argparse
import binascii
import hashlib
import json
import lzma
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BLOCK = 128 * 1024
VOID = {'解包内容', '重绘用', '回封补丁', 'unpacked', '备份', 'backup', 'Backup',
        'unityfs-container', '__pycache__'}

ARCHIVES = {'.rar', '.zip', '.7z', '.tar', '.gz'}
TOOL_HOME = Path(__file__).resolve().parent

# 本工具自己写的标记文件：不参与打包，也不会被复制进成品
MARKERS = {'_pack_info.json', '_unpack_info.json'}
PACK_TAGS = ('_容器LZMACrunch版', '_容器LZMA版', '_容器Crunch版', '_容器版')
UNPACK_TAG = '_拆包版'
BUNDLE_NAME = 'data.unity3d'


class PackedError(ValueError):
    """打包容器不受支持、已损坏，或存在歧义（拆包/检查时抛出）。"""


def is_void(root, rel):
    """工作产物目录、以及工具自身所在目录都不进入成品。"""
    if rel.parts and rel.parts[0] in VOID:
        return True
    try:
        cand = (Path(root) / rel).resolve()
    except OSError:
        return False
    return cand == TOOL_HOME or TOOL_HOME in cand.parents


CRUNCH_HASH = '8ae949bfc3e3e4a1717dca8845ce8ed480638de68cbf1d7cbe912e99e35ce06f'
DECODERS = {10: 'decode_bc1', 12: 'decode_bc3'}

BANNER = """
================================================================
  数据无价，压缩有风险，请自行做好备份
  --------------------------------------------------------------
  本工具只读取源目录，把结果写到旁边的“新目录”，
  不会修改任何原始文件。仍建议你先自行备份整份游戏。
================================================================
"""

LZMA_WARNING = """
================================================================
  【提示】你选择了 LZMA 容器（--lzma）
  --------------------------------------------------------------
  块编码从 LZ4HC 换成 LZMA，文件更小（实测再省 20% 上下），
  但代价是：

    1. 读取资源时要现场解压，解码比 LZ4 更吃 CPU
    2. 首次加载、切场景更慢，功耗与发热高于 LZ4HC
    3. 画质完全不变（这一步是无损的）

  容器格式本身对所有 Unity 版本一致，但部分老版本/魔改
  运行库可能不认 LZMA 块，务必先在目标机器启动验证。
================================================================
"""

CRUNCH_WARNING = """
================================================================
  【严肃声明】你选择了 --crunch（纹理重新编码）
  --------------------------------------------------------------
  Crunch 把纹理存成 CRN，游戏运行时必须由 CPU 把它实时
  转码回 DXT 才能上传显卡。后果是：

    1. 游戏功耗与发热明显上升（CPU 持续参与纹理转码）
    2. 首次加载、切场景、打开图鉴时更容易卡顿
    3. 笔记本/手机模拟器上掉帧与降频概率增加
    4. 画质有损，且不同设备解码结果不完全一致

  容器压缩（默认模式）不会有以上问题。
  除非你明确需要更小的体积，否则请用默认模式。
  另外：--crunch 需要 Unity 2017.3+ 的运行时；
  换到别的游戏/版本前必须先跑通再批量。
================================================================
"""


def hr(*parts, **kw):
    kw.setdefault('flush', True)
    print(*parts, **kw)


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def digest_file(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def human(n):
    return '%.2f GiB' % (n / 2**30) if n >= 2**30 else '%.1f MiB' % (n / 2**20)

def _eta(seconds):
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return '%d:%02d:%02d' % (seconds // 3600, seconds % 3600 // 60, seconds % 60)
    return '%02d:%02d' % (seconds // 60, seconds % 60)


class Progress:
    """终端进度条：按字节或按个数统计，带速度与 ETA；非终端环境降级为每 10% 一行。"""

    def __init__(self, total, label='', unit='bytes'):
        self.total = max(1, total)
        self.done = 0
        self.label = label
        self.unit = unit
        self.start = time.perf_counter()
        try:
            self.tty = sys.stdout.isatty()
        except Exception:
            self.tty = False
        self._last = 0.0
        self._last_pct = -1.0
        self._closed = False

    def _fmt(self, v):
        return human(v) if self.unit == 'bytes' else '%d' % v

    def _speed(self, v):
        return (v / 2**20) if self.unit == 'bytes' else v

    def add(self, n, label=None):
        self.done += n
        if label:
            self.label = label
        self.render()

    def render(self, force=False):
        if self._closed:
            return
        pct = min(1.0, self.done / self.total)
        now = time.perf_counter()
        elapsed = max(1e-6, now - self.start)
        speed = self.done / elapsed
        eta = (self.total - self.done) / speed if speed > 0 else 0
        if self.tty:
            if not force and now - self._last < 0.1 and pct < 1:
                return
            self._last = now
            width = 26
            filled = int(round(pct * width))
            bar = '#' * filled + '-' * (width - filled)
            line = '[%s] %5.1f%%  %s/%s  %7.1f MiB/s  ETA %s  %s' % (
                bar, pct * 100, self._fmt(self.done), self._fmt(self.total),
                self._speed(speed), _eta(eta), self.label)
            sys.stdout.write('\r' + line[:160].ljust(150))
            if pct >= 1.0:
                sys.stdout.write('\n')
                self._closed = True
            sys.stdout.flush()
        else:
            if pct >= 1.0 or pct - self._last_pct >= 0.1:
                self._last_pct = pct
                print('  %5.1f%%  %s/%s  %7.1f MiB/s  ETA %s  %s' % (
                    pct * 100, self._fmt(self.done), self._fmt(self.total),
                    self._speed(speed), _eta(eta), self.label), flush=True)
                if pct >= 1.0:
                    self._closed = True

    def finish(self):
        self.done = self.total
        self.render(force=True)




# --------------------------------------------------------------- 定位游戏
def detect(d):
    d = Path(d)
    if not d.is_dir():
        return None
    for dd in sorted(p for p in d.iterdir() if p.is_dir() and p.name.endswith('_Data')):
        if (dd / 'globalgamemanagers').is_file() or (dd / 'data.unity3d').is_file():
            if [p for p in d.glob('*.exe') if p.name.lower() != 'unitycrashhandler64.exe']:
                return d, dd
    if (d / 'data.unity3d').is_file():
        return d, d
    return None


def locate(start, up=6):
    cur = Path(start).resolve()
    if cur.is_file():
        cur = cur.parent
    if cur.name.endswith('_Data'):
        cur = cur.parent
    for _ in range(up + 1):
        hit = detect(cur)
        if hit:
            return hit
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


# ------------------------------------------------------------ 资源分类
def _need(module, why):
    try:
        return __import__(module)
    except ImportError:
        raise SystemExit(
            '缺少依赖：%s（%s）\n'
            '当前 Python 是：%s\n'
            '请改用装好这些依赖的解释器，例如：\n'
            '  E:\\application\\anaconda\\python.exe pack.py ...\n'
            '或安装：pip install UnityPy lz4 numpy Pillow texture2ddecoder'
            % (module, why, sys.executable))


def is_serialized(path):
    UnityPy = _need('UnityPy', '解析 Unity 资源')
    try:
        env = UnityPy.load(path.read_bytes())
    except Exception:
        return False
    return type(env.file).__name__ == 'SerializedFile'


def classify(data):
    """返回 (pack_nodes, streams, kept_files)。pack_nodes: [(name, path, flag)]"""
    nodes, streams, kept = [], {}, []
    keep_suffix = {'.resource', '.dll', '.json', '.txt', '.config', '.info', '.dat', '.xml', '.ini'}
    skip_name = {'boot.config', 'app.info'}
    for p in sorted(data.iterdir()):
        if not p.is_file():
            continue
        if p.suffix == '.resS':
            nodes.append((p.name, p, 0))
            streams[p.name] = p.stat().st_size
            continue
        if p.suffix in keep_suffix or p.name in skip_name:
            kept.append(p)
            continue
        # The manager is required to mount a player archive. Its validated
        # SerializedFile header is enough for lossless packing, even if the
        # installed UnityPy cannot materialize that editor's object tables.
        if (p.name == 'globalgamemanagers' and _serialized_revision(p)) or is_serialized(p):
            nodes.append((p.name, p, 4))
        else:
            kept.append(p)
    for extra in sorted((data / 'Resources').glob('*')) if (data / 'Resources').is_dir() else []:
        if extra.is_file() and is_serialized(extra):
            nodes.append(('Resources/' + extra.name, extra, 4))
    nodes.sort(key=lambda x: ('globalgamemanagers' not in x[0], x[1].name))
    return nodes, streams, kept


# ------------------------------------------------------------ UnityFS 写出
def _lz4():
    return _need('lz4.block', '读写 UnityFS 分块').block


def _lzma_block(data, preset=6):
    """Unity 风格的 LZMA 块：5 字节属性头 + raw LZMA1 流。"""
    return lzma.compress(data, format=lzma.FORMAT_RAW, filters=[{
        'id': lzma.FILTER_LZMA1, 'dict_size': 1 << 23,
        'lc': 3, 'lp': 0, 'pb': 2,
        'mode': lzma.MODE_NORMAL, 'mf': lzma.MF_BT4,
        'nice_len': 273 if preset >= 9 else 123,
    }])


def _lzma_block_unpack(data, expected_size=None):
    """解裸 LZMA1 流；容器读取时限制输出不超过声明块长度。"""
    if len(data) < 6:
        raise PackedError('LZMA 块过短')
    if expected_size is not None and not 0 <= expected_size <= 4 * 1024 * 1024:
        raise PackedError('LZMA 块声明长度超过 4 MiB 上限')
    props = data[0]
    if props >= 9 * 5 * 5:
        raise PackedError('LZMA 属性字节非法：%d' % props)
    lc, rest = props % 9, props // 9
    lp, pb = rest % 5, rest // 5
    dict_size = int.from_bytes(data[1:5], 'little')
    if not 4096 <= dict_size <= 1 << 30:
        raise PackedError('LZMA 字典过大或过小：%d' % dict_size)
    dec = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[{
        'id': lzma.FILTER_LZMA1, 'dict_size': dict_size,
        'lc': lc, 'lp': lp, 'pb': pb}])
    try:
        out = dec.decompress(data[5:], max_length=(expected_size + 1) if expected_size is not None else -1)
    except lzma.LZMAError as exc:
        raise PackedError('LZMA 块解压失败：%s' % exc)
    if expected_size is not None and (len(out) != expected_size or not dec.eof or dec.unused_data):
        raise PackedError('LZMA 块长度/结束标记不符：%d != %d' % (len(out), expected_size))
    return out


def bundle_format(version):
    """Select a new player archive, not the layout of an existing bundle."""
    match = re.fullmatch(r'([0-9]{1,4})\.([0-9]{1,3})\.([0-9]{1,4})(?:[abfpxc][0-9]+(?:c[0-9]+)?)?',
                         version if isinstance(version, str) else '')
    if not match:
        raise ValueError('无法确定 UnityFS 格式，Unity 版本异常: %r' % version)
    v = tuple(map(int, match.groups()))
    if not (v[0] == 5 and 3 <= v[1] <= 6 or 2017 <= v[0] <= 2023 or v[0] == 6000):
        raise ValueError('未支持的 Unity 播放器版本: %s' % version)
    if v < (2019, 4, 15):
        return 6
    return 7 if v < (2022, 2, 0) else 8


def _info_offset(end, fmt):
    return end if fmt == 6 else (end + 15) & ~15


def _serialized_revision(path):
    # Read the original SerializedFile metadata, not a parser's fallback version.
    with path.open('rb') as f:
        head = f.read(112)
    if len(head) < 20:
        return None
    metadata, size, fmt, offset = struct.unpack_from('>4I', head)
    if not 9 <= fmt <= 23 or head[16] not in (0, 1):
        return None
    start = 20
    if fmt >= 22:
        if len(head) < 48:
            return None
        metadata, size, offset = struct.unpack_from('>IQQ', head, 20)
        start = 48
    if size != path.stat().st_size or not start + metadata <= offset <= size:
        return None
    raw, sep, _ = head[start:start + metadata].partition(b'\0')
    if not sep or not raw.isascii():
        return None
    return raw.decode('ascii')


def player_revision(nodes, previous=None):
    files = {name: path for name, path, flag in nodes if flag == 4}
    primary = files.get('globalgamemanagers')
    revision = _serialized_revision(primary) if primary else None
    if revision in (None, '', '0.0.0'):
        # Only use other player-owned root nodes; bundled third-party assets may differ.
        choices = {_serialized_revision(path) for name, path in files.items()
                   if re.fullmatch(r'globalgamemanagers\.assets|level[0-9]+|resources\.assets|sharedassets[0-9]+\.assets', name)}
        choices -= {None, '', '0.0.0'}
        if len(choices) > 1:
            raise ValueError('序列化文件中的 Unity 版本不一致，已停止打包。')
        revision = next(iter(choices), previous)
    if not revision:
        raise ValueError('无法读取 Unity 播放器版本，请检查 globalgamemanagers 和游戏资源。')
    fmt = bundle_format(revision)
    hr('Unity %s → UnityFS v%d（%s）' % (revision, fmt, '紧接头部' if fmt == 6 else '头后 16 字节对齐'))
    return revision


def build_bundle(nodes, out_path, version, level=9, codec='lz4hc', progress=None):
    """nodes: [(name, Path, flag)] -> UnityFS v6/v7/v8。
    codec: 'lz4hc'（默认，128 KiB 块）或 'lzma'（4 MiB 块，更小但解码更慢）。
    """
    lz4 = _lz4()
    block = BLOCK if codec == 'lz4hc' else 4 * 1024 * 1024

    def pack(b):
        if codec == 'lzma':
            import struct as _s
            z = b'\x5d' + _s.pack('<I', 1 << 23) + _lzma_block(b)
            return z, 1
        z = lz4.compress(b, mode='high_compression', compression=level, store_size=False)
        return z, 3

    fmt = bundle_format(version)
    header = b'UnityFS\0' + struct.pack('>I', fmt) + b'5.x.x\x00' + version.encode() + b'\x00'
    table, entries = [], []
    raw_offset = 0
    bar = progress or Progress(sum(n[1].stat().st_size for n in nodes), '打包中')
    with tempfile.TemporaryFile(dir=Path(out_path).parent) as data, ThreadPoolExecutor(max_workers=8) as pool:
        for name, src, flag in nodes:
            size = src.stat().st_size
            entries.append((raw_offset, size, flag, name))
            raw_offset += size
            with src.open('rb') as f:
                while True:
                    batch = [b for _ in range(32) if (b := f.read(block))]
                    if not batch:
                        break
                    for raw, (packed, code) in zip(batch, pool.map(pack, batch)):
                        usable = code if len(packed) < len(raw) else 0
                        table.append((len(raw), len(packed if usable else raw), usable))
                        data.write(packed if usable else raw)
                        bar.add(len(raw), name)
        bar.finish()
        info = b'\0' * 16 + struct.pack('>I', len(table))
        info += b''.join(struct.pack('>IIH', *t) for t in table)
        info += struct.pack('>I', len(entries))
        info += b''.join(struct.pack('>QQI', o, n, k) + s.encode() + b'\0' for o, n, k, s in entries)
        zinfo = lz4.compress(info, store_size=False)
        align = _info_offset(len(header) + 20, fmt)
        total = align + len(zinfo) + data.tell()
        with Path(out_path).open('xb') as out:
            out.write((header + struct.pack('>QIII', total, len(zinfo), len(info), 0x42)).ljust(align, b'\0'))
            out.write(zinfo)
            data.seek(0)
            shutil.copyfileobj(data, out, 1 << 20)


def _cstr(f):
    out = bytearray()
    while True:
        b = f.read(1)
        if b in (b'\x00', b''):
            return out.decode('utf-8', 'replace')
        out += b


def verify_bundle(path, nodes, progress=None):
    """逐节点解压并比对源文件 SHA-256；同时校验块表与目录一致性。"""
    lz4 = _lz4()
    with Path(path).open('rb') as f:
        assert _cstr(f) == 'UnityFS', '签名错误'
        fmt, = struct.unpack('>I', f.read(4))
        _cstr(f)
        version = _cstr(f)
        if fmt != bundle_format(version):
            raise ValueError('UnityFS 格式与播放器版本不匹配')
        total, zlen, dlen, flags = struct.unpack('>QIII', f.read(20))
        assert total == Path(path).stat().st_size and flags == 0x42, '头部不一致'
        f.seek(_info_offset(f.tell(), fmt))
        info = lz4.decompress(f.read(zlen), uncompressed_size=dlen)
        cnt, = struct.unpack_from('>I', info, 16)
        table = iter(struct.iter_unpack('>IIH', info[20:20 + 10 * cnt]))
        pos = 20 + 10 * cnt
        assert struct.unpack_from('>I', info, pos)[0] == len(nodes), '节点数不一致'
        pos += 4
        offset = 0
        bar = progress or Progress(sum(n[1].stat().st_size for n in nodes), '校验中')
        for name, src, flag in nodes:
            o, n, k = struct.unpack_from('>QQI', info, pos)
            end = info.index(b'\0', pos + 20)
            assert info[pos + 20:end].decode() == name, '节点名不一致'
            assert (o, n, k) == (offset, src.stat().st_size, flag), '节点布局不一致 %s' % name
            pos = end + 1
            offset += n
            sha, left = hashlib.sha256(), n
            while left:
                a, b, c = next(table)
                assert 0 < a <= left and c in (0, 1, 3), '块表异常'
                raw = f.read(b)
                if c == 3:
                    raw = lz4.decompress(raw, uncompressed_size=a)
                elif c == 1:
                    raw = _lzma_block_unpack(raw)
                assert len(raw) == a, '块长度异常'
                sha.update(raw)
                left -= a
                bar.add(a, '校验 ' + name)
            assert sha.hexdigest() == digest_file(src), '内容不一致: %s' % name
        assert pos == len(info) and next(table, None) is None and f.tell() == total
        bar.finish()


# ------------------------------------------------- UnityFS 严格解析 / 拆包
_BAD_CHARS = set('<>:"|?*')
_RESERVED = {'CON', 'PRN', 'AUX', 'NUL'} | {'COM%d' % i for i in range(1, 10)} | \
            {'LPT%d' % i for i in range(1, 10)}


def _header_str(f, limit=512, what='头部字符串'):
    out = bytearray()
    while True:
        b = f.read(1)
        if b == b'':
            raise PackedError('%s未结束（文件可能被截断）' % what)
        if b == b'\x00':
            try:
                return out.decode('utf-8')
            except UnicodeDecodeError:
                raise PackedError('%s不是合法 UTF-8' % what)
        if len(out) >= limit:
            raise PackedError('%s过长' % what)
        out += b


def safe_relpath(name):
    """校验容器内的扁平相对路径：拒绝绝对路径、盘符、穿越、Windows 保留名。"""
    if not isinstance(name, str) or not name:
        raise PackedError('节点名为空')
    if '\x00' in name:
        raise PackedError('节点名含 NUL：%r' % name)
    if name.startswith('/') or name.startswith('\\'):
        raise PackedError('节点名是绝对路径：%r' % name)
    if len(name) >= 2 and name[1] == ':':
        raise PackedError('节点名带盘符：%r' % name)
    if '\\' in name:
        raise PackedError('节点名含反斜杠（不是本工具生成的容器）：%r' % name)
    for part in name.split('/'):
        if part in ('', '.', '..'):
            raise PackedError('节点名含非法路径段：%r' % name)
        if any(ch in _BAD_CHARS or ord(ch) < 32 for ch in part):
            raise PackedError('节点名含非法字符：%r' % name)
        if part != part.rstrip('. '):
            raise PackedError('节点名以点或空格结尾：%r' % name)
        if part.split('.')[0].upper() in _RESERVED:
            raise PackedError('节点名使用了 Windows 保留名：%r' % name)
        if len(part) > 255:
            raise PackedError('节点名单段过长：%r' % name)
    return name


def parse_bundle(path):
    """严格解析本工具生成的 UnityFS v6/v7/v8 容器；任何异常都抛 PackedError。

    不依赖 UnityPy 的宽容读取：头部、块表、节点表、块与节点的铺满关系、
    以及归档 EOF 都必须精确成立。
    """
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError as exc:
        raise PackedError('无法读取容器：%s（%s）' % (p, exc))
    with p.open('rb') as f:
        if f.read(8) != b'UnityFS\x00':
            raise PackedError('不是 UnityFS 容器（签名不匹配）：%s' % p.name)
        raw = f.read(4)
        if len(raw) != 4:
            raise PackedError('容器头被截断：%s' % p.name)
        version = struct.unpack('>I', raw)[0]
        if version not in (6, 7, 8):
            raise PackedError('不支持的 UnityFS 版本 %d（本工具只处理自己生成的 v6/v7/v8 容器）' % version)
        _header_str(f, what='生成器版本')
        revision = _header_str(f, what='引擎版本')

        hdr = f.read(20)
        if len(hdr) != 20:
            raise PackedError('容器头被截断：%s' % p.name)
        total, zlen, dlen, flags = struct.unpack('>QIII', hdr)
        compression = flags & 0x3F
        if flags & 0x80:
            raise PackedError('不支持的容器布局（blocksInfo 位于文件尾）')
        if not flags & 0x40:
            raise PackedError('不支持的容器布局（blocksInfo 未与目录合并）')
        if compression not in (0, 1, 2, 3):
            raise PackedError('未知的块压缩类型：%d' % compression)
        if total != size:
            raise PackedError('容器总长与文件大小不一致（可能被截断）：头部 %d / 实际 %d' % (total, size))
        if zlen <= 0 or dlen <= 0 or dlen > (1 << 28) or zlen > size:
            raise PackedError('blocksInfo 长度非法：压缩 %d / 解压 %d' % (zlen, dlen))

        # Old tool releases wrote v7 even for older players. Read as stored;
        # repacking selects the corrected format from the actual game metadata.
        if flags != 0x42:
            raise PackedError('非本工具的块表标记：0x%x' % flags)
        align = _info_offset(f.tell(), version)
        if align + zlen > size:
            raise PackedError('blocksInfo 超出文件范围')
        f.seek(align)
        blob = f.read(zlen)
        if len(blob) != zlen:
            raise PackedError('blocksInfo 被截断')
        try:
            info = _lz4().decompress(blob, uncompressed_size=dlen)
        except Exception as exc:
            raise PackedError('无法解压 blocksInfo：%s' % exc)
        if len(info) != dlen:
            raise PackedError('blocksInfo 解压长度不符：%d != %d' % (len(info), dlen))
        if info[:16] != b'\x00' * 16:
            raise PackedError('blocksInfo 保留字段非零')
        if len(info) < 20:
            raise PackedError('blocksInfo 过短')

        cnt = struct.unpack_from('>I', info, 16)[0]
        if 20 + 10 * cnt + 4 > len(info):
            raise PackedError('块表越界：%d 块' % cnt)
        blocks = [tuple(t) for t in struct.iter_unpack('>IIH', info[20:20 + 10 * cnt])]
        pos = 20 + 10 * cnt
        ncnt = struct.unpack_from('>I', info, pos)[0]
        pos += 4
        if ncnt == 0:
            raise PackedError('容器里没有任何节点（空包）')

        nodes, offset = [], 0
        seen = set()
        for _ in range(ncnt):
            if pos + 20 > len(info):
                raise PackedError('节点表越界：%d 个节点' % ncnt)
            o, n, k = struct.unpack_from('>QQI', info, pos)
            end = info.find(b'\x00', pos + 20)
            if end < 0:
                raise PackedError('节点名未终止')
            try:
                name = info[pos + 20:end].decode('utf-8')
            except UnicodeDecodeError:
                raise PackedError('节点名不是合法 UTF-8')
            safe_relpath(name)
            folded = name.casefold()
            for old in seen:
                if folded == old.casefold():
                    raise PackedError('节点名大小写折叠后重复：%r / %r' % (old, name))
                if folded.startswith(old.casefold() + '/') or old.casefold().startswith(folded + '/'):
                    raise PackedError('节点路径存在文件/目录前缀冲突：%r / %r' % (old, name))
            seen.add(name)
            if o != offset:
                raise PackedError('节点偏移不连续：%r 声明 %d，应为 %d' % (name, o, offset))
            if k not in (0, 4):
                raise PackedError('节点 %r 的类型标记不支持：%d' % (name, k))
            nodes.append({'name': name, 'offset': o, 'size': n, 'flag': k})
            offset += n
            pos = end + 1
        if pos != len(info):
            raise PackedError('blocksInfo 末尾有 %d 字节未解释' % (len(info) - pos))

        data_start = align + zlen
        packed_total = sum(b[1] for b in blocks)
        if data_start + packed_total != size:
            raise PackedError('块表与文件长度不一致：数据区 %d 字节，文件只剩 %d 字节'
                              % (packed_total, size - data_start))

        for u, c, k in blocks:
            if u <= 0 or u > 4 * 1024 * 1024 or c <= 0:
                raise PackedError('块长度非法（原始块最大 4 MiB）：原始 %d / 压缩 %d' % (u, c))
            if k not in (0, 1, 2, 3):
                raise PackedError('块的压缩标记不支持：%d' % k)

        # 块必须恰好铺满每个非空节点，且不得跨节点边界。
        i, acc = 0, 0
        while i < len(nodes) and nodes[i]['size'] == 0:
            i += 1
        need = nodes[i]['size'] if i < len(nodes) else 0
        for idx, (u, c, k) in enumerate(blocks):
            acc += u
            while i < len(nodes) and acc == nodes[i]['size']:
                i, acc = i + 1, 0
                while i < len(nodes) and nodes[i]['size'] == 0:
                    i += 1
                if i < len(nodes):
                    need = nodes[i]['size']
            if acc > need:
                raise PackedError('块 %d 跨越了节点边界' % idx)
        if i != len(nodes) or acc != 0:
            raise PackedError('块表没有铺满全部节点')

        used = {k for _, _, k in blocks}
        codec = 'lzma' if 1 in used else ('lz4hc' if (2 in used or 3 in used) else 'store')
        return {'version': version, 'revision': revision, 'flags': flags,
                'codec': codec, 'blocks': blocks, 'nodes': nodes,
                'data_start': data_start, 'file_size': size}


def extract_bundle(bundle, out_dir, progress=None):
    """把容器内所有节点解到 out_dir（该目录必须为空或不存在）。

    返回 {'codec', 'version', 'nodes', 'files'}。写入使用 'xb'，绝不覆盖。
    """
    meta = parse_bundle(bundle)
    dest = Path(out_dir)
    created_dest = not dest.exists()
    source = Path(bundle).resolve()
    if dest.exists():
        try:
            source.relative_to(dest.resolve())
        except ValueError:
            pass
        else:
            raise PackedError('容器不能位于解包目标目录内部')
        if not dest.is_dir():
            raise PackedError('输出位置已存在且不是目录：%s' % dest)
        if any(dest.iterdir()):
            raise FileExistsError('输出目录非空：%s' % dest)
    else:
        dest.mkdir(parents=True)

    blocks = meta['blocks']
    total = sum(n['size'] for n in meta['nodes'])
    bar = progress or Progress(total, '解包中')
    lz4 = _lz4()
    idx = 0
    try:
        source = Path(bundle)
        if source.resolve().is_relative_to(dest.resolve()):
            raise PackedError('容器不能位于解包目标目录内部')
        with source.open('rb') as f:
            f.seek(meta['data_start'])
            for node in meta['nodes']:
                target = dest / node['name']
                target.parent.mkdir(parents=True, exist_ok=True)
                left = node['size']
                with target.open('xb') as w:
                    while left > 0:
                        if idx >= len(blocks):
                            raise PackedError('块表提前耗尽：%s' % node['name'])
                        u, c, k = blocks[idx]
                        idx += 1
                        blob = f.read(c)
                        if len(blob) != c:
                            raise PackedError('数据区被截断：%s' % node['name'])
                        if k == 1:
                            blob = _lzma_block_unpack(blob, expected_size=u)
                        elif k in (2, 3):
                            try:
                                blob = lz4.decompress(blob, uncompressed_size=u)
                            except Exception as exc:
                                raise PackedError('块解压失败（%s）：%s' % (node['name'], exc))
                        elif k != 0:
                            raise PackedError('块的压缩标记不支持：%d' % k)
                        if len(blob) != u:
                            raise PackedError('块解压长度不符：%d != %d（%s）' % (len(blob), u, node['name']))
                        if u > left:
                            raise PackedError('块越过节点边界：%s' % node['name'])
                        w.write(blob)
                        left -= u
                        bar.add(u, node['name'])
            if f.tell() != meta['file_size']:
                raise PackedError('容器数据区末尾有多余字节')
            if idx != len(blocks):
                raise PackedError('块表有 %d 个多余块' % (len(blocks) - idx))
        bar.finish()
    except BaseException:
        if created_dest:
            shutil.rmtree(dest, ignore_errors=True)
        raise
    return {'codec': meta['codec'], 'version': meta['version'],
            'nodes': len(meta['nodes']),
            'files': [n['name'] for n in meta['nodes']]}


# ------------------------------------------------- 成品目录发现 / 命名 / 检查
def _strip_tags(name):
    while name.endswith(UNPACK_TAG):
        name = name[:-len(UNPACK_TAG)]
    for tag in PACK_TAGS:
        # A previous combined output may have needed a collision suffix.
        base, sep, tail = name.rpartition(tag + '_Bundle')
        if sep and (not tail or (tail.startswith('_') and tail[1:].isdigit())):
            return base
        if name.endswith(tag):
            return name[:-len(tag)]
    return name


def output_path(root, *, lzma=False, crunch=False, unpack=False):
    """成品目录（源目录的同级兄弟）。确定性命名，重复调用结果一致。

    - 打包：<名字>_容器版 / _容器LZMA版 / _容器Crunch版 / _容器LZMACrunch版
    - 拆包：<名字>_拆包版
    名字里已有的 _拆包版 / _容器*版 会先被剥掉，所以拆包不会嵌套、
    也不会出现 Game_容器版_拆包版 这种套娃名。
    """
    root = Path(root)
    base = _strip_tags(root.name) or root.name
    if unpack:
        return root.with_name(base + UNPACK_TAG)
    tag = ('_容器LZMA' if lzma else '_容器') + ('Crunch版' if crunch else '版')
    return root.with_name(base + tag)


def bundle_destination(root, dest):
    # Preserve the standard output when free; never replace an earlier game.
    if dest != root and not dest.exists():
        return dest
    base = dest.with_name(dest.name + '_Bundle')
    candidate = base
    n = 1
    while candidate == root or candidate.exists():
        n += 1
        candidate = base.with_name(base.name + '_' + str(n))
    return candidate


def _include_bundles(data, args, stats=None):
    if not args.with_bundles:
        return
    files = sorted(p for p in data.rglob('*.bundle') if p.is_file())
    hr('发现 %d 个 Bundle%s' % (len(files), '（仅检测，不修改）' if args.dry_run else ''))
    if args.dry_run or not files:
        return
    from bundle_crc import recompress_game
    result = recompress_game(data, files, 'lzma' if args.lzma else 'lz4hc', hr)
    stats['bundles'] = result
    hr('Bundle：已重压缩 %d 个，原样保留 %d 个。' % (result['processed'], len(result['skipped'])))


def _packed_bundles(root):
    root = Path(root)
    if not root.is_dir():
        return []
    found = [d / BUNDLE_NAME for d in sorted(p for p in root.iterdir()
                                             if p.is_dir() and p.name.endswith('_Data'))
             if (d / BUNDLE_NAME).is_file()]
    direct = root / BUNDLE_NAME
    if direct.is_file():
        found.append(direct)
    return found


def _read_marker(root):
    p = Path(root) / '_pack_info.json'
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def inspect_packed(root, deep=False):
    """检查一个目录是不是本工具产出的容器包。

    返回 None（不是容器包）/ dict。容器不受支持或存在歧义时抛 PackedError
    （PackedError 继承 ValueError）。权威的 codec 一律以容器头嗅探为准，
    _pack_info.json 只用于交叉核对和记录 crunch 标记。
    """
    root = Path(root)
    bundles = _packed_bundles(root)
    if not bundles:
        return None
    marker = _read_marker(root)
    if marker is None:
        return None
    if marker.get('format') != 'unityfs-container' or marker.get('version') != 1:
        raise PackedError('缺少有效的本工具包标记（_pack_info.json）')
    if len(bundles) > 1:
        raise PackedError('存在多个 data.unity3d，无法确定处理哪一个：%s'
                          % '、'.join(str(b.relative_to(root)) for b in bundles))
    bundle = bundles[0]
    meta = parse_bundle(bundle)
    conflict = False
    if marker is not None:
        declared = marker.get('container_codec')
        if isinstance(declared, str) and declared != meta['codec']:
            conflict = True
    crunch = marker.get('crunch') if marker is not None else None
    crunch_known = isinstance(crunch, bool)
    result = {
        'root': str(root),
        'data_dir': bundle.parent.name if bundle.parent != root else '',
        'bundle': str(bundle.relative_to(root)).replace('\\', '/'),
        'codec': meta['codec'],
        'container_codec': meta['codec'],
        'crunch': bool(crunch) if crunch_known else False,
        'crunch_known': crunch_known,
        'nodes': len(meta['nodes']),
        'version': meta['revision'],
        'unityfs_version': meta['version'],
        'info': marker,
        'info_conflict': conflict,
        'file_size': meta['file_size'],
    }
    if deep:
        result['crunch_deep'] = _scan_crunch(bundle, meta)
    return result


def _scan_crunch(bundle, meta=None):
    """深度扫描：纹理里是否真的存在 DXT1Crunched(28)/DXT5Crunched(29)。"""
    meta = meta or parse_bundle(bundle)
    UnityPy = _need('UnityPy', '解析 Unity 资源')
    root = Path(bundle).parent
    hits = 0
    for node in meta['nodes']:
        if node['flag'] != 4:
            continue
        try:
            env = UnityPy.load((root / node['name']).read_bytes())
        except Exception:
            continue
        for obj in env.objects:
            if obj.type.name != 'Texture2D':
                continue
            try:
                d = obj.read()
            except Exception:
                continue
            if int(getattr(d, 'm_TextureFormat', 0) or 0) in (28, 29):
                hits += 1
    return hits


# ---------------------------------------------------------------- Crunch
def find_crunch(explicit):
    if explicit:
        p = Path(explicit)
        assert p.is_file(), '找不到 crunch_x64.exe: %s' % explicit
        return p
    here = Path(__file__).resolve().parent
    # 只做有界查找：不做整盘 rglob，避免在超大目录里卡住
    direct = [here / 'crunch_x64.exe', here / 'crunch' / 'crunch_x64.exe',
              here.parent / 'crunch_x64.exe', here.parent / 'crunch' / 'crunch_x64.exe']
    for c in direct:
        if c.is_file():
            return c
    for base in (here, here.parent):
        try:
            for p in base.glob('*/crunch_x64.exe'):
                return p
        except OSError:
            pass
    return None


def unity_marker(blob):
    """Unity 2021+ 播放器要求 CRN 头 userdata0 == 1，否则报 older version of Crunch。"""
    assert blob[:2] == b'Hx'
    head = int.from_bytes(blob[2:4], 'big')
    assert 74 <= head < len(blob) == int.from_bytes(blob[6:10], 'big')
    crc = lambda d: (binascii.crc_hqx(d, 0xffff) ^ 0xffff).to_bytes(2, 'big')
    assert crc(blob[6:head]) == blob[4:6] and crc(blob[head:]) == blob[10:12]
    out = bytearray(blob)
    out[25:29] = b'\0\0\0\x01'
    out[4:6] = crc(bytes(out[6:head]))
    return bytes(out)


def _pixels(raw, fmt, w, h):
    import numpy as np
    import texture2ddecoder as dec
    if fmt in DECODERS:
        buf = getattr(dec, DECODERS[fmt])(raw, w, h)
        return np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)[:, :, [2, 1, 0, 3]]
    if fmt == 4:
        return np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)
    out = np.empty((h, w, 4), dtype=np.uint8)
    out[:, :, :3] = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 3)
    out[:, :, 3] = 255
    return out


def _score(src, dec):
    import numpy as np
    mask = (src[:, :, 3] > 0) | (dec[:, :, 3] > 0)
    if not mask.any():
        return 99.0, 99.0, 99.0, 0.0
    x, y = src[mask].astype(np.float32), dec[mask].astype(np.float32)
    xa, ya = x[:, 3:4] / 255, y[:, 3:4] / 255
    black = x[:, :3] * xa - y[:, :3] * ya
    white = black - (xa - ya) * 255
    worst = np.maximum(np.mean(black ** 2, axis=0), np.mean(white ** 2, axis=0))
    edge = np.maximum(np.max(np.abs(black), axis=1), np.max(np.abs(white), axis=1))
    db = float(np.mean((x[:, 3] - y[:, 3]) ** 2))
    psnr = lambda e: 99.0 if e == 0 else 10 * math.log10(255 ** 2 / e)
    return psnr(float(np.mean(worst))), psnr(float(np.max(worst))), psnr(db), float(np.quantile(edge, 0.99))


def _probe_with_copy(dirpath, exe):
    """把编码器复制到目录里再试写。

    有些机器的安全策略只允许「非原位置的副本」写文件：
    实测原目录里的 crunch_x64.exe 在任何位置都 Failed opening file，
    而同一份文件的副本放在普通目录里就能正常写。
    """
    d = Path(dirpath)
    if not d.is_dir():
        return False
    tmp = Path(tempfile.mkdtemp(prefix='crunchprobe_', dir=d))
    try:
        local = tmp / 'crunch_x64.exe'
        shutil.copy2(exe, local)
        import numpy as np
        from PIL import Image
        Image.fromarray(np.zeros((16, 16, 4), np.uint8)).save(tmp / 'p.tga')
        run = subprocess.run([str(local), '-file', 'p.tga', '-out', 'p.crn',
                              '-fileformat', 'crn', '-dxt5', '-quality', '1',
                              '-mipMode', 'None', '-helperThreads', '1', '-noprogress'],
                             cwd=tmp, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, timeout=120)
        return run.returncode == 0 and (tmp / 'p.crn').is_file()
    except Exception:
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)




def make_stage(dest):
    """在目标旁边建临时目录；某些安全策略会禁止特定二进制写入游戏目录，逐级降级。"""
    trials = [dest.parent,
              Path(__file__).resolve().parent,
              Path(os.environ.get('TEMP', str(Path.home()))),
              Path.home()]
    errors = []
    for base in trials:
        try:
            if not base.is_dir():
                continue
            path = Path(tempfile.mkdtemp(prefix=dest.name + '.building-', dir=base))
            if base != dest.parent:
                hr('!! 注意：无法在 %s 下创建目录（被安全策略拒绝）' % dest.parent)
                hr('   改在 %s 下工作，完成后会搬回目标位置。' % base)
            return path
        except OSError as exc:
            errors.append('%s: %s' % (base, exc))
    raise SystemExit(
        '无法创建任何临时工作目录：\n  ' + '\n  '.join(errors) +
        '\n\n若这里出现「拒绝访问」，说明当前 python.exe 被安全策略限制写入该位置；\n'
        '请改用系统安装的 Python，或把游戏/工具移到允许写入的目录。')


def publish_stage(stage, dest):
    """复制到目标卷上的隐藏 staging 目录，完成后原子改名发布。"""
    stage, dest = Path(stage), Path(dest)
    if dest.exists():
        raise FileExistsError('目标目录已存在：%s' % dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sibling = Path(tempfile.mkdtemp(prefix='.' + dest.name + '.publishing-', dir=dest.parent))
    shutil.rmtree(sibling)
    try:
        shutil.copytree(stage, sibling)
        for src in stage.rglob('*'):
            if src.is_file():
                rel = src.relative_to(stage)
                out = sibling / rel
                if not out.is_file() or src.stat().st_size != out.stat().st_size \
                        or digest_file(src) != digest_file(out):
                    raise OSError('发布副本校验失败：%s' % rel)
        sibling.rename(dest)
    except BaseException:
        shutil.rmtree(sibling, ignore_errors=True)
        raise
    shutil.rmtree(stage, ignore_errors=True)


def choose_scratch(root, exe, explicit=None):
    """挑一个能把编码器副本写进去的目录。"""
    if explicit:
        p = Path(explicit)
        if not _probe_with_copy(p, exe):
            raise SystemExit('--scratch 指定的目录仍无法写入：%s\n'
                             '请换一个普通目录（例如工作盘上的空文件夹）。' % p)
        return p
    cands = [os.environ.get('UNITYFS_CRUNCH_SCRATCH'),
             root.parent,
             Path(__file__).resolve().parent,
             Path(os.environ.get('USERPROFILE', 'C:/')),
             Path(os.environ.get('LOCALAPPDATA', 'C:/')),
             Path(tempfile.gettempdir()),
             Path('C:/Windows/Temp')]
    seen = set()
    for c in cands:
        if not c:
            continue
        try:
            key = str(Path(c).resolve()).lower()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        if _probe_with_copy(c, exe):
            return Path(c)
    return None


def crunch_plan(data, nodes):
    """找出可重编码的纹理区域，并判定哪些流可以安全重排。"""
    import UnityPy
    regions = {}      # (stream, off, size) -> task
    file_of = {}      # stream -> set(serialized files)
    bad_files = set()
    for name, path, flag in nodes:
        if flag != 4:
            continue
        env = UnityPy.load(path.read_bytes())
        for obj in env.objects:
            if obj.type.name != 'Texture2D':
                continue
            try:
                d = obj.read()
            except Exception:
                bad_files.add(name)
                continue
            sd = getattr(d, 'm_StreamData', None)
            size = int(getattr(sd, 'size', 0) or 0) if sd is not None else 0
            if not size:
                continue
            stream = Path(str(sd.path)).name
            if stream not in [n for n, _, f in nodes if f == 0]:
                continue
            file_of.setdefault(stream, set()).add(name)
            key = (stream, int(sd.offset), size)
            t = regions.get(key)
            if t is None:
                t = regions[key] = {'stream': stream, 'offset': int(sd.offset), 'size': size,
                                    'w': int(d.m_Width), 'h': int(d.m_Height),
                                    'fmt': int(d.m_TextureFormat), 'mip': max(1, int(getattr(d, 'm_MipCount', 1) or 1)),
                                    'refs': []}
            t['refs'].append((name, obj.path_id))
    unsafe = {s for s, fs in file_of.items() if fs & bad_files}
    return regions, unsafe, bad_files


def crunch_encode(tasks, data, stream_sizes, work, exe, quality, threads, limit):
    import texture2ddecoder as dec
    from PIL import Image
    out = work / 'crn'
    out.mkdir(exist_ok=True)
    todo = [t for t in tasks if eligible(t)]
    if limit:
        todo = todo[:limit]
    hr('    候选纹理 %d 张（跳过多 mip/超大/已 Crunch）' % len(todo))

    def one(item):
        idx, t = item
        with (data / t['stream']).open('rb') as f:
            f.seek(t['offset'])
            raw = f.read(t['size'])
        src = _pixels(raw, t['fmt'], t['w'], t['h'])
        fmt = 28 if bool((src[:, :, 3] == 255).all()) else 29
        tga = out / ('%05d.tga' % idx)
        crn = out / ('%05d.raw.crn' % idx)
        keep = out / ('%05d.crn' % idx)
        try:
            Image.fromarray(src).save(tga)
            cmd = [str(exe), '-file', tga.name, '-out', crn.name, '-fileformat', 'crn',
                   '-dxt1' if fmt == 28 else '-dxt5', '-quality', str(quality),
                   '-mipMode', 'None', '-helperThreads', '1', '-noprogress']
            run = subprocess.run(cmd, cwd=out, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
            if run.returncode:
                raise RuntimeError(run.stdout[-400:].decode('ascii', 'replace'))
            blob = unity_marker(crn.read_bytes())
            blocks = dec.unpack_unity_crunch(blob)
            assert len(blocks) == t['w'] * t['h'] // (2 if fmt == 28 else 1), '解码长度异常'
            decoded = _pixels(blocks, 10 if fmt == 28 else 12, t['w'], t['h'])
            rgb, channel, alpha, edge = _score(src, decoded)
            n = len(blob)
            floor = 40.0 if t['fmt'] in DECODERS else 37.0
            accept = (rgb >= floor and channel >= floor - 3 and alpha >= 40.0
                      and edge <= 19.0 and n + 4096 < t['size'] * 0.90)
            if accept:
                keep.write_bytes(blob)
        finally:
            tga.unlink(missing_ok=True)
            crn.unlink(missing_ok=True)
        return dict(t, crn=keep if accept else None, nbytes=n, fmt_out=fmt,
                    rgb=rgb, alpha=alpha, edge=edge, accept=accept)

    results = []
    bar = Progress(len(todo), '编码纹理', unit='count')
    with ThreadPoolExecutor(max_workers=threads) as pool:
        for i, r in enumerate(pool.map(one, enumerate(todo)), 1):
            results.append(r)
            bar.add(1, '第 %d/%d 张' % (i, len(todo)))
    bar.finish()
    good = [r for r in results if r['accept']]
    hr('    通过画质门槛 %d 张，节省 %s'
       % (len(good), human(sum(r['size'] - r['nbytes'] for r in good))))
    return good


def eligible(t):
    w, h = t['w'], t['h']
    return (t['fmt'] in (3, 4, 10, 12) and t['mip'] == 1
            and w % 4 == 0 and h % 4 == 0 and 4 <= min(w, h) and max(w, h) <= 4096
            and t['size'] >= 32768)


def rewrite_streams(data, regions, unsafe, out_dir):
    """按新布局写出流文件，返回 {stream: [row, ...]}，row 含新旧偏移与输出格式。"""
    layout = {}
    for stream in sorted({t['stream'] for t in regions.values()}):
        if stream in unsafe:
            hr('    跳过（有无法解析的对象）: %s' % stream)
            continue
        total = (data / stream).stat().st_size
        items = sorted((t for t in regions.values() if t['stream'] == stream), key=lambda x: x['offset'])
        cursor, ok = 0, True
        with (data / stream).open('rb') as f:
            for t in items:
                if t['offset'] < cursor:
                    raise RuntimeError('流区间重叠: %s @%d' % (stream, t['offset']))
                if t['offset'] > cursor:
                    f.seek(cursor)
                    if f.read(t['offset'] - cursor).strip(b'\0'):
                        hr('    跳过（存在未知数据）: %s' % stream)
                        ok = False
                        break
                cursor = t['offset'] + t['size']
            if ok and cursor < total:
                f.seek(cursor)
                if f.read().strip(b'\0'):
                    hr('    跳过（尾部有未知数据）: %s' % stream)
                    ok = False
        if not ok:
            continue
        rows, offset = [], 0
        for t in items:
            offset = (offset + 3) // 4 * 4
            src_crn = t.get('crn')
            size = src_crn.stat().st_size if src_crn is not None else t['size']
            rows.append({'old_off': t['offset'], 'old_size': t['size'],
                         'new_off': offset, 'new_size': size,
                         'fmt_out': t.get('fmt_out'), 'is_crn': src_crn is not None})
            offset += size
        out = out_dir / stream
        with out.open('xb') as w, (data / stream).open('rb') as src:
            for row, t in zip(rows, items):
                w.write(b'\0' * (row['new_off'] - w.tell()))
                if row['is_crn']:
                    with t['crn'].open('rb') as cf:
                        shutil.copyfileobj(cf, w, 1 << 20)
                else:
                    src.seek(row['old_off'])
                    w.write(src.read(row['old_size']))
        layout[stream] = rows
    return layout


def patch_assets(data, nodes, layout, out_dir):
    """改写 Texture2D 的格式/长度/流偏移，等长覆写对象字节。"""
    import UnityPy
    targets = {}
    for stream, rows in layout.items():
        for row in rows:
            targets[(stream, row['old_off'], row['old_size'])] = row
    changed = 0
    for name, path, flag in nodes:
        if flag != 4:
            continue
        raw = path.read_bytes()
        env = UnityPy.load(raw)
        patched = bytearray(raw)
        touched = False
        for obj in env.objects:
            if obj.type.name != 'Texture2D':
                continue
            try:
                d = obj.read()
            except Exception:
                continue
            sd = getattr(d, 'm_StreamData', None)
            size = int(getattr(sd, 'size', 0) or 0) if sd is not None else 0
            if not size:
                continue
            row = targets.get((Path(str(sd.path)).name, int(sd.offset), size))
            if row is None:
                continue
            d.m_StreamData.offset = row['new_off']
            d.m_StreamData.size = row['new_size']
            if row['is_crn']:
                assert row['fmt_out'] in (28, 29), '缺少输出格式'
                d.m_TextureFormat = row['fmt_out']
                d.m_CompleteImageSize = row['new_size']
            blob = obj.save_typetree(d)
            assert len(blob) == obj.byte_size, '对象长度变化: %s' % name
            patched[obj.byte_start:obj.byte_start + len(blob)] = blob
            touched = True
            changed += 1
        target = out_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bytes(patched) if touched else raw)
        if not touched:
            assert digest_file(target) == digest_file(path)
    return changed


# ---------------------------------------------------------------- 主流程
def estimate(nodes):
    lz4 = _lz4()
    total = packed = 0
    for name, src, flag in nodes:
        size = src.stat().st_size
        take = min(size, 48 * 1024 * 1024)
        with src.open('rb') as f:
            f.seek((size - take) // 2 // BLOCK * BLOCK)
            sample = f.read(take)
        n = sum(len(lz4.compress(sample[i:i + BLOCK], mode='high_compression',
                                       compression=9, store_size=False))
                for i in range(0, len(sample), BLOCK))
        total += size
        packed += size * n / max(1, len(sample))
    return int(packed)



MENU = """
================================================================
  请选择压缩方式
----------------------------------------------------------------
  1) LZ4HC 容器 ......... 无损，体积中等，加载最快（默认，推荐）
  2) LZMA  容器 ......... 无损，体积更小，加载更慢、功耗更高
  3) LZ4HC + Crunch ..... 有损，体积小，游戏功耗上升
  4) LZMA  + Crunch ..... 有损，体积最小，功耗最高、加载最慢
  5) 只检测，不打包 ..... 显示目录与体积预估
  0) 退出
================================================================
"""

MODE_FLAGS = {'1': [], '2': ['--lzma'], '3': ['--crunch'],
              '4': ['--lzma', '--crunch'], '5': ['--dry-run']}


def choose_mode_interactive():
    print(MENU)
    while True:
        try:
            answer = input('请输入 [0-5] 然后回车: ').strip()
        except EOFError:
            return None
        if answer == '0':
            return None
        if answer in MODE_FLAGS:
            return answer
        print('无效选择，请重新输入。')


def expand_argv(argv):
    """支持 `pack.py 2 --yes` 这种数字模式，也支持不带参数时出菜单。"""
    if len(argv) > 1 and argv[1] in MODE_FLAGS:
        return [argv[0]] + MODE_FLAGS[argv[1]] + argv[2:]
    if len(argv) == 1:
        try:
            if not sys.stdin.isatty():
                return argv
        except Exception:
            return argv
        chosen = choose_mode_interactive()
        if chosen is None:
            raise SystemExit(0)
        return [argv[0]] + MODE_FLAGS[chosen]
    return argv


def _load_unpack_info(root):
    p = Path(root) / '_unpack_info.json'
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _derive_data_dir(tree):
    """Derive the data root from disk; marker paths are untrusted metadata."""
    tree = Path(tree).resolve()
    if not tree.is_dir():
        raise PackedError('拆包树不是目录')
    children = sorted(p for p in tree.iterdir() if p.is_dir() and p.name.endswith('_Data'))
    if len(children) > 1:
        raise PackedError('拆包树包含多个 *_Data 子目录')
    if children:
        chosen = children[0]
        safe_relpath(chosen.name)
        resolved = chosen.resolve()
        if resolved.parent != tree:
            raise PackedError('数据目录越出拆包树')
        return resolved
    # Root-layout packages put globalgamemanagers/data.unity3d directly in root.
    if (tree / 'globalgamemanagers').is_file() or (tree / BUNDLE_NAME).is_file():
        return tree
    raise PackedError('既没有唯一的 *_Data 子目录，也没有根目录 Unity 标记文件')


def _copy_rest(src_root, stage, exclude, archive_nodes=()):
    """Copy loose files, refusing collision with archive claims regardless of excludes."""
    src_root, stage = Path(src_root), Path(stage)
    skip = {str(e).replace('\\', '/').strip('/') for e in exclude}
    skip |= MARKERS
    todo = []
    for item in sorted(src_root.rglob('*')):
        rel = item.relative_to(src_root)
        posix = rel.as_posix()
        if posix in skip or posix.split('/')[0] in MARKERS:
            continue
        if is_void(src_root, rel):
            continue
        if item.is_file() and item.suffix.lower() in ARCHIVES:
            continue
        todo.append((item, rel))
    bar = Progress(sum(i.stat().st_size for i, _ in todo if i.is_file()), '复制中', unit='bytes')
    copied = 0
    node_claims = {str(e).replace('\\', '/').strip('/').casefold() for e in archive_nodes}
    for item, rel in todo:
        out = stage / rel
        folded = rel.as_posix().casefold()
        if not item.is_dir() and any(folded == n or folded.startswith(n + '/')
                                     or n.startswith(folded + '/') for n in node_claims):
            raise PackedError('松散文件与容器节点路径冲突，拒绝覆盖：%s' % rel)
        if item.is_dir():
            out.mkdir(parents=True, exist_ok=True)
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            raise PackedError('复制文件目标已存在，拒绝覆盖：%s' % rel)
        shutil.copy2(item, out)
        assert digest_file(item) == digest_file(out), '复制校验失败: %s' % rel
        bar.add(item.stat().st_size, rel.name)
        copied += 1
    bar.finish()
    return copied


def _confirm(args, prompt, noninteractive=6):
    """返回 None 表示继续，返回 int 表示应以该退出码结束。"""
    if args.yes:
        return None
    try:
        tty = sys.stdin.isatty()
    except Exception:
        tty = False
    if not tty:
        hr('!! 非交互环境，请加 --yes 确认。')
        return noninteractive
    ans = input(prompt).strip().lower()
    if ans not in ('y', 'yes'):
        hr('已取消。')
        return 0
    return None


def _do_unpack(root, info, dest, args):
    """拆包到 dest。成功返回 None；返回 int 表示应以该退出码结束（且未写入成品）。"""
    hr('容器目录 : %s' % root)
    hr('容器编码 : %s%s' % (info['codec'], '（Crunch 有损，已不可逆）' if info['crunch'] else ''))
    hr('节点数量 : %d' % info['nodes'])
    hr('拆包目录 : %s' % dest.name)
    if args.dry_run:
        hr('（--dry-run：未写入任何文件）')
        return None
    if dest.exists():
        hr('!! 目标目录已存在，先改名或删除：%s' % dest)
        return 5
    code = _confirm(args, '确认拆包到 %s？ [y/N] ' % dest.name)
    if code is not None:
        return code

    start = time.perf_counter()
    stage = make_stage(dest)
    try:
        data_dir = info.get('data_dir') or ''
        target = stage / data_dir if data_dir else stage
        hr('解开节点…')
        res = extract_bundle(root / info['bundle'], target)
        hr('复制其余文件…')
        archive_nodes = [n['name'] for n in parse_bundle(root / info['bundle'])['nodes']]
        copied = _copy_rest(root, stage, {info['bundle']}, archive_nodes=archive_nodes)
        stats = {'format': 'unityfs-container-unpack', 'version': 1,
                 'root': str(root), 'dest': str(dest), 'data_dir': data_dir,
                 'container_codec': res['codec'], 'crunch': bool(info['crunch']),
                 'crunch_known': bool(info.get('crunch_known', False)),
                 'nodes': res['nodes'], 'unityfs_version': res['version'],
                 'unity_version': info['version'],
                 'copied': copied, 'seconds': round(time.perf_counter() - start, 1),
                 'source_bundle': info['bundle']}
        files = [p for p in stage.rglob('*') if p.is_file()]
        stats['files'] = len(files) + 1
        stats['output_bytes'] = sum(p.stat().st_size for p in files)
        (stage / '_unpack_info.json').write_text(
            json.dumps(stats, ensure_ascii=False, indent=2), encoding='utf-8')
        publish_stage(stage, dest)
        hr('')
        hr('解包完成：%s' % dest)
        if info['crunch']:
            hr('  注意：源容器用过 Crunch（有损），这里得到的是 Crunch 后的纹理，')
            hr('        不是重编码前的原始资源；需要原图请用原始松散目录。')
        return None
    except BaseException:
        hr('!! 失败，中间目录保留在：%s' % stage)
        raise


def cmd_unpack(args):
    root = Path(args.root or os.getcwd())
    if root.is_file():
        root = root.parent
    if not root.is_dir():
        hr('!! 目录不存在：%s' % root)
        return 2
    try:
        info = inspect_packed(root)
    except PackedError as exc:
        hr('!! 无法识别容器：%s' % exc)
        return 3
    if info is None:
        hr('!! %s 里没有 data.unity3d，不是本工具产出的容器包。' % root.name)
        return 2
    dest = output_path(root, unpack=True)
    code = _do_unpack(root, info, dest, args)
    return 0 if code is None else code


def _recompress_native(root, data, dest, args):
    """Unity-built player: preserve its directory, node flags and decoded bytes."""
    from bundle_crc import header, scan
    if args.crunch:
        hr('!! 原生容器只支持无损重压缩，不能重新编码 Crunch。')
        return 9
    src = data / BUNDLE_NAME
    with src.open('rb') as f:
        header(f)
    hr('识别到原生 UnityFS 主容器，保留现有纹理编码，按块解压并重新打包。')
    if args.dry_run:
        _include_bundles(data, args)
        return 0
    code = _confirm(args, '确认无损重压缩到 %s？ [y/N] ' % dest.name)
    if code is not None:
        return code
    stage = make_stage(dest)
    try:
        rel = src.relative_to(root)
        _copy_rest(root, stage, {rel.as_posix()})
        target = stage / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        codec = 'lzma' if args.lzma else 'lz4hc'
        decoded = scan(src, target, codec)
        if scan(target) != decoded:
            raise PackedError('原生主容器回读校验失败')
        # Do not create a tool marker: this is not a tool-format archive.
        _include_bundles(target.parent, args, {})
        publish_stage(stage, dest)
        hr('重新打包完成：%s' % dest)
        return 0
    except BaseException:
        hr('!! 失败，中间目录保留在：%s' % stage)
        raise


def cmd_repack(args):
    root = Path(args.root or os.getcwd())
    if root.is_file():
        root = root.parent
    if not root.is_dir():
        hr('!! 目录不存在：%s' % root)
        return 2

    target_codec = 'lzma' if args.lzma else 'lz4hc'
    target_crunch = bool(args.crunch)
    dest = output_path(root, lzma=args.lzma, crunch=args.crunch)
    if args.with_bundles:
        dest = bundle_destination(root, dest)
    try:
        info = inspect_packed(root)
    except PackedError as exc:
        hr('!! 无法识别容器：%s' % exc)
        return 3

    if info is None and args.with_bundles and not (root / '_pack_info.json').exists():
        native = _packed_bundles(root)
        if len(native) == 1:
            return _recompress_native(root, native[0].parent, dest, args)
    source_root = root
    unpacked = None
    data_dir = ''
    if info is not None:
        tree = root
        source = {'data_dir': info['data_dir'], 'container_codec': info['codec'],
                  'crunch': info['crunch'], 'crunch_known': info['crunch_known']}
        hr('源容器   : %s（%s%s）' % (root.name, info['codec'],
                                   '，Crunch' if info['crunch'] else ''))
    else:
        tree = root
        source = _load_unpack_info(root)
        if source is None:
            hr('!! %s 既不是容器包，也不是本工具的拆包目录。' % root.name)
            hr('   松散游戏目录请直接用打包模式（--root <游戏目录>）。')
            return 2
        hr('源拆包树 : %s（%s%s）' % (root.name,
                                   source.get('container_codec') or '?',
                                   '，Crunch' if source.get('crunch') else ''))

    if info is not None:
        src_codec = info['codec']
        src_crunch = bool(info['crunch'])
        known = bool(info.get('crunch_known', False))
        data_dir = info.get('data_dir') or data_dir
    else:
        src_codec = source.get('container_codec') or source.get('codec') or '?'
        src_crunch = bool(source.get('crunch'))
        known = bool(source.get('crunch_known', True))
        data_dir = source.get('data_dir') or data_dir

    if args.dry_run:
        hr('重打包输出 : %s' % dest)
        _include_bundles(root / data_dir if info else _derive_data_dir(root), args)
        hr('（--dry-run：未解包、未写入任何文件）')
        return 0
    if info is not None and not known and not target_crunch:
        hr('!! 拒绝：源包缺少可信的 Crunch 状态标记，无法确认纹理是否已被有损重编码。')
        hr('   请使用带有效 _pack_info.json 的原始包，或从原始松散游戏目录重新打包。')
        return 10
    if src_crunch and not target_crunch:
        hr('!! 拒绝：源包用了 Crunch（纹理已被有损重编码），本工具无法还原成原始 DXT。')
        hr('   改成不带 Crunch 的容器只会在“Crunch 纹理外面再套一层容器”，')
        hr('   体积与画质都不会回到未 Crunch 的状态。')
        hr('   要彻底去掉 Crunch，请用原始松散游戏目录重新打包（打包模式）。')
        return 8
    if target_crunch and not src_crunch:
        hr('!! 拒绝：重打包不做新的 Crunch 编码（那会重新解码/编码纹理，风险高）。')
        hr('   需要 Crunch 请对原始松散目录使用打包模式 --crunch。')
        return 9

    differing = (src_codec != target_codec) or (src_crunch != target_crunch)
    if not known:
        hr('!! 注意：拆包树缺少可信的 Crunch 状态标记。')
        differing = True
    if dest.exists():
        hr('!! 目标目录已存在，未进行拆解：%s' % dest)
        return 5
    if differing:
        hr('模式对比 : 源 %s%s -> 目标 %s%s'
           % (src_codec, '+Crunch' if src_crunch else '',
              target_codec, '+Crunch' if target_crunch else ''))
        code = _confirm(args, '压缩方式与源包不同，确认重新打包到 %s？ [y/N] ' % dest.name,
                        noninteractive=7)
    else:
        code = _confirm(args, '确认重新打包到 %s？ [y/N] ' % dest.name)
    if code is not None:
        return code

    # ---- All policy checks and destination preflight precede extraction. ----
    if info is not None:
        unpacked = Path(tempfile.mkdtemp(prefix='unityfs-repack-'))
        try:
            data_dir = info.get('data_dir') or ''
            data_target = unpacked / data_dir if data_dir else unpacked
            data_target.mkdir(parents=True, exist_ok=True)
            extract_bundle(root / info['bundle'], data_target)
            archive_entries = parse_bundle(root / info['bundle'])['nodes']
            archive_nodes = [n['name'] for n in archive_entries]
            _copy_rest(root, unpacked, {info['bundle']}, archive_nodes=archive_nodes)
        except BaseException:
            shutil.rmtree(unpacked, ignore_errors=True)
            raise
        tree = unpacked

    try:
        data = _derive_data_dir(tree)
        data_dir = '' if data == tree else data.relative_to(tree).as_posix()
    except PackedError as exc:
        hr('!! 无法确定拆包树数据目录：%s' % exc)
        if unpacked is not None:
            shutil.rmtree(unpacked, ignore_errors=True)
        return 4

    try:
        if info is not None:
            # Preserve all original node names and flags even if UnityPy cannot
            # parse an older SerializedFile. Paths were validated by parse_bundle.
            nodes = [(n['name'], data / n['name'], n['flag']) for n in archive_entries]
        else:
            nodes, _, _ = classify(data)
        if not nodes:
            raise ValueError('拆包树里没有可打包的 SerializedFile / .resS。')
        version = player_revision(nodes, info['version'] if info else source.get('unity_version'))
    except (ValueError, OSError) as exc:
        if unpacked is not None:
            shutil.rmtree(unpacked, ignore_errors=True)
        hr('!! %s' % exc)
        return 4

    start = time.perf_counter()
    stage = make_stage(dest)
    try:
        hr('复制其余文件…')
        exclude = {(data_dir + '/' + n[0]) if data_dir else n[0] for n in nodes}
        copied = _copy_rest(tree, stage, exclude, archive_nodes=[n[0] for n in nodes])

        bundle_rel = (data_dir + '/' + BUNDLE_NAME) if data_dir else BUNDLE_NAME
        hr('生成 data.unity3d…')
        out_bundle = stage / bundle_rel
        out_bundle.parent.mkdir(parents=True, exist_ok=True)
        build_bundle(nodes, out_bundle, version, codec=target_codec)
        hr('校验归档…')
        verify_bundle(out_bundle, nodes)
        hr('  全部节点解压后与拆包树逐字节一致')

        stats = {'format': 'unityfs-container', 'version': 1,
                 'root': str(source_root), 'dest': str(dest),
                 'container_codec': target_codec, 'crunch': target_crunch,
                 'nodes': len(nodes), 'copied': copied,
                 'unity_version': version, 'unityfs_version': bundle_format(version),
                 'source_codec': src_codec, 'source_crunch': src_crunch,
                 'seconds': round(time.perf_counter() - start, 1)}
        _include_bundles(stage / data_dir, args, stats)
        files = [p for p in stage.rglob('*') if p.is_file()]
        stats['files'] = len(files) + 1
        stats['output_bytes'] = sum(p.stat().st_size for p in files)
        (stage / '_pack_info.json').write_text(
            json.dumps(stats, ensure_ascii=False, indent=2), encoding='utf-8')
        publish_stage(stage, dest)
        hr('')
        hr('重新打包完成：%s' % dest)
        hr('[repack] 新包已生成: %s' % dest.resolve())
        hr('[repack] 源目录未改动: %s' % source_root.resolve())
        return 0
    except BaseException:
        hr('!! 失败，中间目录保留在：%s' % stage)
        raise
    finally:
        if unpacked is not None:
            shutil.rmtree(unpacked, ignore_errors=True)


def main():
    argv = expand_argv(sys.argv)[1:]
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, OSError):
        pass
    if argv[:1] == ['bundle']:
        from bundle_crc import main as bundle_main
        return bundle_main(argv[1:])
    ap = argparse.ArgumentParser(description='Unity 容器打包（可选 LZMA / Crunch）',
                                 epilog='Addressables Bundle 回封：pack.py bundle --help')
    ap.add_argument('--root', help='游戏根目录；默认从当前目录向上自动搜索')
    ap.add_argument('--crunch', action='store_true', help='额外做 Crunch 纹理重编码（有损、功耗上升）')
    ap.add_argument('--quality', type=int, default=255, help='Crunch 质量，默认 255')
    ap.add_argument('--threads', type=int, default=6, help='Crunch 并行数，默认 6')
    ap.add_argument('--limit', type=int, default=0, help='只处理前 N 张纹理（试跑用）')
    ap.add_argument('--lzma', action='store_true',
                   help='容器块改用 LZMA（体积更小，但解码更吃 CPU、加载更慢、功耗更高）')
    ap.add_argument('--with-bundles', action='store_true', help='打包游戏时一并无损重压缩数据目录下的 Bundle')
    ap.add_argument('--loose', action='store_true', help='只写出松散文件，不打包成 data.unity3d')
    ap.add_argument('--crunch-exe', help='crunch_x64.exe 路径')
    ap.add_argument('--yes', action='store_true', help='跳过确认')
    ap.add_argument('--dry-run', action='store_true', help='只显示检测结果与预估，不写入任何文件')
    ap.add_argument('--scratch', help='Crunch 编码的临时目录；默认自动探测可写位置')
    ap.add_argument('--unpack', action='store_true',
                    help='把本工具产出的容器包拆到同级 _拆包版 目录（只读源包）')
    ap.add_argument('--repack', action='store_true',
                    help='从拆包目录（或先拆开容器包）按当前 --lzma/--crunch 重新打包')
    args = ap.parse_args(argv)

    if args.with_bundles and (args.unpack or args.loose):
        ap.error('--with-bundles 仅用于整游戏打包或重打包')
    if args.unpack and args.repack:
        hr('!! --unpack 与 --repack 不能同时使用。')
        return 1
    if args.unpack:
        return cmd_unpack(args)
    if args.repack:
        return cmd_repack(args)

    print(BANNER)
    if args.lzma:
        print(LZMA_WARNING)
    if args.crunch:
        print(CRUNCH_WARNING)

    hit = locate(args.root or os.getcwd())
    if not hit:
        hr('!! 没有在当前目录及上级 %d 层找到 Unity 游戏（需要 *起_Data 目录 + 同名 exe）。' % 6)
        hr('   请把本脚本放到游戏根目录运行，或用 --root 指定路径。')
        return 2
    root, data = hit
    hr('游戏目录 : %s' % root)
    hr('数据目录 : %s' % data.name)

    if (data / 'data.unity3d').is_file():
        if args.with_bundles:
            args.root = str(root)
            return cmd_repack(args)
        hr('!! 这个游戏已经是打包状态（存在 data.unity3d），无需再打包。')
        return 3

    nodes, streams, _ = classify(data)
    if not nodes:
        hr('!! 没有可打包的 SerializedFile / .resS，可能不是 Windows 独立构建。')
        return 4

    if not args.loose:
        try:
            if not any(name == 'globalgamemanagers' and flag == 4 for name, _, flag in nodes):
                raise ValueError('globalgamemanagers 无效，无法生成可启动的 UnityFS 容器。')
            version = player_revision(nodes)
        except ValueError as exc:
            hr('!! %s' % exc)
            return 4

    other = [p for p in root.rglob('*') if p.is_file()
             and not is_void(root, p.relative_to(root))
             and p not in {n[1] for n in nodes}
             and p.suffix.lower() not in ARCHIVES]
    src_total = sum(p.stat().st_size for p in other) + sum(n[1].stat().st_size for n in nodes)
    est = estimate(nodes) + sum(p.stat().st_size for p in other)

    hr('可打包节点 : %d 个（序列化 %d，资源流 %d）'
       % (len(nodes), sum(1 for n in nodes if n[2] == 4), len(streams)))
    hr('源目录大小 : %s' % human(src_total))
    hr('预估输出   : 约 %s（容器压缩，无损）' % human(est))
    if args.crunch:
        hr('Crunch 模式: 会再小一些，但画质有损、功耗上升')

    tag = ('_容器LZMA' if args.lzma else '_容器') + ('Crunch版' if args.crunch else '版')
    dest = root.with_name(root.name + tag)
    if args.with_bundles:
        dest = bundle_destination(root, dest)
    if args.dry_run:
        _include_bundles(data, args)
        hr('目标目录   : %s' % dest.name)
        hr('（--dry-run：未写入任何文件）')
        return 0
    if dest.exists():
        hr('!! 目标目录已存在，先改名或删除：%s' % dest)
        return 5

    if not args.yes:
        if not sys.stdin.isatty():
            hr('!! 非交互环境，请加 --yes 确认。')
            return 6
        ans = input('确认开始？输出到 %s  [y/N] ' % dest.name).strip().lower()
        if ans not in ('y', 'yes'):
            hr('已取消。')
            return 0

    start = time.perf_counter()
    stage = make_stage(dest)
    scratch = None
    hr('工作目录 : %s' % stage)
    try:
        bundle_nodes = list(nodes)
        if args.crunch:
            exe = find_crunch(args.crunch_exe)
            if exe is None:
                raise SystemExit('找不到 crunch_x64.exe，请放到脚本目录或用 --crunch-exe 指定')
            if digest_file(exe) != CRUNCH_HASH:
                hr('   注意：crunch_x64.exe 不是已验证版本，继续但请自行验证')
            hr('扫描纹理引用…', flush=True)
            regions, unsafe, bad = crunch_plan(data, nodes)
            hr('  已解析纹理区域 %d 个；无法解析的文件 %d 个' % (len(regions), len(bad)))
            if unsafe:
                hr('  为安全起见跳过这些流：%s' % ', '.join(sorted(unsafe)))
            hr('编码纹理…')
            where = choose_scratch(root, exe, args.scratch)
            if where is None:
                raise SystemExit(
                    'crunch_x64.exe 在所有候选目录都无法写文件（通常是被杀毒软件或\n'
                    '“受控文件夹访问”拦截）。解决办法：把本工具目录加入白名单，\n'
                    '或用 --scratch <可写目录> 指定一个允许写入的位置。')
            hr('  临时目录 : %s' % where)
            scratch = Path(tempfile.mkdtemp(prefix='crunch_', dir=where))
            local_exe = scratch / exe.name
            shutil.copy2(exe, local_exe)
            exe = local_exe
            hr('  编码器副本 : %s' % exe)
            chosen = crunch_encode(list(regions.values()), data, streams, scratch, exe,
                                   args.quality, max(1, args.threads), args.limit)
            by_key = {(c['stream'], c['offset'], c['size']): c for c in chosen}
            for t in regions.values():
                c = by_key.get((t['stream'], t['offset'], t['size']))
                if c:
                    t['crn'] = c['crn']
                    t['fmt_out'] = c['fmt_out']
            hr('重排资源流…')
            layout = rewrite_streams(data, regions, unsafe, stage)
            hr('改写资产字段…')
            n = patch_assets(data, [x for x in nodes if x[2] == 4], layout, stage)
            hr('  更新纹理对象 %d 个' % n)
            bundle_nodes = [(name, stage / name, flag) for name, path, flag in nodes]

        for name, path, flag in nodes:
            target = stage / name
            if target.is_file():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)

        hr('复制其余文件…')
        todo = []
        for item in sorted(root.rglob('*')):
            rel = item.relative_to(root)
            if is_void(root, rel) or item in {n[1] for n in nodes}:
                continue
            if item.is_file() and item.suffix.lower() in ARCHIVES:
                continue
            if item.is_file() and rel.parent == Path('.') and item.name in MARKERS:
                continue
            todo.append((item, rel))
        bar = Progress(sum(i.stat().st_size for i, _ in todo if i.is_file()),
                       '复制中', unit='bytes')
        copied = 0
        for item, rel in todo:
            out = stage / rel
            if item.is_dir():
                out.mkdir(parents=True, exist_ok=True)
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, out)
            assert digest_file(item) == digest_file(out), '复制校验失败: %s' % rel
            bar.add(item.stat().st_size, rel.name)
            copied += 1
        bar.finish()
        hr('  已复制 %d 个文件' % copied)

        if not args.loose:
            hr('生成 data.unity3d…')
            build_bundle(bundle_nodes, stage / data.name / 'data.unity3d', version,
                         codec='lzma' if args.lzma else 'lz4hc')
            hr('校验归档…')
            verify_bundle(stage / data.name / 'data.unity3d', bundle_nodes)
            hr('  全部节点解压后与源文件逐字节一致')
            for name, _, _ in nodes:
                (stage / name).unlink(missing_ok=True)

        stats = {'format': 'unityfs-container', 'version': 1,
                 'root': str(root), 'dest': str(dest), 'crunch': args.crunch,
                 'container_codec': 'lzma' if args.lzma else 'lz4hc',
                 'nodes': len(nodes), 'copied': copied,
                 'unity_version': None if args.loose else version,
                 'unityfs_version': None if args.loose else bundle_format(version),
                 'source_bytes': src_total,
                 'seconds': round(time.perf_counter() - start, 1)}
        _include_bundles(stage / data.name, args, stats)
        out_files = [p for p in stage.rglob('*') if p.is_file()]
        stats['output_bytes'] = sum(p.stat().st_size for p in out_files)
        stats['files'] = len(out_files) + 1
        (stage / '_pack_info.json').write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding='utf-8')
        publish_stage(stage, dest)
        hr('')
        hr('完成：%s' % dest)
        hr('  文件 %d 个，%s -> %s（省 %.1f%%）'
           % (stats['files'], human(stats['source_bytes']), human(stats['output_bytes']),
              100 * (1 - stats['output_bytes'] / max(1, stats['source_bytes']))))
        hr('  请先启动游戏，确认开场、立绘、切场景正常，再删除旧目录。')
        return 0
    except BaseException as e:
        hr('!! 失败，中间目录保留在：%s' % stage)
        raise
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())