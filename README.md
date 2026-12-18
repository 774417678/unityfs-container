# Unity 容器打包器（unityfs-container）

项目署名：cinene

把 Unity 桌面构建里散装的 `_Data` 资源重新装回 `data.unity3d`，用 LZ4HC 或 LZMA 分块压缩。
可选 Crunch 纹理重编码进一步缩小体积。**只读源目录，输出到旁边的新目录**，绝不原地修改。

- 不需要 Unity 源码、不需要编辑器，直接对已发布的游戏生效
- 容器压缩是**无损**的：包内节点解压后与原文件逐字节一致
- 自带进度条、自动识别游戏目录、写入前强制校验

## 下载即用

见 [INSTALL.md](INSTALL.md)。发布包内含便携 Python 环境，**无需安装任何东西**。

```
双击 GUI.bat  →  选择或拖入目录  →  选模式并开始  →  点“打开输出目录”验收
```

> ## 数据无价，压缩有风险，请自行做好备份
> 工具本身不做破坏性操作，但任何第三方处理都可能触发意外。
> 动手前请自行复制一份原始游戏目录。

## 整游戏一并打包 Bundle

拖入游戏目录，勾选 **一并打包 Bundle**，选好压缩模式后照常开始。命令行用 `Pack.bat --root <游戏目录> --with-bundles --yes`，可加 `--lzma`。不勾选时保留原来的整游戏流程。单独拖入 Bundle、aa 或平台目录仍打开单独回封窗口。

- 游戏和数据目录下的 `.bundle` 一起输出到新目录；本工具的旧容器先自动拆开再重打，同模式也会处理。已有输出不会覆盖。原生 UnityFS v7/v8 主容器按块无损重压缩，保留原有纹理编码；不能用它做新的 Crunch 编码。
- Bundle 跟随 LZ4HC / LZMA，不做 Crunch。重读验证解压流和 CRC；本地二进制目录同步包大小，若有配套 `catalog.hash` 则利用无损重压缩 CRC 不变的性质，保留原目录和哈希。无法验证的 Addressables 包、CRC 不符或格式不支持的包原样保留，并在日志说明。

## 本地 Addressables Bundle 回封

在 GUI 点击 **单独回封 Bundle…**，可直接拖入修改后的文件，或扫描目录后勾选。若未能自动识别原包，选择原游戏或原始 `aa`。以下为命令行目录模式：选择含原始 `catalog.bin` 的 `StreamingAssets/aa`、待回封目录、以及输入以外一个尚不存在的新输出目录。待回封目录只放本批 `.bundle`，路径和文件名必须与原 `aa` 一致（例如 `StandaloneWindows64/example.bundle`）。只做无损重压缩时，复制原包到待回封目录即可；要替换资源，则输入已修改好内容的完整包。

```powershell
.\Pack.bat bundle --aa original-aa --changes changes --out output-aa --codec lz4hc
```

`lz4hc`（默认）和 `lzma` 重新压缩；`keep` 保留输入包字节，仅配套更新 catalog。默认更新 CRC 和 BundleSize；`--crc-only` 保留原大小字段。工具在写出前核对原始 CRC，按完整解压数据流计算新 CRC，重新解压复核，并输出同批 bundle、`catalog.bin` 及 `report.json`。**只组合使用同一批输出的 catalog 和包**；这是覆盖树，不是完整的 `aa`。请先在游戏副本测试。

支持 UnityFS v7/v8、二进制 catalog v2、启用非零 CRC 的本地 AssetBundleProvider；不处理远程缓存、签名、缺失的场景依赖或 JSON catalog。纯重压缩不改变解压数据和 CRC。详见 [依赖安装](INSTALL.md)。

## 已知效果（实测）

| 游戏 | 原始松散 `_Data` | LZ4HC 容器 | 说明 |
|---|---:|---:|---|
| 某 Unity 2021.1 构建 | 1.56 GiB | 635 MiB | −60.2% |
| 同名构建（LZMA） | 1.56 GiB | **536 MiB** | 再 −15.6% |
| 某 Unity 构建（另一款） | 3.53 GiB | 1.10 GiB | −68.7%，已实测可启动 |
| 同款（Crunch 限额试跑） | 6.12 GiB | 2.08 GiB | −66.1% |

---

## 1. 五种模式（含只检测）

| 编号 | 模式 | 命令 | 是否改画质 | 体积 | 运行时开销 |
|---|---|---|---|---|---|
| **1** | LZ4HC 容器（默认） | `Pack.bat 1` | **不改**，逐字节一致 | 明显变小 | 解压快 |
| **2** | LZMA 容器 | `Pack.bat 2` | **不改**，逐字节一致 | 再小 ~16% | 解码吃 CPU，加载更慢 |
| **3** | LZ4HC + Crunch | `Pack.bat 3` | 有损 | 更小 | **CPU 转码，功耗上升** |
| **4** | LZMA + Crunch | `Pack.bat 4` | 有损 | 最小 | 两者叠加，最慢最耗电 |
| **5** | 只检测 | `Pack.bat 5` | — | — | 不写任何文件 |

