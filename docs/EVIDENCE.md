# AI Design Studio — 调研与沙盒实测原始证据（EVIDENCE）

> 抓取/实测时间：**2026-12-30（Asia/Shanghai）**。所有数据均来自本任务实际执行的命令与 API 响应；原始临时文件保存在 `/workspace/.scratch/ais-research/`（不在仓库内）。

---

## 1. 沙盒环境规格（实测）

```
$ uname -a
Linux workspace 6.12.123-guest-1.2 #1 SMP Sun Dec 20 14:58:58 UTC 2026 x86_64 GNU/Linux

$ python3 --version
Python 3.12.16            # /usr/local/bin/python3，pip 25.0.1

$ nproc
4

$ head -5 /proc/meminfo
MemTotal:        4023792 kB      # ≈ 3.84 GiB
MemFree:         3128760 kB
MemAvailable:    3089556 kB

$ df -h /workspace
/dev/vdd2       254G  1.7G  253G   1% /workspace

$ df -h /tmp
tmpfs           128M     0  128M   0% /tmp      # 注意：/tmp 仅 128 MB

$ git --version
git version 2.47.3

$ which node npm gcc g++ cmake blender openscad freecad freecadcmd
（均无输出 → 全部未安装）

$ whoami / id
uid=1000 gid=1000 groups=1000（非 root）

$ ulimit -a（节选）
file(blocks)         1048576        # = 512 MiB 硬上限（-H 同为 1048576，不可提升）
process              512
time(seconds)        300
nofiles              1024
```

已预装 Python 包（节选，`pip list`）：`fastapi 0.170.3`、`uvicorn 0.58.0`、`pydantic 2.14.4`、`numpy 2.5.4`、`pillow 13.0.0`、`pytest 9.2.0`、`matplotlib 3.11.2`、`opencv-python-headless 5.0.0.93`、`requests 2.34.2`、`lxml 6.1.3`、`reportlab 5.1.0`、`python-docx 1.2.0`、`python-pptx 1.0.2`、`openpyxl 3.1.5` 等。**没有** cadquery / build123d / trimesh / OCP / nanocct。

---

## 2. PyPI / Hugging Face 元数据（2026-12-30）

### 2.1 PyPI（`https://pypi.org/pypi/{pkg}/json`）

| 包 | 版本 | 上传时间 | requires_python | 关键依赖 / wheel 大小 |
|---|---|---|---|---|
| `build123d` | **0.15.0** | — | `>=3.12` | `nanocct<8.1,>=8.0.2.1`、`numpy<3,>=2`、`scipy`、`ezdxf<2,>=1.1.0`、`svgpathtools`、`ocpsvg`、`ocp_gordon`、`threejs-materials` 等；wheel 0.6 MB（纯 Python） |
| `nanocct` | **8.0.2.2** | — | `>=3.12` | `numpy<3,>=2`；manylinux x86_64 55.3 MB / win_amd64 54.7 MB / macOS 49.7–54.2 MB / **pyemscripten wasm32 29.8 MB**；摘要：「nanobind (stable ABI) Python bindings for Open CASCADE Technology, 1:1 with the OCCT API」 |
| `cadquery` | 2.8.0 | — | `>=3.11` | `cadquery-ocp<8.0,>=7.9.3.1`、`ezdxf>=1.3.0`、`vtk`（经 cadquery-ocp 依赖 `vtk==9.6.2`）、`trame` 等 |
| `cadquery-ocp` | 8.0.1.2.0（也有 7.9.3.1.x） | — | `<3.15,>=3.11` | 依赖 `vtk==9.6.2`；manylinux x86_64 wheel ~78.1 MB；win_amd64 ~49.7 MB |
| `trimesh` | **5.2.6** | — | `>=3.10` | `numpy>=1.21`；MIT |
| `ezdxf` | 1.4.5 | — | `>=3.10` | `pyparsing`、`numpy`、`fonttools` 等 |
| `cad`（earthtojake/text-to-cad） | **0.11.31** | 2026-12-29 | `>=3.11` | extras `build123d` → `build123d<0.14,>=0.13.0`、`cadquery-ocp-novtk<8.1,>=8.0`、`bd_materials`、`threejs-materials`、`shapely`、`ezdxf` 等 |
| `build123d-mcp`（pzfreo） | **0.3.96** | 2026-12-28 | `>=3.11,<3.15` | `build123d<0.14,>=0.10`、`mcp<3,>=2`、`augura`、`bd-warehouse`、`resvg-py`、`specify-core` 等；Apache-2.0 |
| `agentcad`（jdilla1277） | **0.8.5** | 2026-12-06 | `>=3.10,<3.13` | `build123d<0.11,>=0.10`、`cadquery-ocp<7.9,>=7.8`、`click`；extras: `cadquery`、`mcp`、`cloud` |
| `sw-mcp`（NejcDvorsek） | **0.2.0** | 2026-10-30 | `>=3.11` | `pywin32>=306`（win32）、`mcp<2,>=1.26`；MIT |
| `pycadmcp`（cadmcp） | **0.4.0** | 2026-11-19 | `>=3.11` | `mcp>=2.3.0`、`pydantic`、`starlette`、`uvicorn`、`pywin32`（win32） |

