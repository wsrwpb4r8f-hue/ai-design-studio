# Phase 2b — DXF/工程图中文标注（CJK）字体方案纯调研（PHASE2B_CJK_FONT_RESEARCH）

> **状态**：纯调研文档，2026-12-31 完成。**未安装任何字体 / 包 / 新依赖**；**未下载任何字体文件**；零 GPL、零 PyMuPDF（沿用 Phase 2 红线）；本文件为本次手递任务唯一新增文档（同批代码改动只涉及 `ais/drawing/export_2d.py` 与 `tests/unit/test_drawing_2d_dxf.py` 的 `HATCH` 剖面线，不涉及字体逻辑）。
> **调研方式**：官方文档与仓库页面抓取（2026-12-31）+ GitHub REST API 实测字节数 + 本沙盒实测（`ezdxf 1.4.5` / `build123d 0.15.0` / `matplotlib 3.11.2`）。
> **标注约定**：`已核实` = 官方来源直接抓取（链接附后）或本沙盒实测；`未实测` = 仅读官方文档/元数据，未在本沙盒运行；`未核实` = 仅二手摘要或论坛说法，无官方出处。
> **探针落盘**：`/workspace/.scratch/phase2b-hatch/cjk/`（仓库外，不污染主仓）：
> `cjk_default_vs_ttf.png`（三种样式渲染对比）、`cjk_style_test.dxf`、`unicode_R2013.dxf` / `unicode_R2000.dxf`、`r2000_probe.dxf` / `r2000_gbk.dxf`、`cjk_svg.svg`。

---

## 0. 结论摘要（TL;DR）

1. **推荐默认方案：TTF 路线（SIL OFL 1.1 字体，首选 Noto Sans SC 或 Source Han Sans 简体）**；DXF 固定 AC1027（R2013）→ 文件本身是 UTF-8，中文直接以 Unicode 字节存储，**不需要** `\U+XXXX` 转义（已核实：本沙盒实测 AC1027 写出原生 UTF-8 字节、0 个 `\U+`）。
2. **SHX 大字体路线（`gbcbig.shx` / `hztxt.shx`）不作为产品分发方案**：`gbcbig.shx` 随 AutoCAD 发布、版权归 Autodesk，不能随仓库/产物再分发；`hztxt.shx` 作者与授权无官方记载（未核实）；更关键的是 **`ezdxf` 不渲染 bigfont**（维护者原话 + 官方文档 `Textstyle.make_font` 明确忽略 `bigfont`），走 `ezdxf` 的 SVG/PDF/PNG 渲染链会直接没字；且 SHX 是 AutoCAD 专有格式，LibreCAD / FreeCAD / 浏览器查看器兼容性都差。
3. **`ezdxf` 渲染链（本仓库 SVG/PDF/PNG 路线）的缺失字体行为是「静默回退」**：本沙盒实测默认 `Standard` 样式（`font=txt`，`txt.shx` 不存在）→ 回退到 `LiberationSans-Regular.ttf` → 汉字变 □□□（tofu），**不抛异常**；把样式 font 指向沙盒里已有的 `NotoSansCJKkr-Regular.ttf` → 正常渲染；指向不存在的 `simsun.ttc` → 同样静默 tofu（已核实，见 §1.2 截图）。
4. **SVG 出口天然免疫缺字体**：`ezdxf` 的 `SVGBackend` 把文字转成轮廓 `<path>`（实测当前 P01 导出 SVG：**0 个 `<text>` / 1,285 个 `<path>`**；含中文的试验 SVG：汉字变 1 个填充 `<path>`）→ 只要渲染时机器上有能显示 CJK 的 TTF，SVG 在任何浏览器都不会乱码；代价是文字不可选中/搜索（已核实）。
5. **许可证合规一句话**：OFL 1.1 允许免费使用、随软件捆绑/嵌入、再分发（需随附版权与 OFL 文本；若修改字体文件，不得使用保留字体名 `Source`）；OFL 不传染文档/产物。**不得**把 AutoCAD 自带 SHX 或来源不明的 `hztxt.shx` 放进仓库或随产物分发。LibreCAD 的 LFF 字体格式是 GPL v2+，与「零 GPL」红线冲突，排除。
6. **体积账（已核实字节数）**：Google Fonts 的 `NotoSansSC[wght].ttf`（可变字重）**17,772,300 B（≈17.0 MiB）**；Source Han Sans 2.005R 的 `SourceHanSansCN-Regular.otf`（CN 子集）**8.4 MB**、`SourceHanSansSC-Regular.otf` **16.5 MB**；整包 `09_SourceHanSansSC.zip` **95.2 MB**、`19_SourceHanSansCN.zip` **50.7 MB**。本沙盒 `/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.ttf` 为 **21,344,376 B（≈20.4 MiB）**、`/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc` 为 **16,791,251 B（≈16.0 MiB）**——但这两份只存在于当前沙盒镜像，不能假设 CI / 用户机器有。**子集化（只保留图纸用到的几百个汉字）本次未做、未实测**，需后续另行评估。
7. **本轮不改任何字体行为**：`export_2d.py` 仍保持「非 ASCII 标题在入口回退为 ASCII 并写 warning」的现状；若后续要做中文标题栏，落地路径与决策点见 §7。

