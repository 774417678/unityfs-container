"""Build the Windows single-file GUI executable with PyInstaller.

Run from a Windows x64 machine with Python 3.12:
    py -3.12 tools/build_exe.py

The script creates an isolated build venv under the system temp directory and
leaves only the EXE and its SHA-256 manifest in dist/exe/.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

PYINSTALLER = 'pyinstaller==6.17.0'
APP_DEPS = [
    'UnityPy==1.25.3',
    'lz4==4.4.5',
    'numpy==2.3.5',
    'Pillow==12.0.0',
    'texture2ddecoder==1.0.6',
    'tkinterdnd2==0.4.2',
    'addressablestools==1.1.1',
]
APP_NAME = 'unityfs-container'
VERSION = 'v1.4.0'
EXE_NAME = f'{APP_NAME}-{VERSION}'


def run(args: list[str]) -> None:
    print('+', subprocess.list2cmdline(args), flush=True)
    subprocess.run(args, check=True)


def main() -> int:
    if os.name != 'nt' or sys.platform != 'win32':
        raise SystemExit('This build target requires Windows x64.')
    if sys.version_info[:2] != (3, 12):
        raise SystemExit('Use Python 3.12 x64 to build the Windows executable.')
    if sys.maxsize <= 2**32:
        raise SystemExit('A 64-bit Python interpreter is required.')

    repo = Path(__file__).resolve().parent.parent
    dist = repo / 'dist' / 'exe'
    dist.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='unityfs_exe_build_'))
    venv = work / 'venv'
    py = venv / 'Scripts' / 'python.exe'
    try:
        run([sys.executable, '-m', 'venv', str(venv)])
        run([str(py), '-m', 'pip', 'install', '--disable-pip-version-check',
             '--no-warn-script-location', PYINSTALLER, *APP_DEPS])
        # UnityPy declares an optional audio toolkit that bundles private FMOD
        # binaries; the packer never uses it and its license forbids redistribution.
        run([str(py), '-m', 'pip', 'uninstall', '-y', 'fmod_toolkit', 'pyfmodex'])

        # Build through PyInstaller's Python API to collect native modules and
        # package data from the pinned dependency set.
        builder = work / 'build_onefile.py'
        builder.write_text('''from PyInstaller.__main__ import run
from PyInstaller.utils.hooks import collect_all, collect_data_files
from pathlib import Path
import sys
repo = Path(sys.argv[1])
dist = Path(sys.argv[2])
datas = [(str(repo / 'crunch'), 'crunch'), (str(repo / 'licenses'), 'licenses')]
binaries = []
hidden = {'pack', 'bundle_crc'}
for package in ('UnityPy', 'lz4', 'numpy', 'PIL', 'texture2ddecoder', 'addressablestools'):
    d, b, h = collect_all(package)
    datas += d
    binaries += b
    hidden.update(h)
datas += collect_data_files('tkinterdnd2', include_py_files=True)
args = [str(repo / 'gui.py'), '--name=' + sys.argv[3], '--onefile', '--windowed',
        '--clean', '--noconfirm', '--collect-all=tkinterdnd2',
        '--add-data=' + str(repo / 'crunch') + ';crunch',
        '--add-data=' + str(repo / 'licenses') + ';licenses']
args += ['--add-data=' + src + ';' + dst for src, dst in datas]
args += ['--add-binary=' + src + ';' + dst for src, dst in binaries]
args += ['--hidden-import=' + name for name in sorted(hidden)]
args += ['--distpath=' + str(dist), '--workpath=' + str(dist / '.work'),
         '--specpath=' + str(dist / '.work')]
run(args)
''', encoding='utf-8')
        if os.name == 'nt' and (dist / f'{EXE_NAME}.exe').exists():
            # Windows refuses replacing a running EXE; remove the prior build only
            # after callers have exited it, before PyInstaller assembles the new one.
            (dist / f'{EXE_NAME}.exe').unlink()
        run([str(py), str(builder), str(repo), str(dist), EXE_NAME])

        exe = dist / f'{EXE_NAME}.exe'
        if not exe.is_file() or exe.stat().st_size < 10_000_000:
            raise RuntimeError(f'PyInstaller did not produce a plausible one-file EXE: {exe}')
        digest = hashlib.sha256(exe.read_bytes()).hexdigest()
        manifest = {'file': exe.name, 'version': VERSION, 'bytes': exe.stat().st_size,
                    'sha256': digest, 'pyinstaller': PYINSTALLER,
                    'python': sys.version.split()[0], 'dependencies': APP_DEPS}
        (dist / f'{EXE_NAME}.sha256.json').write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    raise SystemExit(main())