### 2.2 Hugging Face 模型许可（`https://huggingface.co/api/models/{repo}`）

| 模型仓库 | license 标签 | gated | likes | 下载量 | 备注 |
|---|---|---|---:|---:|---|
| `stabilityai/TripoSR` | `mit` | False | 719 | 592,789 | — |
| `microsoft/TRELLIS-image-large` | `mit` | False | 745 | 2,449,398 | — |
| `tencentarc/InstantMesh` | `apache-2.0` | False | 354 | 110,686 | — |
| `tencent/Hunyuan3D-2.1` | `other`（Tencent Hunyuan 3D 2.1 Community License） | False | 1,578 | 206,161 | 许可原文：Territory 不含 EU/UK/韩国；>1M MAU 需申请 |
| `tencent/Hunyuan3D-2` | `other`（Tencent Hunyuan 3D 2.0 Community License） | False | 1,910 | 703,939 | 同上系 |
| `facebook/sam-3d-objects` | `other`（SAM License） | **manual** | 796 | 11,719 | Meta 自定义许可 |
| `gudo7208/CAD-Coder` | `apache-2.0` | False | 8 | 1,103 | 仓库 API license 为空，README 写 Apache-2.0 |
| `filapro/cad-recode` | `cc-by-nc-4.0` | False | 20 | 72 | **禁止商用**；`filapro/cad-recode-v1.5` 同 |
| `CADCODER/CAD-Coder`（anniedoris） | 未标 license 标签 | False | 16 | 448 | 仓库 Apache-2.0 |

---

## 3. 实测 1：build123d 建模 + STEP/STL 导出 + 回读（成功）

**命令**（在 `/workspace/.scratch/ais-research` 下，独立 venv）：
```bash
mkdir -p /workspace/.scratch/tmp
python3 -m venv venv
TMPDIR=/workspace/.scratch/tmp ./venv/bin/pip install -q build123d==0.15.0 trimesh==5.2.6
./venv/bin/pip list | grep -iE "build123d|nanocct|trimesh|numpy|scipy|ezdxf|threejs"
# build123d 0.15.0 / ezdxf 1.4.5 / nanocct 8.0.2.2 / numpy 2.6.0 / scipy 1.18.1 / threejs-materials 1.2.5 / trimesh 5.2.6
```

**测试脚本**（`probe_cad.py`，要点）：
```python
from build123d import *
with BuildPart() as part:
    with BuildSketch() as sk:
        Rectangle(60, 40)
        Circle(8, mode=Mode.SUBTRACT)          # Ø16 中心通孔
    extrude(amount=12)
    fillet(part.edges().filter_by(Axis.Z), radius=4)
    with BuildSketch(part.faces().sort_by(Axis.Z)[-1]) as sk2:
        Rectangle(20, 10)
        Circle(3, mode=Mode.SUBTRACT)          # Ø6 孔
    extrude(amount=6, mode=Mode.ADD)
solid = part.part
export_step(solid, "probe_out/probe_part.step")
export_stl(solid, "probe_out/probe_part.stl", tolerance=0.05, angular_tolerance=0.2)
```

**实际输出（原文）**：
```
import build123d ok in 3.23s
solids: 1 volume: 27252.8 bbox: bbox: -30.0 <= x <= 30.0, -20.0 <= y <= 20.0, 0.0 <= z <= 18.0
STEP export 0.08s size=62572 bytes; STL export 0.01s size=40184 bytes
STEP header ok: True
trimesh: faces=802 verts=397 watertight=True volume=27255.35
STEP reload: solids=1 volume=27252.80
total 3.81s
probe_out/probe_part.step  62572 bytes
probe_out/probe_part.stl   40184 bytes
```
- stderr 出现 `See https://nanobind.readthedocs.io/en/latest/refleaks.html`（无害提示）。
- 结论：`build123d 0.15.0 + nanocct 8.0.2.2` 在本沙盒（Python 3.12.16、4 GB 内存）**可用**，STEP/STL 导出与回读通过。