---

## 1. 现状基线与本沙盒实测

### 1.1 本仓库当前实现（已核实，读 `ais/drawing/export_2d.py`）

- DXF 版本固定 `DXF_VERSION = "AC1027"`（AutoCAD 2013），`$INSUNITS = 4`（mm），`$MEASUREMENT = 1`。
- 所有 `TEXT` / `MTEXT` / `DIMENSION` 使用默认 `Standard` 文本样式：本沙盒读回 P01 导出 DXF 得到 `Standard.font = "txt"`、`Standard.bigfont = ""`、`$DWGCODEPAGE = "ANSI_1252"`。
- `_default_title()` 只接受 ASCII 标题；`export_drawing()` 遇到非 ASCII `title` 会写 warning：`"non-ASCII title replaced because the MVP renderer has no CJK glyphs"` 并回退为 `part_type` 派生的英文标题。
- 尺寸标注文字由 `DIMENSION` 的匿名块渲染（`%%c` → Ø），当前全是 ASCII 数字/符号，不受 CJK 问题影响。
- **HATCH 剖面线**（本次同批新增）与字体无关：`HATCH` 的图案是 DXF 内置定义 `ANSI31`，不依赖任何字体文件。

### 1.2 本沙盒实测：AC1027 存中文 vs R2000；ezdxf 三种样式渲染（已核实）

| 试验 | 结果 |
|---|---|
| `ezdxf.new("R2013")` 写 `"剖面图 A-A"`（TEXT）与 `"公差：ISO 2768-m"`（MTEXT）→ 读原始字节 | 文件含原生 UTF-8 字节 `"剖面图"`，**无** `\U+` 转义 |
| `ezdxf.new("R2000")` 写同样文字 → 读原始字节 | 无 UTF-8 字节，全部写成 `\U+5256 \U+9762 \U+56fe ...` |
| `readfile()` 读回上述 R2000 DXF | 文本仍是字面量 `'\\U+5256\\U+9762\\U+56fe'`（`readfile` **不自动解码**，需 `ezdxf.decode_dxf_unicode()`；`doc.encoding = "gbk"` 后再存则写 GBK 字节、无转义） |
| `Standard` 样式（`font=txt`）+ 中文 TEXT，`ezdxf` matplotlib 后端渲染 | 汉字显示为 **□□□ tofu**（回退 `LiberationSans-Regular.ttf`，无报错） |
| 新建样式 `font="NotoSansCJKkr-Regular.ttf"`（沙盒 `/usr/share/fonts/pickle-hwp/` 已有）+ 同样中文 | **正常显示「剖面图」** |
| 新建样式 `font="simsun.ttc"`（沙盒未装该字体）+ 同样中文 | 静默回退 → **□□□ tofu** |
| `ezdxf` SVGBackend 渲染含中文 TEXT（样式指向 CJK TTF） | 输出 **0 个 `<text>`、汉字转为轮廓 `<path>`**（`cjk_svg.svg` 4,183 B） |
| `ezdxf.fonts.fonts.font_manager.has_font(...)` | `NotoSansCJKkr-Regular.ttf=True`、`wqy-zenhei.ttc=True`；`simsun.ttc / msyh.ttc / gbcbig.shx / hztxt.shx / txt.shx = False`；`fallback_font_name() = "LiberationSans-Regular.ttf"` |

渲染对比图：`/workspace/.scratch/phase2b-hatch/cjk/cjk_default_vs_ttf.png`（第一行 tofu、第二行正常汉字、第三行 tofu）。

> 为什么 `Standard` 是 `font=txt` 还画得出拉丁字母？因为 `txt.shx` 不存在 → 回退到 `LiberationSans-Regular.ttf`，它只有拉丁/部分符号字形，没有 CJK 字形，于是汉字缺字显示成方框。

---

## 2. 三条路线横向对比

