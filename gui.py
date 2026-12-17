#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows GUI for unityfs-container: recursive discovery and sequential batch packing.

GUI 只做流程编排：识别游戏目录与已打包目录、按模式调用 pack.py。
核心逻辑（打包/解包/重打包）全部在 pack.py，本文件不复制实现。
"""
import importlib.util
import json
import os
import queue
import re
import subprocess
import sys
import threading
import tempfile
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

FROZEN = bool(getattr(sys, 'frozen', False))
HERE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent)) if FROZEN else Path(__file__).resolve().parent
PACKER = HERE / 'pack.py'


def _worker_command(args):
    if FROZEN:
        return [sys.executable, '--worker', *args]
    return [sys.executable, str(PACKER), *args]
PACK_INFO = '_pack_info.json'
BUNDLE_NAME = 'data.unity3d'
BUNDLE_MAGIC = b'UnityFS'
MODES = {
    'LZ4HC 容器（无损，推荐）': ([], '_容器版'),
    'LZMA 容器（无损，解码较慢）': (['--lzma'], '_容器LZMA版'),
    'LZ4HC + Crunch（有损、功耗上升）': (['--crunch'], '_容器Crunch版'),
    'LZMA + Crunch（有损、功耗最高）': (['--lzma', '--crunch'], '_容器LZMACrunch版'),
    '只检测并预估（不写文件）': (['--dry-run'], None),
}
MAX_DISCOVERY_DEPTH = 8
STAGING_MARKERS = ('.building-', '.publishing-')
REPACK_SUFFIXES = ('_容器LZMACrunch版', '_容器Crunch版', '_容器LZMA版', '_容器版')
EXIT_CRUNCH_LOSS = 8

_CORE = None
_CORE_LOADED = False


def _core():
    """Lazily import pack.py as a module so the GUI can reuse its public API."""
    global _CORE, _CORE_LOADED
    if _CORE_LOADED:
        return _CORE
    _CORE_LOADED = True
    try:
        if FROZEN:
            import pack as module
        else:
            spec = importlib.util.spec_from_file_location('unityfs_pack_core', str(PACKER))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        _CORE = module
    except Exception:
        _CORE = None
    return _CORE


def _fmt_setting(codec, crunch):
    if codec is None:
        return '未知'
    return ('LZMA' if codec == 'lzma' else 'LZ4HC') + ('+Crunch' if crunch else '')


def _is_staging_dir(path):
    name = Path(path).name.casefold()
    return any(marker in name for marker in STAGING_MARKERS)


def _find_bundle(path):
    """Return the data.unity3d of a root (at root or inside a *_Data dir), else None."""
    path = Path(path)
    direct = path / BUNDLE_NAME
    if direct.is_file():
        return direct
    try:
        children = sorted(p for p in path.iterdir() if p.is_dir() and p.name.endswith('_Data'))
    except OSError:
        return None
    for data in children:
        candidate = data / BUNDLE_NAME
        if candidate.is_file():
            return candidate
    return None


def _has_bundle_signature(path):
    try:
        with open(path, 'rb') as handle:
            return handle.read(len(BUNDLE_MAGIC)) == BUNDLE_MAGIC
    except OSError:
        return False


def _is_packed_root(path):
    """识别可解析的 UnityFS 包；优先使用核心严格解析器，避免只看签名。"""
    path = Path(path)
    if not path.is_dir() or _is_staging_dir(path):
        return False
    if not (path / PACK_INFO).is_file():
        return False
    bundle = _find_bundle(path)
    if bundle is None or not _has_bundle_signature(bundle):
        return False
    core = _core()
    if core is not None:
        if hasattr(core, 'inspect_packed'):
            try:
                if core.inspect_packed(path) is not None:
                    return True
            except Exception:
                # 带项目 marker 的损坏包仍进入队列，稍后显示核心的可读错误；
                # 不把它误当作普通游戏目录再次打包。
                if (path / PACK_INFO).is_file():
                    return True
        if hasattr(core, 'parse_bundle') and not (path / PACK_INFO).is_file():
            try:
                core.parse_bundle(bundle)
                return True
            except Exception:
                return False
    return (path / PACK_INFO).is_file()


def _is_game_root(path):
    """Match the same Windows Unity signature used by pack.py, without loading UnityPy."""
    path = Path(path)
    if not path.is_dir() or _is_staging_dir(path):
        return False
    if (path / PACK_INFO).is_file():
        return False
    data_dirs = sorted(p for p in path.iterdir() if p.is_dir() and p.name.endswith('_Data'))
    has_exe = any(p.is_file() and p.suffix.lower() == '.exe'
                  and p.name.lower() != 'unitycrashhandler64.exe' for p in path.iterdir())
    for data in data_dirs:
        if has_exe and ((data / 'globalgamemanagers').is_file() or (data / BUNDLE_NAME).is_file()):
            return True
    return (path / BUNDLE_NAME).is_file()


def discover_roots(path, max_depth=MAX_DISCOVERY_DEPTH):
    """Return [(Path, kind)] at or below *path*; kind is 'packed' or 'loose'."""
    start = Path(path).expanduser()
    if start.is_file():
        start = start.parent
    try:
        start = start.resolve()
    except OSError:
        return []
    if not start.is_dir():
        return []
    found = []
    seen = set()
    stack = [(start, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            key = str(current.resolve()).casefold()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        if _is_packed_root(current):
            found.append((current, 'packed'))
            continue
        if _is_game_root(current):
            found.append((current, 'loose'))
            continue
        if depth >= max_depth:
            continue
        try:
            children = sorted((p for p in current.iterdir()
                               if p.is_dir() and not p.is_symlink() and not _is_staging_dir(p)),
                              key=lambda p: p.name.casefold(), reverse=True)
        except OSError:
            continue
        stack.extend((child, depth + 1) for child in children)
    return sorted(found, key=lambda item: str(item[0]).casefold())


def _inspect_packed(path):
    """Return codec/crunch plus explicit known flags for packed-root planning."""
    path = Path(path)
    core = _core()
    if core is not None and hasattr(core, 'inspect_packed'):
        try:
            info = core.inspect_packed(path)
        except Exception:
            info = None
        if info:
            codec = info.get('codec') or info.get('container_codec')
            if codec not in ('lzma', 'lz4hc'):
                codec = None
            crunch_known = bool(info.get('crunch_known', 'crunch' in info))
            return {'codec': codec,
                    'codec_known': codec is not None,
                    'crunch': info.get('crunch') if crunch_known else None,
                    'crunch_known': crunch_known,
                    'nodes': info.get('nodes')}
    info = {}
    try:
        info = json.loads((path / PACK_INFO).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        info = {}
    codec = info.get('container_codec')
    if codec not in ('lzma', 'lz4hc'):
        codec = None
    crunch_known = 'crunch' in info
    return {'codec': codec,
            'codec_known': codec is not None,
            'crunch': info.get('crunch') if crunch_known else None,
            'crunch_known': crunch_known,
            'nodes': info.get('nodes')}


class Job:
    __slots__ = ('path', 'kind', 'codec', 'codec_known', 'crunch', 'crunch_known', 'nodes')

    def __init__(self, path, kind, codec=None, codec_known=None, crunch=None, crunch_known=None, nodes=None):
        self.path = Path(path)
        self.kind = kind
        self.codec = codec
        self.codec_known = codec is not None if codec_known is None else bool(codec_known)
        self.crunch = crunch
        self.crunch_known = crunch is not None if crunch_known is None else bool(crunch_known)
        self.nodes = nodes

    @property
    def key(self):
        return str(self.path).casefold()

    def label(self):
        if self.kind != 'packed':
            return '[游戏目录] %s' % self.path
        suffix = (_fmt_setting(self.codec, self.crunch)
                  if self.codec_known and self.crunch_known else '未知')
        return '[已打包·%s] %s' % (suffix, self.path)


def _output_path(root, lzma=False, crunch=False, unpack=False):
    """Prefer pack.py's output_path(); fall back to the documented sibling naming."""
    core = _core()
    if core is not None and hasattr(core, 'output_path'):
        try:
            return Path(core.output_path(root, lzma=lzma, crunch=crunch, unpack=unpack))
        except Exception:
            pass
    root = Path(root)
    if unpack:
        return root.with_name(root.name + '_解包')
    base = root.name
    for suffix in REPACK_SUFFIXES:
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    suffix = ('_容器LZMA' if lzma else '_容器') + ('Crunch版' if crunch else '版')
    return root.with_name(base + suffix)