---

## 4. 实测 2：沙箱隔离能力（实测结果）

### 4.1 隔离原语探测

```
unshare /usr/bin/unshare
bwrap None ; docker None ; podman None ; nsjail None ; firejail None ; setpriv /usr/bin/setpriv ; prlimit /usr/bin/prlimit
unshare -rn true  →  unshare: unshare failed: Operation not permitted   (exit=1)
unshare -n true   →  unshare: unshare failed: Operation not permitted   (exit=1)
/proc/sys/kernel/unprivileged_userns_clone = 0
/proc/sys/user/max_user_namespaces = (空/不可读)
resource.getrlimit(RLIMIT_AS)  = (-1, -1)
resource.getrlimit(RLIMIT_CPU) = (300, 300)
ctypes.util.find_library('seccomp') = None
/sys/kernel/security/lsm = (空)
```

### 4.2 `subprocess + resource.setrlimit` 实测（`probe_sandbox.py`）

| 场景 | 限制 | 结果（原文） |
|---|---|---|
| 正常脚本 | — | `rc=0 t=0.0s out=hello from sandbox 42` |
| 分配 2 GB | `RLIMIT_AS=512MB` | `rc=1 ... MemoryError` |
| `while True: pass` | `RLIMIT_CPU=2s`，wall=10s | `rc=-24 t=2.0s`（SIGXCPU 杀） |
| `time.sleep(30)` | wall=3s | `wall-timeout after 3s (killed)` |
| 写 20 MB | `RLIMIT_FSIZE=4MB` | `rc=1 ... OSError: [Errno 27] File too large` |
| 5 次 `os.fork()` | 未设 NPROC（测试时漏设） | `rc=0`（**结论：必须另设 RLIMIT_NPROC**） |
| `socket.create_connection(('1.1.1.1', 80))` | 仅 rlimit | `rc=0 ... CONNECTED` ← **rlimit 不拦网络** |

### 4.3 `sys.addaudithook` 层实测（`probe_sandbox2.py`）

钩子规则：拦截 `socket.__new__/connect/getaddrinfo/bind/sendto`、`urllib.Request`、`http.client.connect`；`open` 写模式仅允许 `cwd` 内。

```
[cad]   rc=0 t=5.0s out=OK volume=937.17   （build123d 建模 + export_step + export_stl 成功）
[net]   rc=0 t=0.0s out=blocked: PermissionError network blocked: socket.getaddrinfo
[write] rc=0 t=0.0s out=blocked: PermissionError write outside workdir blocked: /workspace/.scratch/ais-research/escape.txt
files: ['.cache', 'part.step', 'part.stl', 'runner.py']
```
- 结论：audit hook 能拦网络与越界写，且不阻碍 build123d 正常导出；但属 Python 层（可被 `ctypes` 等绕过），**只能算「防误用」**。

---

## 5. 实测 3：FreeCAD 无头校验（受阻）

| 尝试 | 结果 |
|---|---|
| 查最新 release（GitHub API `releases/latest`） | tag `26.3`（published 2026-12-03）；`FreeCAD_26.3-Linux-x86_64.AppImage` **767.3 MB**；weekly 2026.12.23 766.3 MB（均 > 512 MiB 单文件上限） |
| 下载 AppImage（`curl -o`） | `exit 23`（写错误），落盘文件恰好 **536,870,912 字节 = 512 MiB**；Python 试写 600 MB 在第 512 MB 报 `[Errno 27] File too large`；`ulimit -H -f` = 1048576（硬限制，`ulimit -f unlimited` 报 `Operation not permitted`） |
| `micromamba 2.10.0`（静态二进制）+ conda-forge `freecad=26.3` | 求解成功（**315 个包**，`freecad-26.3` linux-64 包 104.9 MB）；事务阶段报 `critical libmamba invocation failed ... Resource temporarily unavailable`；在 `mamba/.condarc` 设 `extract_threads: 1` 后改为 **Segmentation fault** |
| apt | 无 `/etc/apt/sources.list`、无 `/var/lib/apt/lists`、非 root；无 `unsquashfs` / `7z`（有 `dpkg-deb`） |
| 结论 | **本沙盒无法安装/运行 FreeCAD → A3 标记「待实测」**；过渡证据仅为 OCCT 回读（`build123d.import_step` 成功），而 FreeCAD Part 使用 OCCT 读取 STEP（**属推断**） |