| 维度 | A. TTF 路线（Noto Sans SC / Source Han Sans，OFL 1.1） | B. SHX 大字体路线（`gbcbig.shx` / `hztxt.shx`） | C. 维持现状（ASCII 标题回退） |
|---|---|---|---|
| DXF 里怎么声明 | `STYLE` 表：组码 3 `font = "NotoSansSC-Regular.ttf"`（文件名，不带路径） | `STYLE` 表：组码 3 普通 SHX（如 `gbenor.shx`/`txt.shx`）+ 组码 4 `bigfont = "gbcbig.shx"` | `Standard`（`font=txt`），全 ASCII |
| 文件内编码 | AC1027 原生 UTF-8；R2004 及更早需 `$DWGCODEPAGE`（`ANSI_936`=GBK）或 `\U+XXXX` | 同左（`gbcbig.shx` 按 GBK 码位取字） | 纯 ASCII，无编码风险 |
| AutoCAD 原生支持 | ✅（2007 起 SHX 也已 Unicode 化，TTF 一直支持） | ✅ 官方自带（`gbcbig.shx` 属 AutoCAD 安装包） | ✅ |
| `ezdxf` 渲染（本仓库 SVG/PDF/PNG） | ✅ 只要该 TTF 在本机可被 fontManager 找到（已实测） | ❌ **bigfont 不支持**：维护者明言「If you use big fonts - ezdxf can't render the font」；文档 `make_font` 注明忽略 `bigfont` | ✅（无中文） |
| LibreCAD | ⚠️ 官方包不带中文，需 `ttf2lff` 转 LFF 或装文泉驿（2.2.2-alpha 起才内含 WenQuanYi/Noto） | ❌ 不读 SHX；LFF 是 GPL v2+ | ✅ |
| FreeCAD | ✅ 用系统 TTF（FreeType），字体不含字形则不显示 | ❌ 不读 SHX 大字体 | ✅ |
| 网页查看器（Autodesk Viewer / AutoCAD Web） | 字体不随 DXF 走：查看器用内置字体或回退；要精确一致需上传 TTF | 缺 SHX 会提示 "AutoCAD-Missing Shx Fonts … substituted"，文字可能消失/替换 | ✅ |
| 许可证 | OFL 1.1：可随软件捆绑/嵌入/再分发；需附 OFL 文本；改字体不得用保留名 `Source` | `gbcbig.shx`：版权 Autodesk，**不可再分发**；`hztxt.shx`：来源不明（未核实），**不可再分发** | 无新增物 |
| 体积 | 单个 CN 子集 OTF 8.4 MB / SC 16.5 MB / 变量字体 17.0 MiB（全量） | 随 AutoCAD 自带（用户有则 0 体积）；独立获取 `hztxt.shx` 约 1.1 MB（二手站数字，未核实） | 0 |
| 与「零 GPL」红线 | ✅（OFL 非 GPL、不传染） | ⚠️ 不涉及 GPL，但版权/来源红线过不了 | ✅ |

---

## 3. TTF 路线细节（推荐）

### 3.1 候选字体与真实字节数（已核实：GitHub API 2026-12-31 抓取）

| 字体 | 来源 | 文件 / 体积 | 许可证 |
|---|---|---|---|
| **Noto Sans SC**（可变字重） | `google/fonts` → `ofl/notosanssc/NotoSansSC[wght].ttf` | **17,772,300 B ≈ 17.0 MiB**（单文件含全部字重） | OFL 1.1（`OFL.txt` 4,388 B，版权行 "Copyright 2014-2021 Adobe …, with Reserved Font Name 'Source'"） |
| **Source Han Sans 2.005R（SC 全套 OTF）** | `adobe-fonts/source-han-sans` release `2.005R`（2025-06-18）`09_SourceHanSansSC.zip` | zip **95.2 MB**；解包单字重：Regular **16.5 MB**、Bold 17.0 MB、Light 16.5 MB、Normal 16.5 MB、Medium 16.5 MB、ExtraLight 14.9 MB、Heavy 17.6 MB | OFL 1.1（`LICENSE.txt` 版权 2014-2025 Adobe，Reserved Font Name 'Source'） |
| **Source Han Sans 2.005R（CN 子集）** | 同上 `19_SourceHanSansCN.zip` / `SubsetOTF/CN/` | zip **50.7 MB**；`SourceHanSansCN-Regular.otf` **8.4 MB**（其余字重 7.6–8.8 MB） | 同上（OFL 1.1） |
| Source Han Sans 整包（全语言 TTC） | `01_SourceHanSans.ttc.zip` | **95.8 MB** | 同上 |
| 沙盒现有 Noto Sans CJK KR | `/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.ttf` | **21,344,376 B ≈ 20.4 MiB** | 字体文件自带许可（本次未逐字核对，未核实） |
| 沙盒现有文泉驿正黑 | `/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc` | **16,791,251 B ≈ 16.0 MiB** | 本次未核对（未核实） |

> 说明：表中 MB/MiB 按 GitHub API 返回的 `size` 字节数换算（1 MiB = 1,048,576 B，1 MB = 1,000,000 B），未下载字体文件本体。**子集化体积未实测**：若后续只保留标题栏/视图名用到的几百个汉字，纸面预期是几百 KB 量级，但需用 fontTools 实测才能写进承诺。

### 3.2 OFL 1.1 关键条款（已核实：OFL 官方文本 + OFL-FAQ 1.1-update8）