推荐双击 `GUI.bat` 打开图形界面。可以一次拖入多个目录，GUI 会向下递归探查最多 8 层，自动识别其中的 Unity 游戏并加入队列，然后按顺序打包；“取消当前并清空队列”会终止当前子进程并跳过剩余任务。完成后可直接打开最后一个输出目录。命令行仍可用 `Pack.bat`；目录参数必须手动加双引号，例如 `Pack.bat --root "D:\\Games\\My Game" --dry-run`。路径内空格、括号、& 和中文由 Python 路径 API 处理；CMD 会先解释未引用的 `&`，且 Windows 命令行中以反斜杠结尾的引号路径可能吞掉结束引号，因此请去掉末尾反斜杠或使用 `/`。

### 实测数据（Unity 2021.1，1.56 GiB 松散资源构建）

| 模式 | 输出体积 | 相对上一步 |
|---|---:|---:|
| 原始松散 `_Data` | 1.56 GiB | — |
| 1 · LZ4HC 容器 | 635 MiB | −60.2% |
| 2 · LZMA 容器 | **536 MiB** | 再 −15.6% |

LZMA 的代价实测很明显：同一台机器上 LZ4HC 版 **14 秒**出标题画面，LZMA 版 **14 秒仍是白屏、
30 秒才正常显示**。换到模拟器/手机上这个差距会更大，**先用 5 号只检测体积，再决定要不要用 2**。
块参数：LZ4HC 用 128 KiB，LZMA 用 4 MiB（块越大比例越好，但单块解码延迟也越高）。

### 严肃声明：Crunch 会提高游戏功耗

Crunch（`DXT1Crunched=28` / `DXT5Crunched=29`）把纹理存成 CRN，**游戏运行时必须由 CPU
实时转码回 DXT 才能交给显卡**。后果：

- 游戏功耗与发热上升，笔记本/模拟器更容易降频；
- 首次加载、切场景、打开图鉴时更容易卡顿；
- 画质有损，不同设备解码结果也未必完全一致。

除非明确需要更小体积，**优先用默认的容器压缩**。Crunch 必须在目标机器上先跑通再批量。

---

## 2. 用法

```
双击 Pack.bat                    # 在游戏根目录（或它的任意子目录）里双击
Pack.bat --dry-run               # 只检测并预估，不写任何文件
Pack.bat --crunch                # 追加 Crunch 纹理重编码（有损、功耗上升）
Pack.bat --unpack --root "游戏目录_容器版" --yes  # 解包到旁边的“游戏目录_拆包版”
Pack.bat --repack --lzma --root "游戏目录_容器版" --yes  # 确认后以新容器模式重打包
```

命令行脚本会**从当前目录逐级向上找 6 层**，识别 `*_Data` + 同名 exe 的 Unity 构建；GUI 额外支持从所选目录向下递归探查最多 8 层，适合 `a\\游戏文件` 这类嵌套结构。命令行找不到就用 `--root` 指定；在多游戏目录里请显式指定，避免认错。

常用参数：

| 参数 | 说明 |
|---|---|
| `--root <目录>` | 指定游戏根目录，跳过自动探测 |
| `--dry-run` | 只打印检测结果与体积预估 |
| `--crunch` | 启用 Crunch（有损） |
| `--quality <1-255>` | Crunch 质量，默认 255（最高） |
| `--threads <n>` | Crunch 并行数，默认 6 |
| `--limit <n>` | 只处理前 n 张纹理，**换游戏时先用它试跑** |
| `--crunch-exe <路径>` | 指定 `crunch_x64.exe` |
| `--scratch <目录>` | Crunch 临时目录（见 §6 的杀毒拦截） |
| `--loose` | 只写松散文件、不打包，用于排查 |
| `--yes` | 跳过确认（自动化用） |
| `--unpack` | 将本工具生成的容器拆到旁边的 `<游戏目录>_拆包版`，源包保持不变 |
| `--repack` | 从已打包目录拆出节点并按新模式生成旁边的新包；模式不同需确认，目标已有则拒绝 |

输出目录固定为 `<游戏目录>_容器版` / `<游戏目录>_容器Crunch版`，**已存在则拒绝执行**。已打包目录重打包不会覆盖源包：源包保持不变，新包写入旁边独立目录；从 Crunch 有损包切回无 Crunch 会被拒绝，因为无法恢复原始贴图画质。