---

## 6. 仓库元数据快照（GitHub REST API，2026-12-30）

| 仓库 | ★ | Fork | SPDX | 创建 | 最后推送 | 归档 |
|---|---:|---:|---|---|---|---|
| `mrdoob/three.js` | 123,447 | 37,620 | MIT | 2010-03-23 | 2026-12-30 | 否 |
| `ahujasid/mcp-for-blender` | 42,554 | 4,057 | GPL-3.0 | 2025-03-07 | 2026-12-29 | 否 |
| `FreeCAD/FreeCAD` | 37,164 | 6,711 | LGPL-2.1 | 2012-09-09 | 2026-12-30 | 否 |
| `pmndrs/react-three-fiber` | 34,796 | 2,263 | MIT | 2019-02-25 | 2026-12-08 | 否 |
| `earthtojake/text-to-cad` | 29,603 | 2,837 | MIT | 2026-04-22 | 2026-12-29 | 否 |
| `blender/blender` | 24,626 | 4,080 | NOASSERTION（COPYING 声明 GPL） | 2019-10-09 | 2026-12-30 | 否 |
| `Tencent-Hunyuan/Hunyuan3D-2` | 16,249 | 1,717 | NOASSERTION（腾讯社区许可） | 2025-01-21 | 2025-10-28 | 否 |
| `microsoft/TRELLIS` | 14,756 | 1,480 | MIT | 2024-12-02 | 2026-10-27 | 否 |
| `isl-org/Open3D` | 14,415 | 2,680 | NOASSERTION（LICENSE 为 MIT） | 2016-12-02 | 2026-12-20 | 否 |
| `openscad/openscad` | 11,075 | 1,822 | NOASSERTION（LICENSE 为 GPL-2.0） | 2010-11-03 | 2026-12-30 | 否 |
| `facebookresearch/sam-3d-objects` | 7,997 | 943 | NOASSERTION（SAM License） | 2025-09-29 | 2026-06-02 | 否 |
| `VAST-AI-Research/TripoSR` | 7,862 | 1,028 | MIT | 2024-02-07 | 2026-06-04 | 否 |
| `PixarAnimationStudios/OpenUSD` | 7,847 | 1,508 | NOASSERTION（Tomorrow OSTL 1.0） | 2016-05-06 | 2026-12-24 | 否 |
| `CadQuery/cadquery` | 6,514 | 631 | NOASSERTION（LICENSE 为 Apache-2.0） | 2018-10-28 | 2026-12-21 | 否 |
| `Adam-CAD/CADAM` | 5,572 | 685 | GPL-3.0 | 2025-09-01 | 2026-12-22 | 否 |
| `Tencent-Hunyuan/Hunyuan3D-2.1` | 4,979 | 720 | NOASSERTION（腾讯社区许可） | 2025-06-13 | 2026-12-23 | 否 |
| `TencentARC/InstantMesh` | 4,710 | 530 | Apache-2.0 | 2024-04-10 | 2025-01-03 | 否 |
| `build123d/build123d` | 4,387 | 425 | Apache-2.0 | 2022-07-05 | 2026-12-27 | 否 |
| `neka-nat/freecad-mcp` | 3,942 | 474 | MIT | 2023-11-25 | 2026-12-24 | 否 |
| `mikedh/trimesh` | 3,816 | 815 | MIT | 2013-07-29 | 2026-12-29 | 否 |
| `Open-Cascade-SAS/OCCT` | 3,369 | 820 | LGPL-2.1 | 2020-03-16 | 2026-12-24 | 否 |
| `filaPro/cad-recode` | 292 | — | 无 LICENSE 文件（NOASSERTION；HF 权重 CC-BY-NC-4.0） | — | 2025-11-16 | 否 |
| `LibreDWG/libredwg` | 1,745 | 411 | GPL-3.0 | 2018-05-06 | 2026-12-30 | 否 |
| `mozman/ezdxf` | 1,625 | 379 | MIT | 2017-01-22 | 2026-12-30 | 否 |
| `KittyCAD/modeling-app` | 1,396 | 153 | MIT | 2023-01-11 | 2026-12-30 | 否 |
| `SadilKhan/Text2CAD` | 512 | 83 | NOASSERTION（CC BY-NC-SA 4.0） | 2024-09-17 | 2025-05-15 | 否 |
| `KittyCAD/text-to-cad-ui` | 295 | 40 | MIT | 2023-10-18 | 2026-01-16 | **是** |
| `jdilla1277/agentcad` | 275 | 30 | Apache-2.0 | 2026-06-02 | 2026-12-27 | 否 |
| `bonninr/freecad_mcp` | 231 | 35 | MIT | 2025-03-15 | 2025-03-20 | 否 |
| `anniedoris/CAD-Coder` | 225 | 26 | Apache-2.0 | 2025-03-24 | 2025-07-17 | 否 |
| `pzfreo/build123d-mcp` | 224 | 33 | Apache-2.0 | 2026-04-30 | 2026-12-28 | 否 |
| `CadQuery/OCP` | 222 | 54 | Apache-2.0 | 2019-12-17 | 2026-12-30 | 否 |
| `hjbaard/SolidWorks-MCP` | 106 | 21 | MIT | 2026-06-25 | 2026-12-28 | 否 |
| `gudo7208/CAD-Coder` | 15 | 0 | 未识别（README 写 Apache-2.0） | 2025-12-29 | 2026-01-09 | 否 |
| `pakupaku5260/cad-mcp` | 10 | 0 | MIT | 2026-11-11 | 2026-11-24 | 否 |
| `NejcDvorsek/sw-mcp` | 2 | 1 | MIT | 2026-10-29 | 2026-10-30 | 否 |
| `Innovation-at-Lville/cad-token-optimizer` | 0 | 0 | MIT | 2026-12-10 | 2026-12-10 | 否 |