- 允许：免费使用、研究、修改、**随任何软件捆绑 / 嵌入 / 再分发**（乃至随软件出售），前提是字体本身不单独售卖（官方文本 + OFL-FAQ 1.10–1.15）。
- **文档不受 OFL 约束**：「The requirement for fonts to remain under this license does not apply to any document created using the fonts or their derivatives.」——用字体渲染出的图纸/PDF/图片不传染 OFL（已核实：OFL 官方文本）。
- **嵌入**：OFL-FAQ 1.12 明确「So can I embed OFL fonts in my document? Yes, either in full or a subset.」；1.13 明确嵌入不改变文档许可。
- **分发**（把字体文件本身交给别人，如放进仓库/随产物打包）：须附带版权声明与 OFL 文本（可放独立文件或字体元数据里）；若对被许可字体做了**修改**，修改版**不得使用保留字体名**（Source Han Sans 的 Reserved Font Name 是 `Source`）。
- 对我们的含义：若未来把 OFL 字体文件 vendored 进仓库，需要在 `THIRD_PARTY_NOTICES.md` 记一笔并随附 `OFL.txt`；不改字体文件就无需改名。

### 3.3 「嵌入限制」的真实边界

- **DXF 本身不能嵌入 TTF 字体**：`ezdxf` 官方「Style」文档原文：「The DXF format does not and can not embed TTF fonts like the PDF format!」；「The DXF format has no setting where the CAD application should search for fonts, and does not guarantee that the text rendering on other computers or operating systems looks the same」（已核实）。
- 因此 DXF 里的中文能否显示取决于**阅读端机器上是否有该字体文件**（系统字体目录或 CAD 的字体搜索路径）。
- 本仓库自己的 SVG/PDF/PNG 是「渲染时」用本机字体（ezdxf fontManager / matplotlib）出图：SVG 转轮廓（不依赖阅读端字体）；PDF 由 matplotlib 嵌入子集（未实测嵌入字体类型细节）；PNG 为位图。

### 3.4 `ezdxf` 里的落地写法（对照 API，已核实）

```python
# 1) 新建文本样式（font 只写文件名，不带路径）
doc.styles.add("AIS_CJK", font="NotoSansSC-Regular.ttf")
# 或直接改默认样式（会影响所有文字的外观，需确认拉丁字形也满意）：
# doc.styles.get("Standard").dxf.font = "NotoSansSC-Regular.ttf"

# 2) 文本实体引用该样式，字符串直接写中文（AC1027/UTF-8 原生支持）
msp.add_text("剖面图 A-A", height=3.5, dxfattribs={"style": "AIS_CJK"})
msp.add_mtext("公差：ISO 2768-m", dxfattribs={"char_height": 2.2, "style": "AIS_CJK"})

# 3) STYLE 表里的 bigfont（组码 4）仍可写，但 ezdxf 渲染时忽略它
style = doc.styles.get("AIS_CJK")
style.dxf.bigfont = ""   # 纯 TTF 路线留空
```

- `Textstyle.dxf.font`（组码 3）：TTF 文件名或 SHX 名（不带路径）；`Textstyle.dxf.bigfont`（组码 4）：大字体名，空白为无（已核实：ezdxf 文档与本地 `hasattr(style.dxf, "bigfont") == True`）。
- DXF 里「`\U+XXXX`」在 AC1027 仍可用但不必要（官方 DXF 编码文档：R2007 起整文件 UTF-8，`\U+nnnn` 仍兼容）——本仓库已固定 AC1027，建议直接写 Unicode 字符。
- 渲染端：`ezdxf` 1.1+ 用 fontTools 读字体；找不到样式声明的字体时回退到 `fallback_font_name()`（本沙盒为 `LiberationSans-Regular.ttf`），**不报错**（实测）。fontManager 默认扫描 Windows / Linux / macOS 常见字体目录，可用 `ezdxf.options.support_dirs` 追加（实测 `support_dirs=[]`）。

---

## 4. SHX 大字体路线（不推荐）

### 4.1 机制（已核实：Autodesk AutoCAD 帮助《Use Text Fonts for International Work》）

- AutoCAD 的 `STYLE` 用「普通 SHX 字体（组码 3）+ Big Font（组码 4）」组合显示汉字：例如 `gbenor.shx` / `gbeitc.shx` + `gbcbig.shx`（GB/T 机械制图常用）。
- Autodesk 帮助列出随产品附带的亚洲大字体：`gbcbig.shx`（简体中文）、`chineset.shx`（繁体）、`bigfont.shx` / `extfont.shx` / `extfont2.shx` / `@extfont2.shx`（日文）、`whgdtxt/whgtxt/whtgtxt/whtmtxt.shx`（韩文）。
- 命名规则：`-STYLE` 输入 `字体名,大字体名`；只有 `gbcbig.shx` 这种固定文件名会被 AutoCAD 按 GBK 码位解读（社区实现文档说法，已核实到页面摘要）。
- 缺 SHX 时 AutoCAD 弹「One or more SHX files are missing …」，命令行提示 `substituting simplex.shx for xxx.shx`，官方 KB 明言「Sometimes, the text in the drawing may disappear or display incorrectly」（已核实：Autodesk KB 文章，2026-11-05 更新）。

