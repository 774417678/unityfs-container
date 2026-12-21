"""Local Addressables binary catalogs and UnityFS 6/7/8. No CRC bypass."""
from __future__ import annotations
import argparse, hashlib, io, json, lzma, re, shutil, struct, sys, tempfile, zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import lz4.block as lz4



def require(ok, message):
    if not ok:
        raise ValueError(message)


def index(data):
    from addressablestools.decoder import DecoderRegistry, SerializedObjectDecoder as Decoder
    from addressablestools.exceptions import CatalogParseError
    from addressablestools.parser import parse_binary

    registry, offsets = DecoderRegistry(), {}
    @registry.register(Decoder.ASSET_BUNDLE_REQUEST_OPTIONS_MATCH_NAME)
    def read(ctx):
        require(not ctx.is_default, 'default request options')
        item = Decoder.decode_asset_bundle_request_options_binary(ctx.reader, ctx.offset)
        offsets[id(item)] = ctx.offset
        return item
    try:
        cat = parse_binary(data, registry, backend='python')
    except CatalogParseError as exc:
        raise ValueError(f'无法解析 catalog.bin：{exc}') from exc
    require(cat.version == 2 and offsets, 'expected binary catalog v2')
    records = {}
    for loc in cat.iter_locations():
        if id(loc.data) not in offsets:
            continue
        off = offsets[id(loc.data)] + 8
        item = loc.data
        require(struct.unpack_from('<II', data, off) == (item.crc, item.bundle_size), 'layout mismatch')
        key = (loc.internal_id or '').replace('\\', '/')
        require(key not in records or records[key][0] == off, 'ambiguous internal ID: '+key)
        records[key] = (off, item.crc, item.bundle_size, item.hash, item.bundle_name, loc.provider_id,
                        item.common_info.use_unity_web_request_for_local_bundles)
    require(len({r[0] for r in records.values()}) == len(records) == len(offsets), 'shared/unresolved options')
    return records