> 说明：SPDX 为 GitHub API 的自动识别结果，`NOASSERTION` 不代表无许可证，需以仓库 LICENSE 文件为准（已在 `RESEARCH.md` 中逐一手工核实关键仓库并在上表括注）。

---

## 7. 许可证原文关键摘录（已下载核实）

- **OCCT**（`OCCT_LGPL_EXCEPTION.txt`）：「Open CASCADE exception (version 1.0) to GNU LGPL version 2.1 … you may distribute such object code incorporating material from header files provided with the Open CASCADE Technology libraries … under terms of your choice, provided that you give prominent notice in supporting documentation to this code that it makes use of or is based on facilities provided by the Open CASCADE Technology software.」
- **FreeCAD** `LICENSE`：GNU LESSER GENERAL PUBLIC LICENSE Version 2.1（全文）。
- **OpenSCAD** `LICENSE`：首段为 CGAL 特别例外，随后 GPL Version 2。
- **Blender** `COPYING`：「Blender uses the GNU General Public License … Apart from the GNU GPL, Blender is not available under other licenses.」；`doc/license/` 同时含 `GPL-license.txt`（v2 文本）与 `GPL3-license.txt`。
- **OpenUSD** `LICENSE`：「TOMORROW OPEN SOURCE TECHNOLOGY LICENSE 1.0 … differs from the original Apache License 2.0 in the following manner. Section 6 ("Trademarks") is different.」
- **CADAM** `LICENSE`：GNU GENERAL PUBLIC LICENSE Version 3（35,147 字节全文）。
- **LibreDWG** `LICENSE`：GPL-3.0。
- **Text2CAD** `LICENSE`：「Text2CAD Community License Agreement … licensed under the Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International License」（CC BY-NC-SA 4.0）。
- **Hunyuan3D-2.1** `LICENSE`：「THIS LICENSE AGREEMENT DOES NOT APPLY IN THE EUROPEAN UNION, UNITED KINGDOM AND SOUTH KOREA … "Territory" shall mean the worldwide territory, excluding the territory of the European Union, United Kingdom and South Korea … If … monthly active users … greater than 1 million … You must request a license from Tencent」。
- **SAM 3D Objects** `LICENSE`：「SAM License (Last Updated: November 19, 2025) … non-exclusive, worldwide, non-transferable and royalty-free limited license」；含「You agree not to use, or permit others to use, SAM Materials for any activities subject to the International Traffic in Arms Regulations (ITAR) or end uses prohibited by Trade Controls…」。
- **nanocct** `LICENSE`：Apache-2.0（仓库 `build123d/nanocct`）。
- **CAD-Coder（gudo7208）**：GitHub API license 为空；README 末「License: This project is licensed under the Apache 2.0 License.」；HF 模型 `gudo7208/CAD-Coder` 标 `apache-2.0`。

---

## 8. 商业产品页面核实记录（2026-12-30）