try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    RootBase = TkinterDnD.Tk
    HAS_DND = True
except Exception:
    DND_FILES = None
    RootBase = tk.Tk
    HAS_DND = False


class App(RootBase):
    def __init__(self):
        super().__init__()
        self.busy = False
        self._closing = False
        self._cancel_requested = False
        self.jobs = []
        self.plan = []
        self.current_root = None
        self.proc = None
        self.active_token = 0
        self.output_dir = None
        self.retained_dir = None
        self._out_hint = None
        self._current_out = None
        self._dry_run = False
        self.queue = queue.Queue()
        self.title('Unity 容器打包器')
        self.geometry('900x720')
        self.minsize(780, 600)
        self.mode_var = tk.StringVar(value=next(iter(MODES)))
        self.status_var = tk.StringVar(value='拖入一个或多个目录；会递归查找游戏与已打包目录。')
        self._build()
        self.protocol('WM_DELETE_WINDOW', self._on_close)
        self.after(100, self._poll)

    def _build(self):
        outer = ttk.Frame(self, padding=18)
        outer.pack(fill='both', expand=True)
        ttk.Label(outer, text='Unity 容器打包器', font=('Segoe UI', 17, 'bold')).pack(anchor='w')
        ttk.Label(outer, text='数据无价，压缩有风险，请自行做好备份。源目录只读，结果写入旁边的新目录。',
                  foreground='#9b342b').pack(anchor='w', pady=(4, 12))
        ttk.Label(outer, text='cinene', foreground='#7a8188',
                  font=('Segoe UI', 9)).pack(anchor='e', pady=(0, 4))

        row = ttk.Frame(outer)
        row.pack(fill='x')
        ttk.Label(row, text='添加目录').pack(side='left')
        self.path_entry = ttk.Entry(row)
        self.path_entry.pack(side='left', fill='x', expand=True, padx=8)
        ttk.Button(row, text='浏览…', command=self._browse).pack(side='left')
        ttk.Button(row, text='探查并加入', command=self._add_entry).pack(side='left', padx=(8, 0))
        bundle_row = ttk.Frame(outer)
        bundle_row.pack(fill='x', pady=(8, 0))
        self.bundle_mode = tk.BooleanVar(self, False)
        self.bundle_check = ttk.Checkbutton(bundle_row, text='一并打包 Bundle', variable=self.bundle_mode)
        self.bundle_check.pack(side='left')
        self.bundle_btn = ttk.Button(bundle_row, text='单独回封 Bundle…', command=self._choose_bundles)
        self.bundle_btn.pack(side='left', padx=10)
        ttk.Label(bundle_row, text='勾选后，游戏和 Bundle 一起按下方模式重压缩，输出一份完整游戏。').pack(side='left')

        self.drop = tk.Label(outer, text='拖入游戏目录，或拖入 .bundle、平台目录、aa 自动选择回封包',
                             relief='groove', bd=1, height=3, background='#f4f6f7', foreground='#3f5966')
        self.drop.pack(fill='x', pady=(10, 8))
        if HAS_DND:
            self.drop.drop_target_register(DND_FILES)
            self.drop.dnd_bind('<<Drop>>', self._drop)
        else:
            self.drop.configure(text='目录拖放扩展未加载；请使用“浏览…”选择目录。')

        queue_row = ttk.Frame(outer)
        queue_row.pack(fill='both', expand=True, pady=(0, 10))
        ttk.Label(queue_row, text='待处理队列（游戏目录 / 已打包目录）').pack(anchor='w')
        list_frame = ttk.Frame(queue_row)
        list_frame.pack(fill='both', expand=True, pady=(4, 0))
        self.job_list = tk.Listbox(list_frame, selectmode='extended', height=7, activestyle='dotbox')
        list_scroll = ttk.Scrollbar(list_frame, orient='vertical', command=self.job_list.yview)
        self.job_list.configure(yscrollcommand=list_scroll.set)
        if HAS_DND:
            for widget in (self, self.job_list, self.path_entry):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind('<<Drop>>', self._drop)
        self.job_list.pack(side='left', fill='both', expand=True)
        list_scroll.pack(side='right', fill='y')
        queue_actions = ttk.Frame(queue_row)
        queue_actions.pack(fill='x', pady=(5, 0))
        ttk.Button(queue_actions, text='移除选中', command=self._remove_selected).pack(side='left')
        ttk.Button(queue_actions, text='清空队列', command=self._clear_jobs).pack(side='left', padx=8)

        mode_row = ttk.Frame(outer)
        mode_row.pack(fill='x', pady=(0, 6))
        ttk.Label(mode_row, text='模式').pack(side='left')
        self.mode_box = ttk.Combobox(mode_row, textvariable=self.mode_var,
                                     values=list(MODES), state='readonly', width=42)
        self.mode_box.pack(side='left', padx=8)
        ttk.Label(mode_row, text='Crunch 会增加运行时功耗、发热且可能卡顿。',
                  foreground='#9b342b').pack(side='left', padx=8)
        ttk.Label(outer, text='已打包目录会按所选模式重新打包；设置不同时会先确认。仅解包请用下方按钮。',
                  foreground='#3f5966').pack(anchor='w', pady=(0, 10))

        action = ttk.Frame(outer)
        action.pack(fill='x', pady=(0, 10))
        self.start_btn = ttk.Button(action, text='开始依次打包 / 重打包', command=self._start)
        self.start_btn.pack(side='left')
        self.cancel_btn = ttk.Button(action, text='取消当前并清空队列', command=self._cancel, state='disabled')
        self.cancel_btn.pack(side='left', padx=8)
        self.unpack_btn = ttk.Button(action, text='仅解包选中', command=self._unpack_selected)
        self.unpack_btn.pack(side='left')
        self.open_btn = ttk.Button(action, text='打开最后输出目录', command=self._open_output, state='disabled')
        self.open_btn.pack(side='left', padx=8)
        self.progress = ttk.Progressbar(action, mode='determinate', maximum=100, length=190)
        self.progress.pack(side='right', fill='x', expand=True, padx=(12, 0))

        ttk.Label(outer, textvariable=self.status_var).pack(anchor='w', pady=(0, 6))
        log_frame = ttk.Frame(outer)
        log_frame.pack(fill='both', expand=True)
        self.log = tk.Text(log_frame, wrap='none', height=10, state='disabled', font=('Consolas', 9))
        yscroll = ttk.Scrollbar(log_frame, orient='vertical', command=self.log.yview)
        self.log.configure(yscrollcommand=yscroll.set)
        self.log.pack(side='left', fill='both', expand=True)
        yscroll.pack(side='right', fill='y')

    def _browse(self):
        chosen = filedialog.askdirectory(title='选择目录（会递归查找游戏与已打包目录）', mustexist=True)
        if chosen:
            self._add_paths([Path(chosen)])

    def _add_entry(self):
        raw = self.path_entry.get().strip().strip('"')
        if raw:
            self._add_paths([Path(raw)])

    def _drop(self, event):
        try:
            paths = [Path(p) for p in self.tk.splitlist(event.data)]
            self.after_idle(lambda: self._add_paths(paths))
            return 'copy'
        except Exception as exc:
            messagebox.showerror('拖放失败', str(exc), parent=self)

    def _choose_bundles(self):
        selected = self.job_list.curselection()
        raw = self.path_entry.get().strip().strip('"')
        if len(selected) > 1 or (not selected and not raw and len(self.jobs) > 1):
            return messagebox.showinfo('选择游戏', '请先在队列中选中一个游戏。', parent=self)
        if selected:
            paths = [self.jobs[selected[0]].path]
        elif raw:
            paths = [Path(raw)]
        else:
            paths = [job.path for job in self.jobs]
        self._bundle_dialog(paths)

    def _add_paths(self, paths):
        bundles, other = [], []
        for path in paths:
            if (path.suffix.lower() == '.bundle' or path.name.lower() == 'catalog.bin'
                    or (path / 'catalog.bin').is_file() or (path.parent / 'catalog.bin').is_file()
                    or (path.is_dir() and not _is_game_root(path) and not _is_packed_root(path)
                        and (next(path.glob('*.bundle'), None) or next(path.glob('*/*.bundle'), None)))):
                bundles.append(path)
            else:
                other.append(path)
        if bundles:
            if self.busy:
                self.status_var.set('请等待当前任务结束再添加 Bundle。')
            else:
                self._bundle_dialog(bundles)
        if not other:
            return
        paths = other
        added = []
        already = {job.key for job in self.jobs}
        if self.current_root:
            already.add(str(self.current_root).casefold())
        for path in paths:
            for root, kind in discover_roots(path):
                key = str(root).casefold()
                if key in already:
                    continue
                job = Job(root, kind)
                if kind == 'packed':
                    info = _inspect_packed(root)
                    job.codec = info.get('codec')
                    job.codec_known = bool(info.get('codec_known', job.codec is not None))
                    job.crunch = info.get('crunch')
                    job.crunch_known = bool(info.get('crunch_known', job.crunch is not None))
                    job.nodes = info.get('nodes')
                self.jobs.append(job)
                already.add(key)
                added.append(job)
        self._refresh_jobs()
        if added:
            packed = sum(1 for job in added if job.kind == 'packed')
            tail = '，其中 %d 个已打包' % packed if packed else ''
            self.status_var.set(f'已加入 {len(added)} 个目录{tail}，队列共 {len(self.jobs)} 个。')
        else:
            self.status_var.set('未发现新的游戏目录或已打包目录。')

    def _refresh_jobs(self):
        self.job_list.delete(0, 'end')
        for job in self.jobs:
            self.job_list.insert('end', job.label())

    def _remove_selected(self):
        if self.busy:
            return
        selected = set(self.job_list.curselection())
        self.jobs = [job for i, job in enumerate(self.jobs) if i not in selected]
        self._refresh_jobs()

    def _clear_jobs(self):
        if not self.busy:
            self.jobs.clear()
            self._refresh_jobs()

    def _append(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text)
        self.log.see('end')
        self.log.configure(state='disabled')

    def _set_running(self, running):
        self.busy = running
        self.start_btn.configure(state='disabled' if running else 'normal')
        self.cancel_btn.configure(state='normal' if running else 'disabled')
        self.bundle_check.configure(state='disabled' if running else 'normal')
        locked = running
        self.mode_box.configure(state='disabled' if locked else 'readonly')
        self.unpack_btn.configure(state='disabled' if locked else 'normal')
        self.bundle_btn.configure(state='disabled' if running else 'normal')
        if running:
            self.open_btn.configure(state='disabled')

    # ------------------------------------------------------------------ start
    def _start(self):
        if self.busy:
            return
        if not self.jobs:
            self._add_entry()
        if not self.jobs:
            messagebox.showerror('没有游戏', '请拖入目录，或选择一个可探查到 Unity 游戏的目录。', parent=self)
            return
        mode = self.mode_var.get()
        flags, suffix = MODES[mode]
        lzma = '--lzma' in flags
        crunch = '--crunch' in flags
        dry = '--dry-run' in flags
        include = self.bundle_mode.get()
        if crunch and not messagebox.askyesno(
                'Crunch 风险确认',
                'Crunch 为有损纹理编码，会增加游戏运行时 CPU 功耗、发热和加载卡顿。\n\n仍要继续吗？',
                parent=self):
            return

        want_codec = 'lzma' if lzma else 'lz4hc'
        want_label = _fmt_setting(want_codec, crunch)
        plan = []
        differing = []
        unknown = []
        skipped = []
        for job in list(self.jobs):
            if job.kind == 'packed':
                if dry:
                    if include:
                        plan.append(dict(job=job, repack=True, flags=['--dry-run'], lzma=False, crunch=False))
                    else:
                        skipped.append((job, '检测模式不处理已打包目录（已跳过）'))
                    continue
                dest = _output_path(job.path, lzma=lzma, crunch=crunch)
                if include:
                    dest = _core().bundle_destination(job.path, dest)
                if dest != job.path and dest.exists():
                    skipped.append((job, '目标目录已存在：%s（已跳过，源包未改动）' % dest.name))
                    continue
                if job.crunch is True and not crunch:
                    skipped.append((job, '当前包含 Crunch 有损数据，无法切回无 Crunch（画质不可逆，已跳过；源包未改动）'))
                    continue
                if not job.codec_known or not job.crunch_known:
                    unknown.append(job)
                elif job.codec == want_codec and job.crunch == crunch:
                    if not include:
                        skipped.append((job, '压缩设置与现有包一致，无需重新打包（已跳过）'))
                        continue
                else:
                    differing.append(job)
                plan.append({'job': job, 'repack': True, 'lzma': lzma, 'crunch': crunch,
                             'dest': dest})
            else:
                dest = job.path.with_name(job.path.name + suffix) if suffix else None
                if include and dest is not None:
                    dest = _core().bundle_destination(job.path, dest)
                if dest is not None and dest.exists():
                    skipped.append((job, '输出目录已存在：%s（已跳过）' % dest.name))
                    continue
                plan.append({'job': job, 'repack': False, 'flags': list(flags), 'dest': dest})

        for job, note in skipped:
            self._append(f'[{job.path}]\n  {note}\n')

        if differing or unknown:
            if not self._confirm_repack(differing, unknown, want_label):
                keys = {job.key for job in differing} | {job.key for job in unknown}
                plan = [item for item in plan if item['job'].key not in keys]
                for job in differing:
                    self._append(f'[{job.path}]\n  已跳过（压缩设置不同，未确认重新打包）。\n')
                for job in unknown:
                    self._append(f'[{job.path}]\n  已跳过（现有压缩设置未知，未确认重新打包）。\n')

        if not plan:
            self.status_var.set('没有可执行的任务。')
            return
        if include:
            for item in plan:
                item['with_bundles'] = True
        self._begin(plan)

    def _confirm_repack(self, differing, unknown, want_label):
        lines = []
        for job in differing:
            lines.append('· %s\n    现有：%s    本次：%s'
                         % (job.path.name, _fmt_setting(job.codec, job.crunch), want_label))
        for job in unknown:
            lines.append('· %s\n    现有：未知（缺少或无法读取 %s）    本次：%s'
                         % (job.path.name, PACK_INFO, want_label))
        detail = '\n\n'.join(lines)
        text = ('以下已打包目录的现有压缩设置与本次选择不同：\n\n%s\n\n'
                '继续会从现有容器解出资源，再按新设置生成旁边的新目录；原始游戏目录和现有已打包目录均保持不变。'
                '新包输出到旁边的独立目录。\n' % detail)
        if any(job.crunch is True for job in differing) and 'Crunch' not in want_label:
            text += ('\n注意：Crunch 是有损压缩，容器内贴图无法恢复原始画质；工具会拒绝降级为无 Crunch，请从原始松散资源重新打包。'
                     '\n')
        if unknown and 'Crunch' not in want_label:
            text += ('\n有目录的 Crunch 状态未知。为避免错误处理有损资源，'
                     '核心会在写入前拒绝无 Crunch 重打包。\n')
        text += '\n选择“否”将跳过这些目录，其余任务照常执行。'
        return messagebox.askyesno('重新打包确认（压缩设置不同）', text, parent=self)

    def _begin(self, plan):
        self._cancel_requested = False
        self._current_out = None
        self._out_hint = None
        self._failures = []
        self.progress['value'] = 0
        self.plan = list(plan)
        self._set_running(True)
        self._launch_next()

    def _bundle_dialog(self, paths=()):
        if self.busy:
            return
        dialog = tk.Toplevel(self)
        dialog.title('Bundle 回封 · 勾选要打包的文件')
        dialog.transient(self)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill='both', expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(3, weight=1)
        aa, out, query, hint = [tk.StringVar(dialog) for _ in range(4)]
        codec = tk.StringVar(dialog, 'lz4hc')
        crc_only = tk.BooleanVar(dialog)
        entries = {}
        visible = []
        automatic = ''

        def suggest(*_):
            nonlocal automatic
            if out.get() not in ('', automatic) or not aa.get():
                return
            root = Path(aa.get())
            parent = root.parent
            if parent.name.lower() == 'streamingassets':
                parent = parent.parent.parent
            dest = parent / 'aa_回封'
            n = 1
            while dest.exists():
                n += 1
                dest = parent / f'aa_回封_{n}'
            automatic = str(dest)
            out.set(automatic)

        aa.trace_add('write', suggest)
        def locate(path):
            base = path if path.is_dir() else path.parent
            for folder in (base, *base.parents):
                if (folder / 'catalog.bin').is_file():
                    return folder
                if folder == folder.parent:
                    break
                for pattern in ('aa/catalog.bin', 'StreamingAssets/aa/catalog.bin', '*_Data/StreamingAssets/aa/catalog.bin'):
                    hits = list(folder.glob(pattern))
                    if hits:
                        return hits[0].parent if len(hits) == 1 else None
            return None

        def refresh(*_):
            visible[:] = [p for p in entries if query.get().casefold() in str(p).casefold()]
            tree.delete(*tree.get_children())
            for i, p in enumerate(visible):
                tree.insert('', 'end', iid=str(i), values=('☑' if entries[p] else '☐', p.name, str(p.parent)))
            hint.set(f'已选 {sum(entries.values())} / {len(entries)}    显示 {len(visible)}' +
                     ('    请指定原游戏或 aa 目录' if not aa.get() else '    输出包含配套 catalog.bin'))

        def add(items):
            roots = set()
            for item in items:
                path = Path(item).resolve()
                root = locate(path)
                if root:
                    roots.add(root)
                single = path.is_file() and path.suffix.lower() == '.bundle'
                if path.name.lower() == 'catalog.bin':
                    path = path.parent
                if root and root.is_relative_to(path):
                    path = root
                for f in ([path] if single else sorted(path.rglob('*.bundle'))):
                    if f.is_file():
                        entries[f] = single or entries.get(f, False)
            if not aa.get() and len(roots) == 1:
                aa.set(str(roots.pop()))
            elif len(roots) > 1:
                aa.set('')
            query.set('')

        def browse(field):
            folder = filedialog.askdirectory(parent=dialog, mustexist=True)
            if not folder:
                return
            if field is out:
                out.set('')
                out.set(str(Path(folder) / 'aa_回封'))
            else:
                root = locate(Path(folder))
                if not root:
                    return messagebox.showerror('未识别', '请选择唯一对应的原游戏或 aa 目录。', parent=dialog)
                aa.set(str(root))
                if not entries:
                    add([root])
                refresh()

        for row, (title, field) in enumerate((('原始 aa', aa), ('新输出目录', out))):
            ttk.Label(body, text=title).grid(row=row, column=0, sticky='w')
            ttk.Entry(body, textvariable=field, width=72).grid(row=row, column=1, sticky='ew', padx=8, pady=4)
            ttk.Button(body, text='选原游戏 / aa' if not row else '选父目录', command=lambda f=field: browse(f)).grid(row=row, column=2)
        bar = ttk.Frame(body)
        bar.grid(row=2, columnspan=3, sticky='ew', pady=8)
        ttk.Button(bar, text='添加 Bundle…', command=lambda: add(filedialog.askopenfilenames(parent=dialog, filetypes=[('Bundle','*.bundle')]))).pack(side='left')
        ttk.Button(bar, text='扫描目录…', command=lambda: add(filter(None,[filedialog.askdirectory(parent=dialog)]))).pack(side='left', padx=6)
        ttk.Label(bar, text='搜索').pack(side='left')
        ttk.Entry(bar, textvariable=query).pack(side='left', fill='x', expand=True, padx=6)
        tree = ttk.Treeview(body, columns=('check','file','folder'), show='headings', height=14)
        for key, title, width in [('check','选择',54), ('file','Bundle 文件名',380), ('folder','来源目录',310)]:
            tree.heading(key, text=title)
            tree.column(key, width=width, stretch=key!='check')
        tree.grid(row=3, columnspan=3, sticky='nsew')
        scroll = ttk.Scrollbar(body, command=tree.yview)
        scroll.grid(row=3, column=3, sticky='ns')
        tree.configure(yscrollcommand=scroll.set)
        def mark(value, rows=None):
            for i in (tree.get_children() if rows is None else rows):
                p = visible[int(i)]
                entries[p] = not entries[p] if value is None else value
                tree.set(i,'check','☑' if entries[p] else '☐')
            hint.set(f'已选 {sum(entries.values())} / {len(entries)}    显示 {len(visible)}')
        def click(event):
            row = tree.identify_row(event.y)
            if row and tree.identify_region(event.x,event.y) == 'cell':
                mark(None,[row])
        tree.bind('<Button-1>',click)
        tree.bind('<space>',lambda e: mark(None, tree.selection()))
        query.trace_add('write', refresh)
        for label, value in [('全选当前',True), ('取消当前',False), ('反选',None)]:
            ttk.Button(bar, text=label, command=lambda v=value: mark(v)).pack(side='left')
        ttk.Label(body, textvariable=hint).grid(row=4,columnspan=3,sticky='w',pady=6)
        ttk.Label(body, text='拖入文件自动勾选，拖入目录后点选行。外部改包保留原文件名即可；原包必须未修改。').grid(row=5,columnspan=3,sticky='w')
        options = ttk.Frame(body)
        options.grid(row=6,columnspan=3,sticky='ew',pady=8)
        ttk.Combobox(options, textvariable=codec, values=('lz4hc','lzma','keep'), state='readonly', width=10).pack(side='left')
        ttk.Checkbutton(options, text='只写 CRC，保留原 BundleSize', variable=crc_only).pack(side='left',padx=8)
        if HAS_DND:
            def drop(event):
                items = dialog.tk.splitlist(event.data)
                dialog.after_idle(lambda: add(items))
                return 'copy'
            for w in (dialog, tree):
                w.drop_target_register(DND_FILES)
                w.dnd_bind('<<Drop>>', drop)
        def submit():
            files = [str(p) for p, checked in entries.items() if checked]
            root = Path(aa.get()).resolve()
            dest = Path(out.get()).resolve()
            if not files or not aa.get() or not (root/'catalog.bin').is_file():
                return messagebox.showerror('无法开始', '请勾选 Bundle 并指定含 catalog.bin 的原始 aa。', parent=dialog)
            if not out.get() or dest.exists() or dest.is_relative_to(root):
                return messagebox.showerror('无法开始', '请指定原始 aa 之外的新目录。', parent=dialog)
            with tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json', delete=False) as f:
                json.dump(files, f)
            args = ['bundle','--aa',str(root),'--selection',f.name,'--out',str(dest),'--codec',codec.get()]
            if crc_only.get():
                args.append('--crc-only')
            dialog.destroy()
            self._begin([{'job':Job(root,'bundle'), 'bundle_args':args, 'dest':dest, 'selection':Path(f.name)}])
        ttk.Button(options,text='开始回封', command=submit).pack(side='right')
        ttk.Button(options,text='取消',command=dialog.destroy).pack(side='right',padx=8)
        dialog.bind('<Escape>',lambda _: dialog.destroy())
        add(paths)

    # ------------------------------------------------------------- unpack only
    def _unpack_selected(self):
        if self.busy:
            return
        selected = list(self.job_list.curselection())
        if not selected:
            messagebox.showinfo('未选择', '请先在队列中选中要解包的已打包目录。', parent=self)
            return
        jobs = [self.jobs[i] for i in selected if i < len(self.jobs) and self.jobs[i].kind == 'packed']
        if not jobs:
            messagebox.showinfo('没有可解包项', '选中的目录都不是本工具打包的目录；只有已打包目录可以解包。',
                                parent=self)
            return
        plan = []
        for job in jobs:
            dest = _output_path(job.path, unpack=True)
            if dest.exists():
                self._append(f'[{job.path}]\n  解包目标已存在：{dest.name}（已跳过）\n')
                continue
            plan.append({'job': job, 'unpack': True, 'dest': dest})
        if not plan:
            self.status_var.set('没有可解包的任务（目标目录均已存在）。')
            return
        self._begin(plan)

    # ---------------------------------------------------------------- pipeline
    def _launch_next(self):
        if self._cancel_requested or not self.plan:
            self.current_root = None
            self.proc = None
            self._set_running(False)
            self._refresh_jobs()
            if self._cancel_requested:
                self.status_var.set('已取消队列。')
                self._append('已取消当前任务，剩余队列已清空。\n')
            elif self._failures:
                names = '、'.join(name for name in (p.name for p, _ in self._failures[:3]) if name)
                extra = ' 等' if len(self._failures) > 3 else ''
                self.status_var.set(f'队列结束：{len(self._failures)} 个失败（{names}{extra}）')
            elif self.output_dir and self.output_dir.is_dir():
                self.status_var.set(f'全部任务完成。最后输出：{self.output_dir}')
            else:
                self.status_var.set('全部任务完成。')
            return
        item = self.plan.pop(0)
        job = item['job']
        self.current_root = job.path
        if 'bundle_args' in item:
            cmd = _worker_command(item['bundle_args'])
        elif item.get('unpack'):
            cmd = _worker_command(['--unpack', '--root', str(job.path), '--yes'])
        elif item.get('repack'):
            args = ['--repack', *item.get('flags', [])]
            if item['lzma']:
                args.append('--lzma')
            if item['crunch']:
                args.append('--crunch')
            args.extend(['--root', str(job.path), '--yes'])
            cmd = _worker_command(args)
        else:
            cmd = _worker_command(['--root', str(job.path), *item['flags'], '--yes'])
        if item.get('with_bundles'):
            cmd.append('--with-bundles')
        self._out_hint = item.get('dest')
        self._current_out = None
        self._dry_run = '--dry-run' in item.get('flags', [])
        self.open_btn.configure(state='disabled')
        self.active_token += 1
        token = self.active_token
        self._append(f'\n[{job.path}]\n> {subprocess.list2cmdline(cmd)}\n')
        self.status_var.set(f'运行中：{job.path}（剩余 {len(self.plan)} 个）')
        self.progress['value'] = 0
        try:
            self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding='utf-8',
                                         errors='replace',
                                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except Exception as exc:
            if item.get('selection'):
                item['selection'].unlink(missing_ok=True)
            self._append(f'启动失败：{exc}\n')
            self.queue.put(('done', token, 1))
            return
        threading.Thread(target=self._run, args=(self.proc, token, item.get('selection')), daemon=True).start()

    def _run(self, proc, token, selection=None):
        code = 1
        try:
            for line in proc.stdout:
                self.queue.put(('line', line))
                match = re.search(r'(\d{1,3}(?:\.\d+)?)%', line)
                if match:
                    self.queue.put(('progress', float(match.group(1))))
            code = proc.wait()
        except Exception as exc:
            self.queue.put(('line', f'读取打包器输出失败：{exc}\n'))
        if selection:
            try:
                selection.unlink(missing_ok=True)
            except OSError as exc:
                self.queue.put(('line', str(exc)))
        self.queue.put(('done', token, code))

    def _stop_process_tree(self, proc):
        if proc is None or proc.poll() is not None:
            return
        if os.name == 'nt':
            try:
                subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            if proc.poll() is None:
                proc.terminate()
        except OSError:
            pass

    def _cancel(self):
        if not self.busy:
            return
        self._cancel_requested = True
        self.plan.clear()
        self.jobs.clear()
        proc = self.proc
        if proc is not None:
            if proc.poll() is None:
                self.status_var.set('正在停止当前任务…')
                self._stop_process_tree(proc)
            else:
                self.status_var.set('正在结束当前任务…')
        else:
            self._launch_next()

    def _poll(self):
        if self._closing:
            return
        try:
            while True:
                event = self.queue.get_nowait()
                kind = event[0]
                if kind == 'done':
                    _, token, value = event
                    if token != self.active_token:
                        continue
                else:
                    _, value = event
                if kind == 'line':
                    self._append(value)
                    match = re.search(r'失败，中间目录保留在：(.+)', value)
                    if match:
                        self.retained_dir = Path(match.group(1).strip())
                    match = re.search(r'(?:完成|解包完成|重新打包完成|重打包完成)[：:]\s*(.+?)\s*$', value)
                    if match:
                        self._current_out = match.group(1)
                elif kind == 'progress':
                    self.progress['value'] = value
                else:
                    self.proc = None
                    self.progress.stop()
                    if self._cancel_requested:
                        self._append('已取消当前任务，剩余队列已清空。\n')
                        self._launch_next()
                        continue
                    out = self._current_out or self._out_hint
                    if value == 0:
                        if out is not None and Path(out).is_dir() and not self._dry_run:
                            self.output_dir = Path(out)
                            self.open_btn.configure(state='normal')
                            self.status_var.set(f'完成：{self.output_dir}')
                        else:
                            self.status_var.set(f'检测完成：{self.current_root}')
                    else:
                        root = self.current_root
                        if root is not None:
                            self._failures.append((root, value))
                        label = str(root) if root is not None else '(未知目录)'
                        if value == EXIT_CRUNCH_LOSS:
                            self.status_var.set(
                                f'已拒绝：当前包为 Crunch（有损），改回无 Crunch 无法恢复原画质（退出码 8）：{label}')
                            self._append('该包当前为 Crunch（有损）。切回无 Crunch 不会恢复原始贴图，'
                                         '核心拒绝自动执行；如确需处理请先单独解包原包再决定。\n')
                        else:
                            self.status_var.set(f'处理失败，退出码 {value}：{label}')
                        if self.retained_dir and self.retained_dir.is_dir():
                            self.output_dir = self.retained_dir
                            self.open_btn.configure(state='normal')
                    self._launch_next()
        except queue.Empty:
            pass
        if not self._closing:
            self.after(100, self._poll)

    def _on_close(self):
        if self._closing:
            return
        if self.busy and self.proc is not None and self.proc.poll() is None:
            if not messagebox.askyesno('正在处理', '关闭窗口会停止当前任务并清空队列。\n\n确定退出？', parent=self):
                return
            self._cancel()
            try:
                self.proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, AttributeError):
                try:
                    self.proc.kill()
                    self.proc.wait()
                except (OSError, AttributeError):
                    pass
        self._closing = True
        self.destroy()

    def _open_output(self):
        if self.output_dir and self.output_dir.is_dir():
            try:
                os.startfile(str(self.output_dir))
            except Exception as exc:
                messagebox.showerror('无法打开目录', str(exc), parent=self)


