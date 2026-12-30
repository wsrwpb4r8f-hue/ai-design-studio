# ais/web/vendor — three.js vendored 挂点（可选，默认不用）

本目录是 **可选的本地 vendored three.js 挂点**。当前 `ais/web/` 自带一个零依赖、零 CDN 的
原生 WebGL STL 预览器（`/static/viewer.js`），断网也能完整渲染（线框 / 实体着色 / 拖拽旋转 /
滚轮缩放 / 双击重置 / 自动适配包围盒）。**页面绝不从外网 CDN 加载任何脚本**（避免断网白屏）。

## 为什么默认不用 three.js

- 本阶段不安装 Node/下载大文件（安装软件 / 下载属审批红线，见 `docs/ARCHITECTURE.md` §13）；
- 内置原生 WebGL 渲染器已经覆盖 STL 预览所需功能，且完全离线；
- Phase 1 M4 验收要求「浏览器可打开预览」，不依赖任何外部资源。

## 如需切换到 three.js（本地 vendored）

1. 把 three.js（MIT 许可，见 `THIRD_PARTY_NOTICES.md`）放到本目录（人工批准下载后）：
   `ais/web/vendor/three.min.js`、`ais/web/vendor/STLLoader.js`（或等价构建）。
2. 在 `ais/web/index.html` 的 `viewer.js` 之前加上本地脚本引用（不要写 https:// CDN 地址）：
   ```html
   <script src="/static/vendor/three.min.js"></script>
   ```
3. 新增一个本地适配器 `ais/web/vendor/three_adapter.js`，实现并注册：
   ```js
   window.AIS_USE_THREE_RENDERER = function (canvas, viewer) {
     // 用 THREE.WebGLRenderer({canvas}) + OrbitControls + STLLoader 建场景
     return {
       loadMesh: function (meshData) { /* 用 meshData.positions 建 BufferGeometry */ },
       render: function (frame) { /* 可选：接管渲染 */ },
     };
   };
   ```
4. `viewer.js` 的 `AISViewer` 构造函数会检测 `window.AIS_USE_THREE_RENDERER && window.THREE`，
   存在时优先使用该适配器；适配器抛错或未加载时自动回退到内置原生 WebGL 渲染器。
   右上角「渲染器」标签会显示 `three.js（本地 vendored）` / `原生 WebGL · 离线`。