def decode(buf, size, mode):
    require(0 < size <= 256*1024**2 and 0 < len(buf) <= 256*1024**2, 'block limit')
    if mode == 0:
        raw = buf
    elif mode in (2, 3):
        raw = lz4.decompress(buf, uncompressed_size=size)
    elif mode == 1:
        props, dictionary = struct.unpack_from('<BI', buf)
        require(props < 225 and 4096 <= dictionary <= 128*1024**2, 'LZMA properties')
        dec = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[dict(
            id=lzma.FILTER_LZMA1, dict_size=dictionary, lc=props%9, lp=props//9%5, pb=props//45)])
        raw = dec.decompress(buf[5:], max_length=size+1)
        require(not dec.unused_data, 'trailing LZMA bytes')
    else:
        raise ValueError('unsupported codec')
    require(len(raw) == size, 'wrong decoded length')
    return raw


def cstring(f):
    raw = bytearray()
    for _ in range(4096):
        x = f.read(1)
        if x == b'\0':
            return bytes(raw)
        if not x:
            break
        raw.extend(x)
    raise ValueError('unterminated string')


def _layout(prefix, flags):
    fmt, = struct.unpack_from('>I', prefix, 8)
    revision = prefix[12:].split(b'\0')[1]
    match = re.match(rb'^(\d+)\.(\d+)\.(\d+)', revision)
    v = tuple(map(int, match.groups())) if match else (0, 0, 0)
    if flags & 0x200:
        # In older releases this is NOT a padding flag. Never interpret those
        # layouts as plaintext. Version-stripped v8 postdates the flag switch.
        minimum = {2020: (2020, 3, 34), 2021: (2021, 3, 2), 2022: (2022, 1, 1)}
        require(v >= minimum.get(v[0], (2023, 0, 0)) or
                (fmt == 8 and revision == b'0.0.0'), 'unsupported legacy 0x200 flag')
    end = len(prefix) + 20
    # Late 2019.4 also shipped aligned archives still marked v6.
    if fmt >= 7 or (v[0] == 2019 and v >= (2019, 4, 15)):
        end = (end + 15) & ~15
    return end


def header(f):
    total = f.seek(0, 2); f.seek(0)
    require(f.read(8) == b'UnityFS\0', 'expected UnityFS')
    version, = struct.unpack('>I', f.read(4))
    require(version in (6, 7, 8), 'expected UnityFS v6/v7/v8')
    cstring(f); cstring(f)
    pos = f.tell(); f.seek(0); prefix = f.read(pos)
    length, packed, size, flags = struct.unpack('>QIII', f.read(20))
    require(total == length and 0 < packed <= min(total, 64*1024**2), 'file/table size')
    require(flags & 0x40 and not flags & ~0x2ff, 'unsupported layout or encryption')
    start = _layout(prefix, flags)
    tail = bool(flags & 0x80)
    f.seek(total-packed if tail else start)
    info = io.BytesIO(decode(f.read(packed), size, flags & 63))
    start += 0 if tail else packed
    if flags & 0x200:
        start = (start+15) & ~15
    info.seek(16)
    count, = struct.unpack('>I', info.read(4))
    require(0 < count <= min(1000000, (size-24)//10), 'invalid block count')
    blocks = list(struct.iter_unpack('>IIH', info.read(count*10)))
    require(all(0 < c <= 256*1024**2 and k & ~0x7f == 0 for _,c,k in blocks), 'bad block')
    require(start+sum(c for _,c,_ in blocks) == total-(packed if tail else 0), 'blocks do not fit')
    directory = info.getvalue()[info.tell():]
    n, = struct.unpack('>I', info.read(4))
    require(0 < n <= 100000, 'node count')
    nodes = []
    for _ in range(n):
        offset, length, kind = struct.unpack('>QQI', info.read(20))
        name = cstring(info)
        nodes.append((offset, length, kind, name))
    end = 0
    for offset, length, _, _ in sorted(nodes):
        require(offset >= end, 'overlapping nodes')
        end = offset + length
    require(not info.read(1) and end <= sum(u for u,_,_ in blocks), 'directory bounds')
    require(len({x[3] for x in nodes}) == n, 'duplicate nodes')
    f.seek(start)
    return prefix, blocks, directory, sorted((x[3],x[2]) for x in nodes)


def scan(path, output=None, codec='lz4hc'):
    # CRC covers the contiguous decoded storage stream, including padding and resS.
    crc, digest, entries = 0, hashlib.sha256(), []
    with path.open('rb') as f, tempfile.SpooledTemporaryFile(max_size=8<<20, dir=output.parent if output else None) as tmp:
        prefix, blocks, directory, nodes = header(f)
        for u,c,k in blocks:
            buf = f.read(c); require(len(buf)==c, 'short read')
            raw = decode(buf, u, k & 63)
            crc = zlib.crc32(raw, crc); digest.update(raw)
            if not output:
                continue
            for i in range(0, u, 131072):
                part = raw[i:i+131072]
                if codec == 'lz4hc':
                    blob = lz4.compress(part, mode='high_compression', compression=10, store_size=False)
                    mode = 3
                elif codec == 'lzma':
                    alone = lzma.compress(part, format=lzma.FORMAT_ALONE, preset=6)
                    blob = alone[:5] + alone[13:]; mode = 1
                else:
                    raise ValueError('unknown codec')
                if len(blob) >= len(part):
                    blob, mode = part, 0
                entries.append(struct.pack('>IIH', len(part), len(blob), mode | (k & 64)))
                tmp.write(blob)
        if output:
            table = bytes(16)+struct.pack('>I',len(entries))+b''.join(entries)+directory
            packed = lz4.compress(table,store_size=False)
            # Keep the source padding convention; never introduce 0x200.
            f.seek(len(prefix) + 16)
            flags = 0x42 | (struct.unpack('>I', f.read(4))[0] & 0x200)
            aligned = _layout(prefix, flags)
            start = aligned + len(packed)
            if flags & 0x200:
                start = (start + 15) & ~15
            with output.open('xb') as out:
                out.write(prefix+struct.pack('>QIII',start+tmp.tell(),len(packed),len(table),flags))
                out.write(bytes(aligned-out.tell())); out.write(packed); out.write(bytes(start-out.tell()))
                tmp.seek(0); shutil.copyfileobj(tmp,out)
    return crc,digest.hexdigest(),prefix,nodes


def sha(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def recompress_game(data, files, codec, log):
    """Only operate on copied files in the unpublished game staging tree."""
    skipped = {}
    tasks = []
    catalogs = {}
    prefix = '{UnityEngine.AddressableAssets.Addressables.RuntimePath}/'
    provider = 'UnityEngine.ResourceManagement.ResourceProviders.AssetBundleProvider'

    def skip(path, reason):
        name = path.relative_to(data).as_posix()
        skipped[name] = reason
        log(f'  保留原包 {name}：{reason}')

    for path in files:
        # Treat catalog-managed packages conservatively, including unsupported catalogs.
        owner = None
        for folder in path.parents:
            if (folder / 'catalog.bin').is_file() or folder == data / 'StreamingAssets' / 'aa' or (folder / 'catalog.json').is_file():
                owner = folder
                break
            if folder == data:
                break
        key = None
        if owner:
            if owner not in catalogs:
                cat = owner / 'catalog.bin'
                if not cat.is_file():
                    catalogs[owner] = (None, {})
                    log(f'不支持的目录或校验文件，保留原包：{owner}')
                else:
                    raw = cat.read_bytes()
                    try:
                        records = index(raw)
                    except (ImportError, SyntaxError, ValueError, struct.error) as exc:
                        log(f'无法识别 {cat}，保留原包：{exc}')
                        records = {}
                    catalogs[owner] = (bytearray(raw), records)
            key = prefix + path.relative_to(owner).as_posix()
            record = catalogs[owner][1].get(key)
            if not record or not record[1] or record[5] != provider or record[6]:
                skip(path, '没有匹配的本地非零 CRC 记录')
                continue
        tasks.append((path, owner, key))

    def build(task):
        path, owner, key = task
        with tempfile.TemporaryDirectory(dir=path.parent, prefix='.bundle-') as tmp:
            dest = Path(tmp) / 'new'
            try:
                decoded = scan(path, dest, codec)
            except (ValueError, struct.error, lzma.LZMAError, lz4.LZ4BlockError) as exc:
                return str(exc)
            if owner and decoded[0] != catalogs[owner][1][key][1]:
                return '原包 CRC 与 catalog 不符'
            require(scan(dest) == decoded, 'Bundle 重压缩复核失败：' + str(path))
            dest.replace(path)
            return None

    changed = set()
    processed = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        for (path, owner, key), reason in zip(tasks, pool.map(build, tasks)):
            if reason is not None:
                skip(path, reason)
                continue
            processed += 1
            # A paired hash belongs to the original catalog. Pure recompression
            # preserves decoded CRC; keep both catalog and hash byte-identical.
            if owner and not (owner / 'catalog.hash').exists():
                raw, records = catalogs[owner]
                offset, crc, _, *rest = records[key]
                size = path.stat().st_size
                struct.pack_into('<II', raw, offset, crc, size)
                records[key] = (offset, crc, size, *rest)
                changed.add(owner)
            log(f'  Bundle {processed}/{len(tasks)}  {codec}  {path.name}')
    for owner in changed:
        raw, records = catalogs[owner]
        cat = owner / 'catalog.bin'
        cat.write_bytes(raw)
        require(index(cat.read_bytes()) == records, 'catalog 复核失败：' + str(cat))
    return dict(codec=codec, processed=processed, skipped=skipped)


def selected_inputs(aa, records, files):
    prefix = '{UnityEngine.AddressableAssets.Addressables.RuntimePath}/'
    names = {}
    for key in records:
        if not key.startswith(prefix):
            continue
        rel = Path(key[len(prefix):])
        if rel.anchor or '..' in rel.parts or prefix + rel.as_posix() != key:
            continue
        names.setdefault(rel.name.casefold(), []).append(rel)
    used = set()
    for source in files:
        file = Path(source).resolve(strict=True)
        require(file.is_file() and file.suffix.lower() == '.bundle', 'invalid bundle: '+str(file))
        matches = names.get(file.name.casefold(), [])
        exact = [r for r in matches if file.is_relative_to(aa) and file.relative_to(aa) == r]
        if not file.is_relative_to(aa):
            exact = [r for r in matches if Path(*file.parts[-len(r.parts):]) == r]
        candidates = exact or matches
        require(len(candidates) == 1, '目录中无匹配或有多个同名包：'+str(file))
        rel = candidates[0]
        require(rel not in used, '重复目标，请只勾选一个来源：'+str(rel))
        require((aa/rel).resolve().is_relative_to(aa), 'invalid original path')
        used.add(rel)
        yield file, rel


def package(aa, changes, out, codec='lz4hc', workers=3, crc_only=False, selection=None):
    aa, out = Path(aa).resolve(), Path(out).resolve()
    require(aa.is_dir() and not out.exists() and not out.is_relative_to(aa), 'invalid input or output')
    cat = (aa/'catalog.bin').read_bytes(); records = index(cat)
    if selection is not None:
        files = json.loads(Path(selection).read_text(encoding='utf-8'))
        require(isinstance(files, list), 'expected a bundle list')
        inputs = selected_inputs(aa, records, files)
    else:
        changes = Path(changes).resolve()
        require(changes.is_dir() and not out.is_relative_to(changes), 'invalid changes or output')
        inputs = ((f, f.relative_to(changes)) for f in sorted(changes.rglob('*')) if not f.is_dir())
    targets = []
    for file, rel in inputs:
        require(file.suffix.lower()=='.bundle','unexpected input: '+file.name)
        key = '{UnityEngine.AddressableAssets.Addressables.RuntimePath}/'+rel.as_posix()
        require(key in records, 'not in catalog: '+str(rel))
        off, old, size, _, _, provider, web = records[key]
        require(old and not web and provider=='UnityEngine.ResourceManagement.ResourceProviders.AssetBundleProvider', 'requires local provider and nonzero CRC')
        targets.append((file,rel,key,off,old,size))
    require(targets,'no bundles')
    out.parent.mkdir(parents=True,exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.crc-',dir=out.parent))
    def build(t):
        file,rel,key,off,old,size = t
        src = aa/rel; dest = stage/rel; dest.parent.mkdir(exist_ok=True,parents=True)
        baseline = scan(src)
        require(baseline[0]==old, 'baseline CRC mismatch: '+str(rel))
        if codec == 'keep':
            edited = scan(file); shutil.copyfile(file,dest)
        else:
            edited = scan(file,dest,codec)
        require(edited[2:]==baseline[2:], 'version or node identity changed: '+str(rel))
        require(edited[0] and scan(dest)==edited,'zero CRC or output verification failed')
        return dict(path=rel.as_posix(),key=key,offset=off,old_crc=old,new_crc=edited[0],
                    old_size=size,source_size=src.stat().st_size,new_size=dest.stat().st_size,
                    source_sha256=sha(src),output_sha256=sha(dest),decoded_sha256=edited[1])
    try:
        with ThreadPoolExecutor(max_workers=max(1,min(workers,8))) as pool:
            results = list(pool.map(build,targets))
        patched = bytearray(cat); expected = records.copy()
        for row in results:
            key = row['key']; off,_,size,*rest = records[key]
            size = size if crc_only else row['new_size']
            struct.pack_into('<II',patched,off,row['new_crc'],size)
            expected[key] = (off,row['new_crc'],size,*rest)
        (stage/'catalog.bin').write_bytes(patched)
        require(index((stage/'catalog.bin').read_bytes()) == expected, 'catalog roundtrip failed')
        manifest = dict(codec=codec,crc_only=crc_only,original_catalog_sha256=hashlib.sha256(cat).hexdigest(),
                        catalog_sha256=sha(stage/'catalog.bin'),bundles=results)
        (stage/'report.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
        require(not out.exists(),'output appeared during processing'); stage.rename(out)
        return manifest
    except BaseException:
        shutil.rmtree(stage,ignore_errors=True); raise


def main(argv=None):
    p=argparse.ArgumentParser(description='Repack local UnityFS bundles + update binary catalog v2')
    p.add_argument('--aa',required=True,help='original StreamingAssets/aa')
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument('--selection', help='UTF-8 JSON array of selected Bundle paths')
    source.add_argument('--changes',help='parallel tree with just the edited .bundle files')
    p.add_argument('--out',required=True,help='new overlay directory (aa level)')
    p.add_argument('--codec',choices=['keep','lz4hc','lzma'],default='lz4hc')
    p.add_argument('--crc-only',action='store_true',help='leave BundleSize unchanged')
    p.add_argument('--workers',type=int,default=3)
    args = p.parse_args(argv)
    if sys.version_info < (3, 12):
        p.exit(2, 'Addressables Bundle 回封需要 Python 3.12 或更新版本。\n')
    try:
        print(json.dumps(package(**vars(args)), indent=2))
    except ModuleNotFoundError as exc:
        if exc.name == 'addressablestools':
            p.exit(2, '缺少 Addressables 解析器：请在当前 Python 安装 addressablestools==1.1.1。\n')
        raise
    except (OSError, ValueError, struct.error, lz4.LZ4BlockError) as exc:
        p.exit(2, f'Bundle 回封失败：{exc}\n')
    return 0

if __name__=='__main__':
    sys.exit(main())
