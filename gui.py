#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows GUI for unityfs-container. Paths are passed as argv entries, never shell text."""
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
        self.title('Unity 容器打包器')
        self.geometry('820x590')
        self.minsize(680, 500)
        self.root_var = tk.StringVar()
        self.mode_var = tk.StringVar(value=next(iter(MODES)))
        self.status_var = tk.StringVar(value='选择 Unity 游戏目录，或将目录拖到下方区域。')
        self.queue = queue.Queue()
        self.proc = None
        self.output_dir = None
        self.retained_dir = None
        self._build()
        self.protocol('WM_DELETE_WINDOW', self._on_close)
        self.after(100, self._poll)

    def _build(self):
        outer = ttk.Frame(self, padding=18)
        outer.pack(fill='both', expand=True)
        ttk.Label(outer, text='Unity 容器打包器', font=('Segoe UI', 17, 'bold')).pack(anchor='w')
        ttk.Label(outer, text='数据无价，压缩有风险，请自行做好备份。源目录只读，结果写入旁边的新目录。',
                  foreground='#9b342b').pack(anchor='w', pady=(4, 16))

        row = ttk.Frame(outer)
        row.pack(fill='x')
        ttk.Label(row, text='游戏目录').pack(side='left')
        self.path_entry = ttk.Entry(row, textvariable=self.root_var)
        self.path_entry.pack(side='left', fill='x', expand=True, padx=8)
        ttk.Button(row, text='浏览…', command=self._browse).pack(side='left')

        self.drop = tk.Label(outer, text='将游戏目录拖放到此处', relief='groove', bd=1,
                             height=3, background='#f4f6f7', foreground='#3f5966')
        self.drop.pack(fill='x', pady=(12, 14))
        if HAS_DND:
            self.drop.drop_target_register(DND_FILES)
            self.drop.dnd_bind('<<Drop>>', self._drop)
        else:
            self.drop.configure(text='目录拖放扩展未加载；请使用“浏览…”选择目录。')

        mode_row = ttk.Frame(outer)
        mode_row.pack(fill='x', pady=(0, 12))
        ttk.Label(mode_row, text='模式').pack(side='left')
        self.mode_box = ttk.Combobox(mode_row, textvariable=self.mode_var,
                                     values=list(MODES), state='readonly', width=42)
        self.mode_box.pack(side='left', padx=8)
        ttk.Label(mode_row, text='Crunch 会增加运行时功耗、发热且可能卡顿。',
                  foreground='#9b342b').pack(side='left', padx=8)

        action = ttk.Frame(outer)
        action.pack(fill='x', pady=(0, 10))
        self.start_btn = ttk.Button(action, text='开始打包', command=self._start)
        self.start_btn.pack(side='left')
        self.open_btn = ttk.Button(action, text='打开输出目录', command=self._open_output, state='disabled')
        self.open_btn.pack(side='left', padx=8)
        self.progress = ttk.Progressbar(action, mode='determinate', maximum=100, length=190)
        self.progress.pack(side='right', fill='x', expand=True, padx=(12, 0))

        ttk.Label(outer, textvariable=self.status_var).pack(anchor='w', pady=(0, 6))
        log_frame = ttk.Frame(outer)
        log_frame.pack(fill='both', expand=True)
        self.log = tk.Text(log_frame, wrap='none', height=14, state='disabled', font=('Consolas', 9))
        yscroll = ttk.Scrollbar(log_frame, orient='vertical', command=self.log.yview)
        self.log.configure(yscrollcommand=yscroll.set)
        self.log.pack(side='left', fill='both', expand=True)
        yscroll.pack(side='right', fill='y')

    def _browse(self):
        chosen = filedialog.askdirectory(title='选择 Unity 游戏目录', mustexist=True)
        if chosen:
            self.root_var.set(chosen)

    def _drop(self, event):
        try:
            paths = self.tk.splitlist(event.data)
            if paths:
                path = Path(paths[0])
                if path.is_file():
                    path = path.parent
                self.root_var.set(str(path))
        except Exception as exc:
            messagebox.showerror('拖放失败', str(exc), parent=self)

    def _append(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text)
        self.log.see('end')
        self.log.configure(state='disabled')

    def _start(self):
        if getattr(self, 'busy', False):
            return
        raw_root = self.root_var.get()
        root = Path(raw_root) if raw_root else Path()
        if not raw_root or not root.is_dir():
            messagebox.showerror('目录无效', '请选择现存的 Unity 游戏目录。', parent=self)
            return
        flags, suffix = MODES[self.mode_var.get()]
        if '--crunch' in flags and not messagebox.askyesno(
                'Crunch 风险确认', 'Crunch 为有损纹理编码，会增加游戏运行时 CPU 功耗、发热和加载卡顿。\n\n仍要继续吗？',
                parent=self):
            return
        self.output_dir = root.with_name(root.name + suffix) if suffix else None
        self._dry_run = '--dry-run' in flags
        self._active_mode = self.mode_var.get()
        if self.output_dir and self.output_dir.exists():
            messagebox.showerror('输出目录已存在', f'为避免覆盖，打包器拒绝写入：\n{self.output_dir}', parent=self)
            return
        cmd = [sys.executable, str(PACKER), '--root', str(root), *flags, '--yes']
        self._append('\n> ' + subprocess.list2cmdline(cmd) + '\n')
        self.status_var.set('运行中…源目录不会被修改。')
        self.busy = True
        self.start_btn.configure(state='disabled')
        self.mode_box.configure(state='disabled')
        self.open_btn.configure(state='disabled')
        self.progress['value'] = 0
        try:
            self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True,
                                         encoding='utf-8', errors='replace',
                                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except Exception as exc:
            self.busy = False
            self.start_btn.configure(state='normal')
            self.mode_box.configure(state='readonly')
            self.status_var.set('无法启动打包器。')
            self._append(f'启动失败：{exc}\n')
            return
        self.retained_dir = None
        threading.Thread(target=self._run, args=(self.proc,), daemon=True).start()

    def _run(self, proc):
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
        self.queue.put(('done', code))

    def _poll(self):
        if self._closing:
            return
        try:
            while True:
                kind, value = self.queue.get_nowait()
                if kind == 'line':
                    self._append(value)
                    match = re.search(r'失败，中间目录保留在：(.+)', value)
                    if match:
                        self.retained_dir = Path(match.group(1).strip())
                elif kind == 'progress':
                    self.progress['value'] = value
                else:
                    self.proc = None
                    self.busy = False
                    self.mode_var.set(self._active_mode)
                    self.progress.stop()
                    self.start_btn.configure(state='normal')
                    self.mode_box.configure(state='readonly')
                    if value == 0:
                        if self.output_dir and self.output_dir.is_dir() and not self._dry_run:
                            self.open_btn.configure(state='normal')
                            self.status_var.set(f'打包完成：{self.output_dir}')
                        else:
                            self.status_var.set('检测完成。')
                    else:
                        self.status_var.set(f'处理失败，退出码 {value}；请查看日志。')
                        if self.retained_dir and self.retained_dir.is_dir():
                            self.output_dir = self.retained_dir
                            self.open_btn.configure(state='normal')
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _on_close(self):
        if self._closing:
            return
        proc = self.proc
        if getattr(self, 'busy', False) and proc is not None and proc.poll() is None:
            if not messagebox.askyesno('正在打包', '关闭窗口会停止打包，且可能留下 .building- 中间目录。\n\n确定停止并退出？', parent=self):
                return
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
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