### 4.2 版权与来源红线

| 字体 | 来源/版权（核实程度） | 能否随仓库/产物分发 |
|---|---|---|
| `gbcbig.shx` | AutoCAD 安装包自带的简体中文大字体（已核实：Autodesk 帮助列表；Autodesk 社区支持回复亦称「简体中文通常使用 gbcbig.shx」）。SHP 源文件头被论坛帖引用为 `工程汉字字符集 1998.1. FAW/Autodesk CTC CBX(0293)`（**未核实**，二手论坛）。 | **不能**。属 Autodesk 软件分发物，无公开再分发许可（StackOverflow 等社区讨论一致认为不可再分发；官方未见开放许可，**未核实**）。 |
| `hztxt.shx` | 1993 年起在 CAD 圈流传（仿宋单线体），据知乎网友说法出自上海华东建筑设计研究院（**未核实**，二手转述）；AutoCAD 官方从未收录（论坛帖汇总，**未核实**）；网上流传约 1.1 MB、7,027 字（二手下载站数字，**未核实**）。 | **不能**。作者/授权无任何官方记载，属未知版权字体；Autodesk 社区回复明确提醒「未知版权的字体不要用于商业 logo/广告」。 |
| `tssdchn.shx` / `lytxt.shx` 等改版 | 探索者/洛阳院等机构改制（**未核实**） | 同样不能。 |

### 4.3 `ezdxf` 对 bigfont 的明确不支持

- 维护者 mozman 在 GitHub Discussion #970（2023-11）：「There is no support for big fonts in ezdxf. If you use big fonts - ezdxf can't render the font.」（已核实）。
- Issue #402（2021-04）：样板 `STYLE` 用了 `bigfont` 时 ezdxf 渲染报错，维护者建议「choose a working TTF font, don't use SHX fonts」（已核实）。
- 官方 Style 文档 `Textstyle.make_font()` 注明：「The attribute `Textstyle.dxf.big_font` is ignored.」（已核实）。
- 官方 Fonts 文档：`ezdxf` 1.1+ 支持 `.shx/.shp/.lff` 描边字体扫描，但「None of the required font files … are included in ezdxf as they are copyrighted or, in the case of the LibreCAD font format (.lff), licensed under the 'GPL v2 and later'」（已核实）；并且文档说 drawing addon 会用「外观相近的 TTF」替代 SHX，「the license of these fonts is unclear, therefore they can not be packaged with ezdxf」。

### 4.4 跨平台现实

- SHX 是 AutoCAD 专有、未公开文档的格式（ezdxf 文档 / LibreCAD issue #1105 致辞）。
- **LibreCAD**：不读 SHX，只用自家 LFF（LibreCAD 官方 Wiki「Fonts」：LFF 是 LibreCAD 特性，别的 CAD 大概率看不到；官方包不含中文字体，issue #1838 官方回复「Chinese fonts are not included in the official packages」，可下 WenQuanYi 或用 `ttf2lff` 转换；issue #957 2026-10 评论「WenQuanYi and Noto fonts are now included in the 2.2.2-alpha/master branch」）——全部已核实（GitHub/官方 Wiki 抓取）。
- **FreeCAD**：文本用系统 TTF（FreeType），DXF 的 TEXT/MTEXT 导入为 Draft Text 并继承字体名；字体缺字形时中文不显示/方块（FreeCAD 论坛多帖，二手，未实测）。FreeCAD PR #8862 修正了旧 DXF 文本编码识别（`$DWGCODEPAGE`/UTF-8 探测，已核实到 PR 标题与摘要）。
- **网页查看器 / AutoCAD Web**：缺 SHX 时同样提示 "AutoCAD-Missing Shx Fonts … Some missing fonts were substituted for the drawing file"（Autodesk 社区帖，已核实到帖子）；字体不随 DXF 走，需单独上传/随文件放同一目录（AutoCAD Web 支持在账户里上传 Support Files：字体、线型等——Autodesk 员工回帖，已核实到帖子）。
- **DWG/DXF 在线服务（Model Derivative 等）**：缺中文字体会导致文字在转换结果里消失，需把字体打包进输入压缩包一起翻译（StackOverflow 回答，二手，未核实）。

---

## 5. DXF 编码与 `\U+XXXX` 现状（已核实：ezdxf《DXF File Encoding》官方文档）