- **Zoo 定价**（浏览器渲染真实页面 `https://zoo.dev/zoo-pricing`，快照）：
  - free `$0/月`：Zoo Design Studio 不限量 + **20 分钟/月 reasoning（$10/mo credit）** + 邮件支持 + 「Zoo can train on your data (no opt out)」
  - plus `$20/月`：~400 分钟/月（$200/mo credit）；可手动退出数据训练
  - pro `$99/月`：2,500 分钟/月（$1,245/mo credit）
  - team `$399/月/座`：10,000 分钟/月（$4,980/mo credit）
  - enterprise：联系销售
  - 充值包：$20 ≈ 24,000 Zoo Credits（≈400 分钟）；$100 = 150,000 Credits（2,500 分钟）
  - API/PAYG：`$0.0083 / 秒`；失败调用不收费
  - Zoo FAQ：「the Zoo Design Studio application is open source … However, our CAD geometry engine is not open source.」
- **Adam 定价**（浏览器渲染 `https://adam.new/pricing`）：Personal：Free `$0` / Pro `$40/月`（首 7 天 $1 试用）/ Max `$200/月`。
- **Meshy**（`https://www.meshy.ai/pricing`）：Free $0（100 credits/月，CC BY 4.0 需署名）；Pro $20/月（年付 $12/月）；Premium $40/月；Ultra $100/月；Studio $70/月（年付 $56）；Enterprise 定制；加购 $10/250 credits。
- **Tripo**（`https://www.tripo3d.ai/pricing`）：Free $0（200 credits ≈13 模型，公开/非商用）；Pro $20/月（3,000 credits，≈200 模型，商用）；Max $90/月（25,000 credits）；Team $55/座/月（年付）；加购 $10/1,000 credits。
- **Sloyd**（`https://www.sloyd.ai/pricing`）：Guest $0（个人许可）；Plus $15/月（年付 $10/月，100 次生成/月 + 50 credits）；Pro $50/月（年付 $30/月，无限生成 + 350 credits）；充值 $12/100 credits。
- **Autodesk Fusion**（`https://www.autodesk.com/campaigns/fusion-plans`）：2027-01 起 Starter 免费（非商用）/ Standard $680/年 / Professional $1,150/年 / Enterprise $2,250/年。
- **Onshape**（`https://www.onshape.com/en/pricing`，页面更新 2026-12-18）：Free $0（非商用、公开文档）/ Standard $1,500/用户/年 / Professional $2,500/用户/年 / Enterprise 定制。
- **Siemens Designcenter（原 NX）Copilot**：官方博客 2026-06-23（改名 + Copilot 介绍）；第三方汇总（tresca.app，2026-12-15 检查）指出 **价格未标**、可用层级说法不一致；2026-12 版本将推出 Designcenter MCP 与专门 agents（截至检查时为规划）。→ 价格与可用层级**未核实**。
- **ODA 会员**（`https://www.opendesign.com/pricing`）：Commercial 首年 $3,000 / 续 $2,250；Sustaining 首年 $7,500 / 续 $4,500；Founding 首年 $37,500 / 续 $18,000；FAQ：免费分发也需 Commercial 及以上；Commercial 限 100 份分发且不允许 SaaS/Web。

---

## 9. 复现步骤（供他人核对）

```bash
# 1) 元数据与 README（不消耗 GitHub API 限额的 raw 文件）
curl -s https://api.github.com/repos/build123d/build123d | python3 -m json.tool | head
curl -sL https://raw.githubusercontent.com/build123d/build123d/main/README.md | head

# 2) PyPI / HF
curl -s https://pypi.org/pypi/build123d/json | python3 -c "import sys,json;d=json.load(sys.stdin);print(d['info']['version'],d['info']['requires_dist'])"
curl -s https://huggingface.co/api/models/stabilityai/TripoSR | python3 -c "import sys,json;d=json.load(sys.stdin);print([t for t in d['tags'] if t.startswith('license:')])"

# 3) build123d 实测（本沙盒需 TMPDIR 到大分区）
mkdir -p /workspace/.scratch/tmp && cd /workspace/.scratch/ais-research
python3 -m venv venv && TMPDIR=/workspace/.scratch/tmp ./venv/bin/pip install -q build123d==0.15.0 trimesh==5.2.6
TMPDIR=/workspace/.scratch/tmp ./venv/bin/python probe_cad.py

# 4) 沙箱实测
TMPDIR=/workspace/.scratch/tmp python3 probe_sandbox.py
TMPDIR=/workspace/.scratch/tmp python3 probe_sandbox2.py
```
