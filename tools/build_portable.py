"""重新生成发布用的便携环境压缩包（macOS/Linux 不适用，仅 Windows x64）。

用法（需要本机已有可联网的 Python）：
    python tools/build_portable.py --out dist
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PY_VERSION = '3.12.16'
PY_TAG = '20261124'
PY_URL = ('https://github.com/astral-sh/python-build-standalone/releases/download/'
          f'{PY_TAG}/cpython-{PY_VERSION}%2B{PY_TAG}-x86_64-pc-windows-msvc-install_only.tar.gz')

DEPS = ['UnityPy==1.25.3', 'lz4==4.4.5', 'numpy==2.3.5',
        'Pillow==12.0.0', 'texture2ddecoder==1.0.6', 'tkinterdnd2==0.4.2',
        'addressablestools==1.1.1']
# 这两个包捆绑 FMOD 私有库（授权不允许随意再分发），且本工具用不到音频解码
DROP = ['fmod_toolkit', 'pyfmodex', 'pip']
VERSION = 'v1.3.0'


def run(cmd, **kw):
    # Never resolve or uninstall packages in the builder's per-user site.
    if Path(cmd[0]).name.lower() == 'python.exe':
        cmd = [cmd[0], '-I', *cmd[1:]]
    print('>', ' '.join(str(c) for c in cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='dist')
    ap.add_argument('--mirror', default='https://pypi.tuna.tsinghua.edu.cn/simple')
    args = ap.parse_args()

    repo = Path(__file__).resolve().parent.parent
    out = (repo / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='unityfs_build_'))
    try:
        print('下载 CPython', PY_VERSION, flush=True)
        tar = work / 'py.tar.gz'
        urllib.request.urlretrieve(PY_URL, tar)
        run(['tar', '-xzf', str(tar), '-C', str(work)])

        py = work / 'python' / 'python.exe'
        cmd = [str(py), '-m', 'pip', 'install', '--no-cache-dir', '--progress-bar', 'off']
        if args.mirror:
            cmd += ['-i', args.mirror, '--trusted-host', args.mirror.split('/')[2]]
        run(cmd + DEPS)
        run([str(py), '-m', 'pip', 'uninstall', '-y', '--quiet'] + DROP)
        run([str(py), '-c',
             "import importlib.util,sys; bad=[n for n in ('fmod_toolkit','pyfmodex') "
             "if importlib.util.find_spec(n)]; print('excluded packages:', bad); sys.exit(bool(bad))"])

        stage = work / 'unityfs-container-portable'
        stage.mkdir()
        for name in ('pack.py', 'bundle_crc.py', 'Pack.bat', 'gui.py', 'GUI.bat', 'README.md', 'INSTALL.md',
                     'LICENSE', 'THIRD_PARTY_NOTICES.md'):
            shutil.copy2(repo / name, stage / name)
        shutil.copytree(repo / 'licenses', stage / 'licenses')
        shutil.copytree(work / 'python', stage / 'python')

        crunch = repo / 'crunch' / 'crunch_x64.exe'
        if crunch.is_file():
            (stage / 'crunch').mkdir()
            shutil.copy2(crunch, stage / 'crunch' / 'crunch_x64.exe')
            shutil.copy2(repo / 'licenses' / 'crunch-Zlib.txt', stage / 'crunch' / 'license.txt')
        else:
            print('警告：未找到 crunch/crunch_x64.exe，发布包不含 Crunch 模式', flush=True)

        # 精简：保留 GUI 需要的 Tk/Tcl，只去掉测试与调试文件
        for pat in ('*.pdb', 'Lib/test', 'Lib/idlelib', 'Lib/turtledemo'):
            for p in stage.rglob(pat):
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)

        zip_path = out / f'unityfs-container-portable-{VERSION}.zip'
        print('打包', zip_path, flush=True)
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for p in sorted(stage.rglob('*')):
                if p.is_file():
                    z.write(p, Path(stage.name) / p.relative_to(stage))
        digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        info = {'asset': zip_path.name, 'sha256': digest,
                'bytes': zip_path.stat().st_size,
                'python': PY_VERSION, 'deps': DEPS, 'dropped': DROP}
        (out / 'release-info.json').write_text(json.dumps(info, indent=2), encoding='utf-8')
        print(json.dumps(info, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
