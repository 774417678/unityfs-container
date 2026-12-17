# 直接使用发布包（推荐）

项目署名：cinene

到 [Releases](../../releases) 下载最新的 `unityfs-container-portable-v*.zip`，解压后得到：

```
unityfs-container-portable/
├─ GUI.bat / gui.py      ← 推荐：双击启动 GUI
├─ Pack.bat / pack.py    ← 命令行入口与打包核心
├─ README.md
├─ LICENSE / THIRD_PARTY_NOTICES.md / licenses/
├─ crunch/crunch_x64.exe     ← 可选 Crunch 模式的编码器（Zlib 协议）
└─ python/                   ← 便携 CPython 3.12 + Tk/Tcl + Python 依赖
```

**不需要安装 Python，也不需要联网。** `GUI.bat` 优先使用同目录的便携解释器。便携环境含 `tkinterdnd2`，支持资源管理器拖放；自备 Python 若未安装该扩展，仍可通过“浏览…”选择目录。

把整个工具文件夹放在任意可写位置后，双击 `GUI.bat`。GUI 可一次拖入多个目录，向下递归探查最多 8 层并按顺序加入游戏队列；打包过程中可点击“取消当前并清空队列”终止当前子进程。也可点“浏览…”选择目录。命令行示例：`Pack.bat --root "D:\Games\My Game" --dry-run`。在 CMD 中手工传参时，路径必须自行加双引号；不要把以反斜杠结尾的路径直接写成 `"D:\Games\"`，可去掉末尾反斜杠或改用 `/`。

已打包目录也可处理：`Pack.bat --unpack --root "游戏目录_容器版" --yes` 会将资源拆到旁边的“游戏目录_拆包版”，不会修改源包；GUI 的“仅解包选中”按钮执行相同操作。选择不同压缩模式重打包时，GUI/命令行会先要求确认，源包保持不变，新包写到旁边；Crunch 是有损编码，切回无 Crunch 会被拒绝，因为无法恢复原始贴图画质。

---

# 从源码运行（开发者）

需要 Python 3.9+ 并安装依赖：

```powershell
py -3 -m pip install "UnityPy==1.25.3" "lz4==4.4.5" "numpy==2.3.5" "Pillow==12.0.0" "texture2ddecoder==1.0.6" "tkinterdnd2==0.4.2"
```

Addressables 回封在 GUI 中使用“Addressables Bundle 回封…”。使用本源码并自行管理 Python 时，该模式额外要求 **Python 3.12+**；在运行 GUI/CLI 的同一个解释器安装解析器（传统容器操作不需要它）：

```powershell
py -3.12 -m pip install "addressablestools==1.1.1"
```

Python 需带 Tcl/Tk 支持。若不安装 `tkinterdnd2`，GUI 的浏览选择仍可用，但资源管理器拖放不可用。

国内网络建议加镜像：

```powershell
py -3 -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple `
  "UnityPy==1.25.3" "lz4==4.4.5" "numpy==2.3.5" "Pillow==12.0.0" "texture2ddecoder==1.0.6" "tkinterdnd2==0.4.2"
```

Crunch 模式另需 `crunch_x64.exe`，放到 `crunch/` 或同目录，或用 `--crunch-exe` 指定。
来源：<https://github.com/Unity-Technologies/crunch>（`unity` 分支，Zlib 协议），
校验值 `SHA-256 8ae949bfc3e3e4a1717dca8845ce8ed480638de68cbf1d7cbe912e99e35ce06f`。

`tools/build_portable.py` 用于重新生成发布包（下载便携 CPython + 装依赖 + 打包 zip）。