GUI 支持手动浏览选择、运行日志和进度百分比解析，并在成功后打开输出目录；便携包包含 `tkinterdnd2` 时也支持拖放目录。缺少可选拖放扩展时仍可正常使用浏览选择。

### 进度显示

命令行在打包、校验、复制、Crunch 编码阶段显示按**已处理字节数**计算的进度，
包括当前文件、速度与 ETA：

```
[###############-----------]  62.4%  1.86 GiB/2.98 GiB    153.1 MiB/s  ETA 00:07  sharedassets16.assets.resS
```

在控制台里是同一行原地刷新（`\r`）；输出被重定向到文件时自动降级成每 10% 一行，
不会刷满日志。

### 解释器与目录位置

GUI 读取命令行输出中的百分比并更新进度条；速度、ETA 和阶段信息仍显示在运行日志中。

`Pack.bat` 会依次探测 `E:\application\anaconda\python.exe`、`py -3`、`python`、`python3`，
**选第一个真正装了 `UnityPy lz4 numpy PIL` 的那个**，不会瞎用系统里缺依赖的 Python。
若全都缺依赖，会直接给出安装命令。

把工具目录放进游戏里也可以：`unityfs-container/`、`__pycache__/` 已被列入排除项，
**不会**被复制进成品目录。不想污染游戏目录就把工具放外面，用 `Pack.bat --root <游戏目录>` 指定。

---

## 3. 打包思路（实现要点）

1. **分类**：遍历 `_Data` 根目录，把文件分成
   - 序列化文件（`globalgamemanagers`、`*.assets`、`level*`、`Resources/*`）→ 节点 flags `4`
   - 资源流 `.resS` → 节点 flags `0`
   - `.resource`（FSB5 音频）、`Managed/*.dll`、`StreamingAssets/**`、配置文件 → **不进包**，原样复制
2. **不改任何引用**：Unity 的序列化引用写的是裸文件名（`sharedassets0.assets.resS`），
   播放器把 `data.unity3d` 挂载进 `_Data` 后按名解析。所以节点名必须**保持原名、原大小写、用 `/` 分隔**。
3. **按引擎版本写 UnityFS**：头 `UnityFS\0` + 格式版本 + `5.x.x` + 引擎版本（从 `globalgamemanagers`
   自动读取）；块表 LZ4、flags `0x42`。
   - 引擎 **≥ 2019.4.15** → 格式 **7**，块表在头后 **16 字节对齐**；
   - 引擎 **< 2019.4.15**（如 2018.4.x、2017.x）→ 格式 **6**，块表**紧跟头部、不填充**。

   这条不能写死：拿格式 7 喂 2018.4 的播放器，它会从被填充字节错开的位置读块表，
   `globalgamemanagers` 加载失败，启动即弹 `Failed to initialize player`。
4. **数据块**：128 KiB 一块，逐块 LZ4HC（codec 3）；**压不小的块按原始字节存（codec 0）**，
   所以不会因压缩变差。
5. **验收**：写完后按块表逐节点解压、比对源文件 SHA-256，再检查目录项/偏移/长度一致，
   全部通过才把临时目录原子改名成最终目录。

体积参考（实测）：松散 `_Data` 通常能到原体积的 **13%–48%**，取决于资源本身的熵。

---

## 4. 验收步骤（必须做，别只看体积）

1. 确认输出目录里**没有**残留的 `.assets` / `.resS`（它们应该已经在 `data.unity3d` 里）。
2. 启动游戏，看 `Player.log`（或 `-logFile` 指定的日志）里有 `Loading player data from .../data.unity3d`。
3. 进入实际场景（不只是标题），检查**立绘透明边缘、背景、UI、音频、切场景、读档**。
4. 通过后再删旧目录。

---

## 5. 当前游戏不可用时怎么办（排查顺序）

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 启动即弹 `Failed to initialize player` | 容器格式版本与引擎不符（2019.4.15 之前只认 UnityFS 6，块表不许对齐） | 工具已按引擎版本自动选 6/7；仍报错请贴 `Player.log` |
| 启动即退出，日志报找不到资源 | 节点名/大小写/斜杠不对 | 检查 `_Data` 里原始文件名，不要改名 |
| 画面花屏或黑屏 | 把不该进包的文件也包了（如 `.resource`） | 用 `--loose` 输出松散文件对照，逐个排除 |
| 报 `CRC Mismatch` / `invalid object` | 这是 **Addressables bundle** 场景，不是本工具目标 | 本工具只处理松散 `_Data`，别碰 `StreamingAssets/aa/**` |
| 打包后卡顿或功耗异常 | 用了 `--crunch` | 去掉 `--crunch` 重做一遍 |
| 纹理报 `older version of Crunch` | 该 Unity 版本要求 CRN 头 `m_userdata0=1` | 本工具已自动打标记；若仍报错，说明该版本不走这条路 |