| DXF 版本 | `$ACADVER` | 文本字节编码 | 非 ASCII 字符怎么存 |
|---|---|---|---|
| R12 – R2004 | AC1009 – AC1018 | 按 `$DWGCODEPAGE` 的单/双字节代码页（默认 `ANSI_1252`；简体可用 `ANSI_936`=GBK） | 代码页装不下的字符写成 `\U+nnnn` 转义 |
| **R2007 及以后（含本仓库 AC1027）** | **AC1021 / AC1024 / AC1027 / AC1032** | **UTF-8**（`$DWGCODEPAGE` 仍写在头里，但只是遗留元数据） | 原生 Unicode 字节；`\U+nnnn` 仍兼容 |

- 本沙盒实测补充（`ezdxf 1.4.5`）：
  - AC1027 写中文：文件含 UTF-8 字节、无 `\U+`（`unicode_R2013.dxf`）。
  - R2000 写中文：默认写 `\U+5256\U+9762\U+56fe`；`readfile()` 读回仍是字面量字符串，需要 `ezdxf.decode_dxf_unicode()`（`recover` 模块才会自动解码，官方《DXF Unicode Decoder》文档）；设 `doc.encoding = "gbk"` 后再存则写 GBK 字节（`r2000_gbk.dxf`）。
  - ezdxf issue #366（2021）：用户用 R2000 存中文全变 `\U+XXXX`，维护者答复「R2007+ 用 utf-8；R2000 设 `doc.encoding = gbk`」，后确认解决。
- 对本仓库：已固定 AC1027，**中文标注不需要任何转义**；不要为了兼容老版本降到 R2000/R2004，否则要处理 `$DWGCODEPAGE=ANSI_936` 或 `\U+XXXX` 解码，且 ezdxf `readfile` 默认不自动解码会导致工具链读回是转义串。

---

## 6. 查看器无对应字体时的回退 / 乱码表现汇总

| 查看器 | 缺字体时行为（核实程度） |
|---|---|
| AutoCAD（桌面） | SHX 缺失：弹「One or more SHX files are missing…」，命令行提示用别的 SHX 替换（如 `simplex.shx`），文字可能消失或显示错误；TTF 缺失：走 Windows 字体替换（已核实：Autodesk KB） |
| Autodesk Viewer / AutoCAD Web | 提示 "AutoCAD-Missing Shx Fonts … substituted"；需上传字体或把字体和图纸同目录打包（已核实到 Autodesk 社区帖） |
| `ezdxf` drawing addon（本仓库 SVG/PDF/PNG） | 字体找不到 → **静默**回退到 fallback TTF（本沙盒 `LiberationSans-Regular.ttf`）→ 汉字显示为 □□□ tofu，无异常无提示（已实测） |
| LibreCAD 2.1/2.2 官方包 | 默认不带中文字体 → 中文不显示；需装 WenQuanYi 或 `ttf2lff` 转 LFF（已核实：GitHub issue #1838）；2.2.2-alpha/master 起内含 WenQuanYi/Noto（issue #957 评论） |
| FreeCAD | 用系统 TTF；字体缺 CJK 字形则不显示/方块（论坛帖，未实测） |
| 浏览器直接打开本仓库导出的 SVG | **不受影响**：ezdxf SVGBackend 输出的是轮廓 `<path>`，不含 `<text>`（已实测：当前 P01 SVG 0 个 `<text>`、1,285 个 `<path>`；中文试验 SVG 汉字为填充 `<path>`） |
| 浏览器里的 JS DXF 查看器（如自研/第三方 Web 查看器） | DXF 不嵌入字体，查看器要么用自己的字体集（缺字即 tofu），要么把文字当路径——需按具体查看器验证（未实测） |

---

## 7. 推荐方案与落地路径

### 7.1 推荐（默认）

1. **技术路线：TTF + OFL 1.1**，首选 **Noto Sans SC**（Google Fonts，单文件 17.0 MiB 可变字重，OFL 1.1），备选 **Source Han Sans CN Subset OTF**（单字重 8.4 MB，体积最小，OFL 1.1）。
2. **文本样式**：在 `export_2d.py` 里注册独立样式 `AIS_CJK`（`font="NotoSansSC-Regular.ttf"` 或实际 vendored 文件名），只给含中文的 TEXT/MTEXT 用；或把 `Standard` 的 `font` 换成 OFL CJK TTF（拉丁字形也够用，但会改变全图字体观感，需确认）。
3. **编码**：维持 AC1027（UTF-8），中文直接写 Unicode 字符串；不引入 `\U+XXXX`。
4. **SVG**：继续走 ezdxf SVGBackend（文字转轮廓），对阅读端零字体依赖。
5. **SHX 大字体：不做**。不把 `gbcbig.shx` / `hztxt.shx` 放进仓库、不随产物分发、不写入推荐样式。
6. **LFF：不做**（GPL v2+）。

### 7.2 「字体文件怎么到机器上」的三个选项（需要评审决定）

