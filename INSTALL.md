# 直接使用发布包（推荐）

到 [Releases](../../releases) 下载 `unityfs-container-portable-v1.0.0.zip`，解压后得到：

```
unityfs-container-portable/
├─ Pack.bat              ← 双击这个
├─ pack.py
├─ README.md
├─ LICENSE / THIRD_PARTY_NOTICES.md / licenses/
├─ crunch/crunch_x64.exe     ← 可选 Crunch 模式的编码器（Zlib 协议）
└─ python/                   ← 便携 CPython 3.12 + 依赖，无需另装
```

**不需要安装 Python，也不需要联网。** `Pack.bat` 会优先使用同目录的 `python\python.exe`。

把这个文件夹（或只把 `Pack.bat`）放进游戏根目录后双击；也可以放外面用
`Pack.bat --root <游戏目录>`。

---

# 从源码运行（开发者）

需要 Python 3.9+ 并安装依赖：

```powershell
py -3 -m pip install "UnityPy==1.25.3" "lz4==4.4.5" "numpy==2.3.5" "Pillow==12.0.0" "texture2ddecoder==1.0.6"
```

国内网络建议加镜像：

```powershell
py -3 -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple `
  "UnityPy==1.25.3" "lz4==4.4.5" "numpy==2.3.5" "Pillow==12.0.0" "texture2ddecoder==1.0.6"
```

Crunch 模式另需 `crunch_x64.exe`，放到 `crunch/` 或同目录，或用 `--crunch-exe` 指定。
来源：<https://github.com/Unity-Technologies/crunch>（`unity` 分支，Zlib 协议），
校验值 `SHA-256 8ae949bfc3e3e4a1717dca8845ce8ed480638de68cbf1d7cbe912e99e35ce06f`。

`tools/build_portable.py` 用于重新生成发布包（下载便携 CPython + 装依赖 + 打包 zip）。
