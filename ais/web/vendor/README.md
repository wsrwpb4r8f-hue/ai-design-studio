# ais/web/vendor — three.js vendored 挂点（可选，默认不用）

本目录是 **可选的本地 vendored three.js 挂点**。当前 `ais/web/viewer.js` 自带一个零依赖、零 CDN 的
**纯原生 Canvas 2D 软光栅 3D 渲染器**（D1 模块 F 起统一使用；透视投影 + 深度排序三角形 + Lambert /
Blinn-Phong 着色，支持剖切 / 测量 / 线框三模式 / 材质 / 灯光 / 分组 / 选件，并真实加载 STL / OBJ / GLB 与
内置装配演示几何）。初代原生 WebGL STL 预览已由该软光栅后端取代（确定性出图，不依赖 GPU / WebGL 上下文），
`loadStl` / `setWireframe` / `resetView` 旧接口保持兼容。**页面绝不从外网 CDN 加载任何脚本**
（避免断网白屏），也绝不向外部发起任何网络请求。

## 为什么默认不用 three.js

- 本阶段不安装 Node/下载大文件（安装软件 / 下载属审批红线，见 `docs/ARCHITECTURE.md` §13）；
- 内置软光栅渲染器已经覆盖 STL / OBJ / GLB 预览与 D1 的 7 项交互能力，且完全离线；
- Phase 1 M4 验收要求「浏览器可打开预览」，不依赖任何外部资源。

## 如需切换到 three.js（本地 vendored）

1. 把 three.js（MIT 许可，见 `THIRD_PARTY_NOTICES.md`）放到本目录（人工批准下载后）：
   `ais/web/vendor/three.min.js`、`ais/web/vendor/STLLoader.js`（或等价构建）。
2. 在 `ais/web/index.html` 的 `viewer.js` 之前加上本地脚本引用（不要写 https:// CDN 地址）：
   ```html
   <script src="/static/vendor/three.min.js"></script>
   ```
3. 需要时在 `ais/web/viewer.js` 的 `AISViewer` 构造流程里接入本地适配器（与旧 `window.AIS_USE_THREE_RENDERER`
   挂点同思路），并保证适配器抛错时回退到内置软光栅渲染器；右上角「渲染器」标签会显示
   `three.js（本地 vendored）` / `Canvas 2D 软光栅 · 离线`。