| 选项 | 做法 | 体积/合规 | 适用 |
|---|---|---|---|
| **O1 仅依赖系统字体（零仓库体积）** | 样式里写死 TTF 文件名（如 `NotoSansSC-Regular.ttf`）；文档声明「需在本机安装 Noto Sans SC / 文泉驿」。当前沙盒已有 `NotoSansCJKkr-Regular.ttf`、`wqy-zenhei.ttc` 可做 CI 兜底 | 0 仓库字节；分发合规零负担 | 最快落地；但用户 Windows 机器/干净 CI 可能没装 |
| **O2 随仓库 vendor 一份 OFL TTF** | 把 `SourceHanSansCN-Regular.otf`（8.4 MB）或 `NotoSansSC[wght].ttf`（17.0 MiB）放进 `assets/fonts/`，附 `OFL.txt`，在 `THIRD_PARTY_NOTICES.md` 记账，并把该目录加入 `ezdxf.options.support_dirs` | 仓库 +8.4–17 MB；OFL 合规（附许可文本、不改字体名） | 出图结果跨机器可复现；需批准（新增文件 + 体积） |
| **O3 运行时子集化 / 下载** | 只保留用到的汉字生成子集 TTF；或运行时按需下载 | 体积待实测；运行时下载需网络与审批 | 后置优化，非首期 |

> 注：本任务明确「不装任何大字体或新依赖」，所以本次三选项都**未执行**，只记录。

### 7.3 下一步代码改动清单（若批准，另开任务）

1. `ais/drawing/export_2d.py`：新增 `CJK_TEXT_STYLE` 常量与样式注册（`doc.styles.add(...)`）；把标题栏/说明/视图名中文文本的 `style` 指到它；`_default_title()` 不再强制 ASCII（保留纯 ASCII 输入不变）；`DrawingOptions` 可加 `cjk_font: str | None` 之类的开关（默认关，保现状）。
2. `summarize_dxf()`：报告 `Standard`/`AIS_CJK` 样式的 `font` 与 `bigfont`，便于读回断言。
3. 测试：用本沙盒已有的 `NotoSansCJKkr-Regular.ttf`（或 vendored 字体）读回断言样式 `font` 非空、TEXT 原文含中文（UTF-8 字节）、SVG 仍 0 个 `<text>`。
4. `THIRD_PARTY_NOTICES.md`（若选 O2）。

### 7.4 已核实 / 未实测 / 未核实清单

- **已核实**：AC1027 UTF-8 与 R2000 `\U+XXXX`（ezdxf 官方文档 + 本地实测）；ezdxf 渲染缺字体静默 tofu、指定 CJK TTF 正常（本地实测）；SVG 转轮廓（本地实测）；OFL 1.1 条款与嵌入/分发规则（OFL 官方文本 + OFL-FAQ）；Noto Sans SC / Source Han Sans 体积与 OFL（GitHub API + LICENSE 抓取）；`gbcbig.shx` 属 AutoCAD 自带简体大字体（Autodesk 帮助/社区）；`hztxt.shx` 非 Autodesk 官方且来源不明（Autodesk 社区帖/论坛帖）；ezdxf 不支持 bigfont（维护者 Discussion #970 + 官方文档）；ezdxf 不支持/不包含 SHX、LFF 为 GPL v2+（ezdxf 官方 Fonts 文档）；LibreCAD 官方包不含中文字体（issue #1838 官方回复）；AutoCAD 缺 SHX 行为（Autodesk KB）；DXF 不可嵌入 TTF（ezdxf Style 文档）。
- **未实测**：字体子集化后的实际体积；PDF 嵌入字体类型细节；FreeCAD/LibreCAD 桌面端打开本仓库 DXF 的中文表现；网页查看器（Autodesk Viewer）实际打开本仓库 DXF 的中文表现；Noto Sans SC / Source Han Sans 下载安装后的实际渲染效果（本次禁装字体，只用沙盒已有的 Noto Sans CJK KR 做了等价验证）；`doc.encoding="gbk"` 在 AutoCAD 老版本的真实打开效果。
- **未核实**：`hztxt.shx` 原作者/机构与授权（知乎/论坛二手）；`gbcbig.shx` SHP 头 `FAW/Autodesk CTC` 字样（论坛二手）；`hztxt.shx` 1.1 MB / 7,027 字（下载站二手）；沙盒里 `NotoSansCJKkr-Regular.ttf` 与 `wqy-zenhei.ttc` 的许可条款（未逐字核对）；第三方在线转换服务（Model Derivative 等）对缺字体 DXF 的具体表现。

---

## 8. 参考链接（2026-12-31 抓取）

