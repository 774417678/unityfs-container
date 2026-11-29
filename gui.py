#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows GUI for unityfs-container: recursive discovery and sequential batch packing."""
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

HERE = Path(__file__).resolve().parent
PACKER = HERE / 'pack.py'
MODES = {
    'LZ4HC 容器（无损，推荐）': ([], '_容器版'),
    'LZMA 容器（无损，解码较慢）': (['--lzma'], '_容器LZMA版'),
    'LZ4HC + Crunch（有损、功耗上升）': (['--crunch'], '_容器Crunch版'),
    'LZMA + Crunch（有损、功耗最高）': (['--lzma', '--crunch'], '_容器LZMACrunch版'),
    '只检测并预估（不写文件）': (['--dry-run'], None),
}
MAX_DISCOVERY_DEPTH = 8
ARTIFACT_SUFFIXES = tuple(s.casefold() for _, s in MODES.values() if s)


def _is_artifact_dir(path):
    name = Path(path).name.casefold()
    return ('.building-' in name or '.publishing-' in name
            or any(name.endswith(suffix.casefold()) for suffix in ARTIFACT_SUFFIXES))

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    RootBase = TkinterDnD.Tk
    HAS_DND = True
except Exception:
    DND_FILES = None
    RootBase = tk.Tk
    HAS_DND = False


def _is_game_root(path):
    """Match the same Windows Unity signature used by pack.py, without loading UnityPy."""
    path = Path(path)
    if not path.is_dir() or _is_artifact_dir(path):
        return False
    data_dirs = sorted(p for p in path.iterdir() if p.is_dir() and p.name.endswith('_Data'))
    has_exe = any(p.is_file() and p.suffix.lower() == '.exe'
                  and p.name.lower() != 'unitycrashhandler64.exe' for p in path.iterdir())
    for data in data_dirs:
        if has_exe and ((data / 'globalgamemanagers').is_file() or (data / 'data.unity3d').is_file()):
            return True
    return (path / 'data.unity3d').is_file()


def discover_game_roots(path, max_depth=MAX_DISCOVERY_DEPTH):
    """Return Unity roots at or below *path*, deepest candidates included once."""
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
        if _is_game_root(current):
            found.append(current)
            continue
        if depth >= max_depth:
            continue
        try:
            children = sorted((p for p in current.iterdir()
                               if p.is_dir() and not p.is_symlink() and not _is_artifact_dir(p)),
                              key=lambda p: p.name.casefold(), reverse=True)
        except OSError:
            continue
        stack.extend((child, depth + 1) for child in children)
    return sorted(found, key=lambda p: str(p).casefold())