def _attach_worker_streams():
    """Restore inherited redirected pipes; windowed PyInstaller sets streams to None."""
    if os.name != 'nt':
        return
    import ctypes
    import msvcrt
    for name, std_handle in (('stdout', -11), ('stderr', -12)):
        if getattr(sys, name, None) is not None:
            continue
        handle = ctypes.windll.kernel32.GetStdHandle(std_handle)
        if handle in (0, -1, ctypes.c_void_p(-1).value):
            continue
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_TEXT)
            setattr(sys, name, os.fdopen(fd, 'w', encoding='utf-8', errors='replace', buffering=1))
        except OSError:
            pass


def _run_worker(argv):
    """Dispatch packer CLI inside a frozen GUI executable subprocess."""
    _attach_worker_streams()
    import pack
    old_argv = sys.argv
    try:
        sys.argv = [str(PACKER), *argv]
        return pack.main()
    finally:
        sys.argv = old_argv


if __name__ == '__main__':
    if FROZEN and '--worker' in sys.argv[1:]:
        worker_args = sys.argv[sys.argv.index('--worker') + 1:]
        raise SystemExit(_run_worker(worker_args))
    if not FROZEN and not PACKER.is_file():
        messagebox.showerror('缺少文件', f'找不到打包核心：{PACKER}')
        raise SystemExit(2)
    App().mainloop()