**ezdxf（MIT）官方文档与 issue**
- DXF File Encoding：https://ezdxf.readthedocs.io/en/stable/dxfinternals/fileencoding.html
- DXF Unicode Decoder：https://ezdxf.readthedocs.io/en/stable/low_level_tools/dxf_unicode_decoder.html
- Style（STYLE 表项，font / bigfont，DXF 不可嵌入 TTF）：https://ezdxf.readthedocs.io/en/stable/tables/style_table_entry.html
- STYLE Table 结构（组码 3/4）：https://ezdxf.readthedocs.io/en/stable/dxfinternals/tables/style_table.html
- Tutorial for Text：https://ezdxf.readthedocs.io/en/stable/tutorials/text.html
- Fonts（fontManager、不内置字体、LFF=GPL v2+）：https://ezdxf.readthedocs.io/en/stable/tools/fonts.html
- Discussion #970（bigfont 不支持）：https://github.com/mozman/ezdxf/discussions/970
- Issue #402（bigfont 报错、建议改用 TTF）：https://github.com/mozman/ezdxf/issues/402
- Issue #366（R2000 中文变 `\U+XXXX`，设 `doc.encoding="gbk"`）：https://github.com/mozman/ezdxf/issues/366
- Issue #936（Standard 字体不含中文 → 换 unicode TTF）：https://github.com/mozman/ezdxf/issues/936
- Discussion #1143（ezdxf 出 PNG 中文 tofu → 需指定 arialuni.ttf 且系统已装）：https://github.com/mozman/ezdxf/discussions/1143

**字体与许可**
- Noto Sans SC（google/fonts，OFL）：https://github.com/google/fonts/tree/main/ofl/notosanssc
- Source Han Sans（adobe-fonts，2.005R 发布页）：https://github.com/adobe-fonts/source-han-sans/releases/tag/2.005R
- Source Han Sans LICENSE：https://github.com/adobe-fonts/source-han-sans/blob/release/LICENSE.txt
- SIL OFL 1.1 官方文本：https://openfontlicense.org/open-font-license-official-text/
- OFL-FAQ（1.10–1.15 嵌入/分发）：https://openfontlicense.org/ofl-faq/

**AutoCAD / 查看器**
- Autodesk 帮助：Use Text Fonts for International Work（Big Fonts 列表，旧版文档镜像）：https://techshelps.github.io/Acad_aug/WS1a9193826455f5ffa23ce210c4a30acaf-6444.htm
- Autodesk KB：One or more SHX files are missing（替换/文字可能消失）：https://www.autodesk.com/support/technical/article/caas/sfdcarticles/sfdcarticles/AutoCAD-cannot-find-SHX-font.html （curl 返回 403，内容取自搜索摘要）
- Autodesk 社区：AutoCAD 2022 字体库缺失（gbcbig.shx 是自带简体大字体）：https://forums.autodesk.com/t5/autocad-zong-he-zhong-wen-lun-tan/autocad2022ban-ben-zi-ti-ku-que-shi-hen-duo-zi-ti/td-p/10830626
- Autodesk 社区：打开软件提示未找到字体 HZTXT（hztxt 版权不明）：https://forums.autodesk.com/t5/autocad-zong-he-zhong-wen-lun-tan/da-kai-ruan-jian-ti-shi-wei-zhao-dao-zi-ti-hztxt/td-p/10847713
- Autodesk 社区：Autodesk Viewer Missing SHX Fonts：https://forums.autodesk.com/t5/autodesk-viewers-forum/autodesk-viewer-online-autocad-missingshxfonts/td-p/11066803
- 汉字论坛：CAD 单线字体述闻（hztxt 来源、gbcbig 头信息，二手）：https://forum.han-zi.top/d/56-cad-%E5%96%AE%E7%B7%9A%E5%AD%97%E9%AB%94%E8%BF%B0%E8%81%9E
- StackOverflow：SHX font specification and the license of the font files：https://stackoverflow.com/questions/61791982/shx-font-specification-and-the-license-of-the-font-files

**LibreCAD / FreeCAD**
- LibreCAD Wiki Fonts（LFF、官方包缺中文、ttf2lff）：https://dokuwiki.librecad.org/doku.php/community:fonts
- LibreCAD issue #1838（Can not display Chinese words）：https://github.com/LibreCAD/LibreCAD/issues/1838
- LibreCAD issue #957（CJK 字体支持；2.2.2-alpha 起含 WenQuanYi/Noto）：https://github.com/LibreCAD/LibreCAD/issues/957
- LibreCAD issue #1105（TTF/SHX 支持请求）：https://github.com/LibreCAD/LibreCAD/issues/1105
- FreeCAD PR #8862（DXF 文本编码识别修复）：https://github.com/FreeCAD/FreeCAD/pull/8862
- FreeCAD 论坛：DXF 非 ASCII 文本编码与字体（二手）：https://forum.freecad.org/t/how-to-open-dxf-file-containing-either-shift-jis-or-utf-8-foreign-language-text/84385