**先做最小验证**：`--loose` 或只包 `globalgamemanagers` + `mainData` 这类小节点，
跑通再全量。每次只改一个变量，别一次改三处。

---

## 6. 已知限制与坑

- **只支持“松散 `_Data`”的 Windows 独立构建**。已经是 `data.unity3d` 的构建会直接拒绝（无需再包）。
- **`.resource`（音频/大二进制）默认不进包**：Unity 按文件名单独加载，进包容易失败。
- **`StreamingAssets` 一律不动**：Addressables/bundle 有自己的 CRC 体系。
- **Crunch 只处理单 mip、边长 4 的倍数、≤4096 的纹理**；多 mip 跳过（避免重采样出错）。
- **Crunch 需要把 `crunch_x64.exe` 放到本目录**（或用 `--crunch-exe`）。本机已验证版本的
  SHA-256 为 `8ae949bfc3e3e4a1717dca8845ce8ed480638de68cbf1d7cbe912e99e35ce06f`。
- **`Failed opening file`：先怀疑编码器所在目录，不是输出目录。**
  实测本机 `E:\application\游戏解包工具\unity\crunch\crunch_x64.exe` **在任何位置输出都失败**，
  但把同一个文件复制到 `F:\downloadgame\...` 再跑就完全正常（连写到 E 盘也可以）。
  说明是该目录下的二进制被安全策略限制写文件，与 `--scratch` 指向哪里无关。
  **工具已自动处理**：每次先把 `crunch_x64.exe` 复制到临时目录再运行。
  若仍失败，可用 `--scratch <普通目录>` 或环境变量 `UNITYFS_CRUNCH_SCRATCH` 指定位置。
- 跨盘复制/压缩包传输**不影响**这个体积收益（这是文件本身变小，不是 NTFS 透明压缩）。
- **`ModuleNotFoundError: UnityPy`**：`.bat` 选中了没装依赖的 Python。正常情况下会自动跳过它；
  若你手工调 `python pack.py`，请改用 `E:\application\anaconda\python.exe pack.py ...`。

---

## 7. 跨游戏参考：怎么把这套做法用到别的游戏

### 7.1 判定能不能用

满足以下全部条件才适用：

1. 有 `<名字>_Data/` 目录，且有同名 `.exe`（Unity 桌面构建）；
2. `_Data` 里是**散装的** `globalgamemanagers` / `*.assets` / `level*` / `*.resS`，
   **没有** `data.unity3d`；
3. `StreamingAssets` 里没有大量 Addressables bundle（那些不要动）。

不满足就用别的路线：已经是 `data.unity3d` 的，可以用 UABEA / Unity3DCompressor 之类
重新压已有容器（本工具不重复这一步）。

### 7.2 换游戏时的动作

1. `Pack.bat --dry-run`：确认识别到的目录和节点数合理（序列化文件数应与 `_Data` 里的
   `.assets`/`level*` 数量接近）。
2. 全量跑默认模式，按 §4 验收。
3. 想更小再试 `--crunch --limit 20` 看画质门槛通过率，通过率高再全量。

### 7.3 从本项目的经验迁移（可洛妮 → 任意 Unity 2021 桌面构建）

- 该游戏原版 8.25 GB 松散资源 → 1.35 GB（13% 档是极端情况，因为它 78% 纹理是未压缩 RGBA32）。
- 已确认：**节点名保持裸文件名即可，引用不需要改**；`.resource` 外置；`StreamingAssets` 不碰。
- 已确认：**Crunch 路径必须先打 `m_userdata0=1` 标记**，否则 Unity 2021 报
  `older version of Crunch` 且画面空白。本工具已内置。
- 已确认：**画质门槛要用黑/白底合成后的可见区域算**，否则透明留白会把分数虚抬，
  或者把全透明区的 RGB 误判成可见瑕疵。

### 7.4 判定失败属于哪一类

- **结构性失败**（花屏、找不到资源、启动即退）→ 打包方式或节点集合问题，看 §5。
- **画质失败**（纹理对但变糊/色块）→ 是 Crunch 层的问题，去掉 `--crunch` 即回到无损。
- **性能失败**（卡顿、功耗高）→ 同样是 Crunch 层，或大纹理首次加载，考虑 `--quality` 提高
  或只对部分纹理启用。

---

## 8. 相关文件

- `Pack.bat` — 启动器（纯 ASCII + CRLF，`chcp 65001` 保证中文正常）
- `pack.py` — 全部实现
- 本 README — 给人和 agent 共用

依赖：Python 3.9+、`UnityPy`、`lz4`、`numpy`、`Pillow`；Crunch 模式另需 `texture2ddecoder`。
本机可直接用 `E:\application\anaconda\python.exe`（上述包均已安装）。