class App(RootBase):
    def __init__(self):
        super().__init__()
        self.busy = False
        self._closing = False
        self._cancel_requested = False
        self.jobs = []
        self.current_root = None
        self.proc = None
        self.active_token = 0
        self.output_dir = None
        self.retained_dir = None
        self.queue = queue.Queue()
        self.title('Unity 容器打包器')
        self.geometry('900x680')
        self.minsize(760, 560)
        self.mode_var = tk.StringVar(value=next(iter(MODES)))
        self.status_var = tk.StringVar(value='拖入一个或多个目录；会递归探查下层游戏目录。')
        self._build()
        self.protocol('WM_DELETE_WINDOW', self._on_close)
        self.after(100, self._poll)

    def _build(self):
        outer = ttk.Frame(self, padding=18)
        outer.pack(fill='both', expand=True)
        ttk.Label(outer, text='Unity 容器打包器', font=('Segoe UI', 17, 'bold')).pack(anchor='w')
        ttk.Label(outer, text='数据无价，压缩有风险，请自行做好备份。源目录只读，结果写入旁边的新目录。',
                  foreground='#9b342b').pack(anchor='w', pady=(4, 12))

        row = ttk.Frame(outer)
        row.pack(fill='x')
        ttk.Label(row, text='添加目录').pack(side='left')
        self.path_entry = ttk.Entry(row)
        self.path_entry.pack(side='left', fill='x', expand=True, padx=8)
        ttk.Button(row, text='浏览…', command=self._browse).pack(side='left')
        ttk.Button(row, text='探查并加入', command=self._add_entry).pack(side='left', padx=(8, 0))

        self.drop = tk.Label(outer, text='将一个或多个目录拖放到此处；会递归寻找下层 Unity 游戏',
                             relief='groove', bd=1, height=3, background='#f4f6f7', foreground='#3f5966')
        self.drop.pack(fill='x', pady=(10, 8))
        if HAS_DND:
            self.drop.drop_target_register(DND_FILES)
            self.drop.dnd_bind('<<Drop>>', self._drop)
        else:
            self.drop.configure(text='目录拖放扩展未加载；请使用“浏览…”选择目录。')

        queue_row = ttk.Frame(outer)
        queue_row.pack(fill='both', expand=True, pady=(0, 10))
        ttk.Label(queue_row, text='待处理游戏队列').pack(anchor='w')
        list_frame = ttk.Frame(queue_row)
        list_frame.pack(fill='both', expand=True, pady=(4, 0))
        self.job_list = tk.Listbox(list_frame, selectmode='extended', height=7, activestyle='dotbox')
        list_scroll = ttk.Scrollbar(list_frame, orient='vertical', command=self.job_list.yview)
        self.job_list.configure(yscrollcommand=list_scroll.set)
        self.job_list.pack(side='left', fill='both', expand=True)
        list_scroll.pack(side='right', fill='y')
        queue_actions = ttk.Frame(queue_row)
        queue_actions.pack(fill='x', pady=(5, 0))
        ttk.Button(queue_actions, text='移除选中', command=self._remove_selected).pack(side='left')
        ttk.Button(queue_actions, text='清空队列', command=self._clear_jobs).pack(side='left', padx=8)

        mode_row = ttk.Frame(outer)
        mode_row.pack(fill='x', pady=(0, 10))
        ttk.Label(mode_row, text='模式').pack(side='left')
        self.mode_box = ttk.Combobox(mode_row, textvariable=self.mode_var,
                                     values=list(MODES), state='readonly', width=42)
        self.mode_box.pack(side='left', padx=8)
        ttk.Label(mode_row, text='Crunch 会增加运行时功耗、发热且可能卡顿。',
                  foreground='#9b342b').pack(side='left', padx=8)

        action = ttk.Frame(outer)
        action.pack(fill='x', pady=(0, 10))
        self.start_btn = ttk.Button(action, text='开始依次打包', command=self._start)
        self.start_btn.pack(side='left')
        self.cancel_btn = ttk.Button(action, text='取消当前并清空队列', command=self._cancel, state='disabled')
        self.cancel_btn.pack(side='left', padx=8)
        self.open_btn = ttk.Button(action, text='打开最后输出目录', command=self._open_output, state='disabled')
        self.open_btn.pack(side='left')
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
        chosen = filedialog.askdirectory(title='选择目录（会递归探查下层游戏）', mustexist=True)
        if chosen:
            self._add_paths([Path(chosen)])

    def _add_entry(self):
        raw = self.path_entry.get().strip().strip('"')
        if raw:
            self._add_paths([Path(raw)])

    def _drop(self, event):
        try:
            self._add_paths([Path(p) for p in self.tk.splitlist(event.data)])
        except Exception as exc:
            messagebox.showerror('拖放失败', str(exc), parent=self)

    def _add_paths(self, paths):
        added = []
        already = {str(p).casefold() for p in self.jobs}
        if self.current_root:
            already.add(str(self.current_root).casefold())
        for path in paths:
            for root in discover_game_roots(path):
                key = str(root).casefold()
                if key not in already:
                    self.jobs.append(root)
                    already.add(key)
                    added.append(root)
        self._refresh_jobs()
        if added:
            self.status_var.set(f'已加入 {len(added)} 个游戏，队列共 {len(self.jobs)} 个。')
        else:
            self.status_var.set('未发现新的 Unity 游戏目录。')

    def _refresh_jobs(self):
        self.job_list.delete(0, 'end')
        for root in self.jobs:
            self.job_list.insert('end', str(root))

    def _remove_selected(self):
        if self.busy:
            return
        selected = set(self.job_list.curselection())
        self.jobs = [root for i, root in enumerate(self.jobs) if i not in selected]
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

    def _start(self):
        if self.busy:
            return
        if not self.jobs:
            self._add_entry()
        if not self.jobs:
            messagebox.showerror('没有游戏', '请拖入目录，或选择一个可探查到 Unity 游戏的目录。', parent=self)
            return
        flags, _ = MODES[self.mode_var.get()]
        if '--crunch' in flags and not messagebox.askyesno(
                'Crunch 风险确认', 'Crunch 为有损纹理编码，会增加游戏运行时 CPU 功耗、发热和加载卡顿。\n\n仍要继续吗？',
                parent=self):
            return
        self._active_flags = flags
        self._active_mode = self.mode_var.get()
        self._cancel_requested = False
        self.busy = True
        self.start_btn.configure(state='disabled')
        self.cancel_btn.configure(state='normal')
        self.mode_box.configure(state='disabled')
        self.open_btn.configure(state='disabled')
        self._launch_next()

    def _launch_next(self):
        if self._cancel_requested or not self.jobs:
            self.busy = False
            self.current_root = None
            self.proc = None
            self.start_btn.configure(state='normal')
            self.cancel_btn.configure(state='disabled')
            self.mode_box.configure(state='readonly')
            self._refresh_jobs()
            self.status_var.set('已取消队列。' if self._cancel_requested else '全部任务完成。')
            return
        root = self.jobs.pop(0)
        self.current_root = root
        self._refresh_jobs()
        flags = self._active_flags
        _, suffix = MODES[self._active_mode]
        self.output_dir = root.with_name(root.name + suffix) if suffix else None
        self._dry_run = '--dry-run' in flags
        self.retained_dir = None
        if self.output_dir and self.output_dir.exists():
            self._append(f'跳过（输出目录已存在）：{self.output_dir}\n')
            self.active_token += 1
            self.queue.put(('done', self.active_token, 5))
            return
        cmd = [sys.executable, str(PACKER), '--root', str(root), *flags, '--yes']
        self.active_token += 1
        token = self.active_token
        self._append(f'\n[{root}]\n> {subprocess.list2cmdline(cmd)}\n')
        self.status_var.set(f'运行中：{root}（剩余 {len(self.jobs)} 个）')
        self.progress['value'] = 0
        try:
            self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except Exception as exc:
            self._append(f'启动失败：{exc}\n')
            self.queue.put(('done', token, 1))
            return
        threading.Thread(target=self._run, args=(self.proc, token), daemon=True).start()

    def _run(self, proc, token):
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
        self.jobs.clear()
        proc = self.proc
        if proc is not None:
            if proc.poll() is None and hasattr(proc, 'pid'):
                self.status_var.set('正在停止当前任务…')
                self._stop_process_tree(proc)
            elif proc.poll() is None:
                self.status_var.set('正在停止当前任务…')
                try:
                    proc.terminate()
                except OSError:
                    pass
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
                elif kind == 'progress':
                    self.progress['value'] = value
                else:
                    self.proc = None
                    self.progress.stop()
                    if self._cancel_requested:
                        self._append('已取消当前任务，剩余队列已清空。\n')
                        self._launch_next()
                    else:
                        if value == 0:
                            if self.output_dir and self.output_dir.is_dir() and not self._dry_run:
                                self.open_btn.configure(state='normal')
                                self.status_var.set(f'完成：{self.output_dir}')
                            else:
                                self.status_var.set(f'检测完成：{self.current_root}')
                        else:
                            self.status_var.set(f'处理失败，退出码 {value}：{self.current_root}')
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
            if not messagebox.askyesno('正在打包', '关闭窗口会停止当前任务并清空队列。\n\n确定退出？', parent=self):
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


if __name__ == '__main__':
    if not PACKER.is_file():
        messagebox.showerror('缺少文件', f'找不到打包核心：{PACKER}')
        raise SystemExit(2)
    App().mainloop()
