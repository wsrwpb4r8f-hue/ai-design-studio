/* AI Design Studio — 离线 3D 查看器（viewer.js，D1 模块 F）
 *
 * 零依赖、零 CDN、断网 100% 可用：纯原生 HTML5 Canvas 2D「软光栅」3D 投影渲染器（确定性出图，
 * 不依赖 GPU / WebGL 上下文，因此无头 Chromium 与低配机器上表现一致；上一代原生 WebGL 预览与
 * 可选本地 vendored three.js 挂点已被本软光栅后端取代，接口保持向后兼容）。
 *
 * 能力（D1 模块 F）：
 *   1. 剖切（Section Clipping）：X / Y / Z 轴 + 滑块实时半空间裁剪（Sutherland–Hodgman 真平面裁剪），
 *      开关 + 反转方向；闭合网格自动提取剖面轮廓环，用 even-odd 填充 + 斜线剖面线（带孔环自动挖空），
 *      并画出剖切面参考框与「剖切面 X = ... mm」读数。
 *   2. 测量（Measurement）：画布两点拾取（射线命中表面并自动吸附最近顶点）或预设特征点（整体/选中件
 *      包围盒 X/Y/Z/对角线/最长边），输出真实 mm 数值与 ΔX/ΔY/ΔZ。
 *   3. 线框模式：实体 solid / 线框 wire / 实体+边线 solid-edge（折痕边 + 轮廓边 + 开放边界）。
 *   4. 材质 / 颜色：6 组工程材质预设（铝合金 6061 / 不锈钢 304 / 黄铜 C360 / PLA 塑料 / 哑光黑 / 陶瓷白）
 *      + 自定义 HEX 色值；Phong（Lambert 漫反射 + Blinn-Phong 高光）着色实时更新。
 *   5. 灯光：主光 / 补光 / 环境光强度滑块 + 工作室 / 柔和 / 高对比 预设，实时重着色。
 *   6. 模型分组：按组件 / 零件分组树（展开折叠、组级显示隐藏、隔离、零件级显示隐藏）。
 *   7. 零件选择：画布射线拾取（Möller–Trumbore）+ 列表点选，高亮轮廓边 + 属性面板（名称 / 组 / 材质 /
 *      三角面 / 包围盒 mm / 体积估算 mm³ / 表面积估算 mm²）。
 *
 * 可真实加载的几何来源：STL（二进制 / ASCII）、OBJ（v/f，o/g 分组）、GLB（glTF 2.0 三角网格，节点层级
 * TRS，Y-up→Z-up）、以及内置多零件装配演示几何（11 零件 / 3 组，参数化生成）。
 *
 * 说明：本文件不含任何外部 URL / CDN 引用 / 网络请求；backend.name 旧版为 "webgl" / "canvas2d"，
 * 现统一为确定性软光栅 "softraster"（旧接口 loadStl / setWireframe / resetView 保持兼容）。
 */
(function () {
  "use strict";

  var DEG = Math.PI / 180;
  var FOV_Y = 35 * DEG;
  var NEAR = 0.01;
  var AXIS_INDEX = { x: 0, y: 1, z: 2 };

  // ------------------------------------------------------------------ materials & lighting
  var MATERIALS = [
    { id: "aluminum_6061", nameZh: "铝合金 6061", nameEn: "Aluminum 6061", color: [196, 203, 213], specular: 0.42, shininess: 32, metallic: 0.60 },
    { id: "steel_304", nameZh: "不锈钢 304", nameEn: "Stainless steel 304", color: [166, 174, 186], specular: 0.85, shininess: 70, metallic: 0.92 },
    { id: "brass_c360", nameZh: "黄铜 C360", nameEn: "Brass C360", color: [216, 176, 84], specular: 0.90, shininess: 52, metallic: 0.90 },
    { id: "pla_matte", nameZh: "PLA 塑料", nameEn: "PLA plastic", color: [232, 126, 70], specular: 0.22, shininess: 18, metallic: 0.00 },
    { id: "matte_black", nameZh: "哑光黑", nameEn: "Matte black", color: [58, 62, 70], specular: 0.18, shininess: 16, metallic: 0.15 },
    { id: "ceramic_white", nameZh: "陶瓷白", nameEn: "Ceramic white", color: [234, 235, 238], specular: 0.55, shininess: 44, metallic: 0.00 }
  ];
  var MATERIAL_MAP = {};
  for (var mi = 0; mi < MATERIALS.length; mi++) MATERIAL_MAP[MATERIALS[mi].id] = MATERIALS[mi];

  var LIGHTING_PRESETS = {
    studio: { key: 1.00, fill: 0.35, ambient: 0.30 },
    soft: { key: 0.55, fill: 0.50, ambient: 0.58 },
    contrast: { key: 1.30, fill: 0.06, ambient: 0.10 }
  };
  var LIGHT_DIR_KEY = norm3([0.45, 0.65, 0.85]);
  var LIGHT_DIR_FILL = norm3([-0.62, -0.35, 0.50]);

  var GLB_GROUP_LABELS = {
    base: { id: "base", name: "底座 base" },
    arm: { id: "arm", name: "摆臂 arm" },
    slider: { id: "slider", name: "滑块 slider" },
    bolt: { id: "bolt", name: "紧固件 bolt" }
  };

  // ------------------------------------------------------------------ tiny math
  function clamp(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }
  function norm3(v) {
    var l = Math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]) || 1;
    return [v[0] / l, v[1] / l, v[2] / l];
  }
  function cross3(a, b) { return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]; }
  function dot3(a, b) { return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]; }
  function rgbToHex(c) {
    function h(v) { var s = Math.round(clamp(v, 0, 255)).toString(16); return s.length < 2 ? "0" + s : s; }
    return "#" + h(c[0]) + h(c[1]) + h(c[2]);
  }
  function hexToRgb(hex) {
    if (typeof hex !== "string") return null;
    var m = /^#?([0-9a-fA-F]{6})$/.exec(hex.trim());
    if (!m) return null;
    var n = parseInt(m[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }

  function mat4Mul(a, b) {
    var o = new Array(16);
    for (var c = 0; c < 4; c++) {
      for (var r = 0; r < 4; r++) {
        o[c * 4 + r] = a[0 * 4 + r] * b[c * 4 + 0] + a[1 * 4 + r] * b[c * 4 + 1] + a[2 * 4 + r] * b[c * 4 + 2] + a[3 * 4 + r] * b[c * 4 + 3];
      }
    }
    return o;
  }
  function mat4FromTRS(t, q, s) {
    t = t || [0, 0, 0]; q = q || [0, 0, 0, 1]; s = s || [1, 1, 1];
    var x = q[0], y = q[1], z = q[2], w = q[3];
    var x2 = x + x, y2 = y + y, z2 = z + z;
    var xx = x * x2, xy = x * y2, xz = x * z2, yy = y * y2, yz = y * z2, zz = z * z2, wx = w * x2, wy = w * y2, wz = w * z2;
    return [
      (1 - (yy + zz)) * s[0], (xy + wz) * s[0], (xz - wy) * s[0], 0,
      (xy - wz) * s[1], (1 - (xx + zz)) * s[1], (yz + wx) * s[1], 0,
      (xz + wy) * s[2], (yz - wx) * s[2], (1 - (xx + yy)) * s[2], 0,
      t[0], t[1], t[2], 1
    ];
  }
  function mat4Point(m, x, y, z) {
    return [m[0] * x + m[4] * y + m[8] * z + m[12], m[1] * x + m[5] * y + m[9] * z + m[13], m[2] * x + m[6] * y + m[10] * z + m[14]];
  }

  // ------------------------------------------------------------------ STL parse (binary + ASCII)
  function parseBinaryStl(buffer, dv) {
    var n = dv.getUint32(80, true);
    if (84 + n * 50 !== buffer.byteLength) return null;
    var pos = new Float32Array(n * 9);
    var off = 84;
    for (var i = 0; i < n; i++) {
      off += 12; // stored normal is ignored — recomputed from vertices
      for (var v = 0; v < 9; v++) {
        pos[i * 9 + v] = dv.getFloat32(off, true);
        off += 4;
      }
      off += 2;
    }
    return pos;
  }

  function parseAsciiStl(text) {
    var re = /vertex\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)/g;
    var vals = [];
    var m;
    while ((m = re.exec(text)) !== null) vals.push(parseFloat(m[1]), parseFloat(m[2]), parseFloat(m[3]));
    if (vals.length < 9) return null;
    var tris = Math.floor(vals.length / 9);
    return new Float32Array(vals.slice(0, tris * 9));
  }

  function parseStl(buffer) {
    if (!buffer || buffer.byteLength < 15) throw new Error("STL 数据为空");
    var dv = new DataView(buffer);
    if (buffer.byteLength >= 84) {
      var bin = parseBinaryStl(buffer, dv);
      if (bin && bin.length >= 9) return bin;
    }
    var text = new TextDecoder("utf-8").decode(new Uint8Array(buffer));
    var ascii = parseAsciiStl(text);
    if (ascii && ascii.length >= 9) return ascii;
    throw new Error("无法解析 STL（既不是合法二进制 STL 也不是 ASCII STL）");
  }

  // ------------------------------------------------------------------ OBJ parse (v / f, o / g groups)
  function parseObj(text) {
    var verts = [];
    var groups = {};
    var order = [];
    var cur = "obj";
    var lines = String(text || "").split(/\r?\n/);
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i].trim();
      if (!line || line.charAt(0) === "#") continue;
      var sp = line.indexOf(" ");
      var tag = sp < 0 ? line : line.slice(0, sp);
      var rest = sp < 0 ? "" : line.slice(sp + 1).trim();
      if (tag === "v") {
        var vp = rest.split(/\s+/);
        verts.push(parseFloat(vp[0]), parseFloat(vp[1]), parseFloat(vp[2]));
      } else if (tag === "o" || tag === "g") {
        if (rest) cur = rest;
      } else if (tag === "f") {
        var fp = rest.split(/\s+/);
        var idx = [];
        for (var k = 0; k < fp.length; k++) {
          var vi = parseInt(fp[k].split("/")[0], 10);
          if (!isFinite(vi) || vi === 0) continue;
          idx.push(vi < 0 ? verts.length / 3 + vi : vi - 1);
        }
        if (idx.length < 3) continue;
        var arr = groups[cur];
        if (!arr) { arr = groups[cur] = []; order.push(cur); }
        for (var f = 1; f + 1 < idx.length; f++) {
          var a = idx[0] * 3, b = idx[f] * 3, c = idx[f + 1] * 3;
          if (a < 0 || b < 0 || c < 0 || a + 2 >= verts.length || b + 2 >= verts.length || c + 2 >= verts.length) continue;
          arr.push(verts[a], verts[a + 1], verts[a + 2], verts[b], verts[b + 1], verts[b + 2], verts[c], verts[c + 1], verts[c + 2]);
        }
      }
    }
    var out = [];
    for (var o = 0; o < order.length; o++) {
      var arr2 = groups[order[o]];
      if (arr2 && arr2.length >= 9) out.push({ name: order[o], positions: new Float32Array(arr2) });
    }
    return out;
  }

  // ------------------------------------------------------------------ GLB parse (glTF 2.0, triangles + node TRS)
  function parseGlb(buffer) {
    var dv = new DataView(buffer);
    if (buffer.byteLength < 20 || dv.getUint32(0, true) !== 0x46546C67) throw new Error("不是合法 GLB 文件（缺少 glTF 魔数）");
    var json = null, bin = null, off = 12;
    while (off + 8 <= buffer.byteLength) {
      var clen = dv.getUint32(off, true), ctype = dv.getUint32(off + 4, true), start = off + 8;
      if (ctype === 0x4E4F534A) {
        json = JSON.parse(new TextDecoder("utf-8").decode(new Uint8Array(buffer, start, Math.min(clen, buffer.byteLength - start))));
      } else if (ctype === 0x004E4942) {
        bin = new Uint8Array(buffer, start, Math.min(clen, buffer.byteLength - start));
      }
      off = start + clen;
    }
    if (!json || !bin || !json.meshes) throw new Error("GLB 缺少 JSON / BIN 块或 meshes");
    var COMP_SIZE = { 5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4 };
    var NCOMP = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4, MAT4: 16 };
    function readAccessor(idx) {
      var acc = json.accessors[idx];
      var bv = json.bufferViews[acc.bufferView];
      var ncomp = NCOMP[acc.type] || 1;
      var csize = COMP_SIZE[acc.componentType] || 4;
      var stride = bv.byteStride || ncomp * csize;
      var base = (bv.byteOffset || 0) + (acc.byteOffset || 0);
      var view = new DataView(bin.buffer, bin.byteOffset + base, Math.max(0, bin.byteLength - base));
      var ct = acc.componentType;
      function get(i, c) {
        var o = i * stride + c * csize;
        if (ct === 5126) return view.getFloat32(o, true);
        if (ct === 5125) return view.getUint32(o, true);
        if (ct === 5123) return view.getUint16(o, true);
        if (ct === 5121) return view.getUint8(o);
        if (ct === 5122) return view.getInt16(o, true);
        return view.getInt8(o);
      }
      return { count: acc.count, ncomp: ncomp, get: get };
    }
    var nodes = json.nodes || [];
    var rawParts = [];
    function visit(idx, parent) {
      var node = nodes[idx];
      if (!node) return;
      var local = node.matrix ? node.matrix : mat4FromTRS(node.translation, node.rotation, node.scale);
      var world = mat4Mul(parent, local);
      if (node.mesh !== undefined && json.meshes[node.mesh]) {
        var mesh = json.meshes[node.mesh];
        var out = [];
        var prims = mesh.primitives || [];
        for (var pi = 0; pi < prims.length; pi++) {
          var pr = prims[pi];
          if (pr.mode !== undefined && pr.mode !== 4) continue;
          if (!pr.attributes || pr.attributes.POSITION === undefined) continue;
          var pos = readAccessor(pr.attributes.POSITION);
          var idxAcc = pr.indices !== undefined ? readAccessor(pr.indices) : null;
          var count = idxAcc ? idxAcc.count : pos.count;
          for (var i = 0; i < count; i++) {
            var vi = idxAcc ? idxAcc.get(i, 0) : i;
            var p = mat4Point(world, pos.get(vi, 0), pos.get(vi, 1), pos.get(vi, 2));
            out.push(p[0], p[1], p[2]);
          }
        }
        if (out.length >= 9) rawParts.push({ name: node.name || ("mesh_" + node.mesh), raw: out });
      }
      var kids = node.children || [];
      for (var c = 0; c < kids.length; c++) visit(kids[c], world);
    }
    var identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
    var scene = json.scenes && json.scenes[json.scene || 0];
    if (scene && scene.nodes && scene.nodes.length) {
      for (var r = 0; r < scene.nodes.length; r++) visit(scene.nodes[r], identity);
    } else {
      for (var n = 0; n < nodes.length; n++) visit(n, identity);
    }
    if (!rawParts.length) throw new Error("GLB 中没有可用的三角网格节点");
    // unit heuristic: glTF standard is meters; a < 10 raw diagonal is treated as meters (x1000 → mm)
    var mn = [Infinity, Infinity, Infinity], mx = [-Infinity, -Infinity, -Infinity];
    for (var q = 0; q < rawParts.length; q++) {
      var arr = rawParts[q].raw;
      for (var j = 0; j < arr.length; j += 3) {
        for (var a = 0; a < 3; a++) {
          if (arr[j + a] < mn[a]) mn[a] = arr[j + a];
          if (arr[j + a] > mx[a]) mx[a] = arr[j + a];
        }
      }
    }
    var diag = Math.sqrt(Math.pow(mx[0] - mn[0], 2) + Math.pow(mx[1] - mn[1], 2) + Math.pow(mx[2] - mn[2], 2));
    var unit = diag < 10 ? 1000 : 1;
    var parts = [];
    for (var k = 0; k < rawParts.length; k++) {
      var src = rawParts[k].raw;
      var dst = new Float32Array(src.length);
      // glTF Y-up → viewer Z-up: (x, y, z) -> (x, -z, y) * unit
      for (var t = 0; t < src.length; t += 3) {
        dst[t] = src[t] * unit;
        dst[t + 1] = -src[t + 2] * unit;
        dst[t + 2] = src[t + 1] * unit;
      }
      parts.push({ name: rawParts[k].name, positions: dst });
    }
    return { parts: parts, unit: unit };
  }

  // ------------------------------------------------------------------ procedural geometry (demo assembly)
  function pushTri(out, ax, ay, az, bx, by, bz, cx, cy, cz) { out.push(ax, ay, az, bx, by, bz, cx, cy, cz); }
  function pushQuad(out, ax, ay, az, bx, by, bz, cx, cy, cz, dx, dy, dz) {
    pushTri(out, ax, ay, az, bx, by, bz, cx, cy, cz);
    pushTri(out, ax, ay, az, cx, cy, cz, dx, dy, dz);
  }

  function boxPositions(x0, y0, z0, x1, y1, z1) {
    var o = [];
    pushQuad(o, x1, y0, z0, x1, y1, z0, x1, y1, z1, x1, y0, z1); // +X
    pushQuad(o, x0, y1, z0, x0, y0, z0, x0, y0, z1, x0, y1, z1); // -X
    pushQuad(o, x1, y1, z0, x0, y1, z0, x0, y1, z1, x1, y1, z1); // +Y
    pushQuad(o, x0, y0, z0, x1, y0, z0, x1, y0, z1, x0, y0, z1); // -Y
    pushQuad(o, x0, y0, z1, x1, y0, z1, x1, y1, z1, x0, y1, z1); // +Z
    pushQuad(o, x0, y1, z0, x1, y1, z0, x1, y0, z0, x0, y0, z0); // -Z
    return o;
  }

  function axisBasis(axis) {
    if (axis === "x") return { u: [1, 0, 0], e1: [0, 1, 0], e2: [0, 0, 1] };
    if (axis === "y") return { u: [0, 1, 0], e1: [0, 0, 1], e2: [1, 0, 0] };
    return { u: [0, 0, 1], e1: [1, 0, 0], e2: [0, 1, 0] };
  }
  function ringPoint(c, basis, s, r, k, n) {
    var th = (Math.PI * 2 * k) / n;
    var cs = Math.cos(th) * r, sn = Math.sin(th) * r;
    return [
      c[0] + basis.u[0] * s + basis.e1[0] * cs + basis.e2[0] * sn,
      c[1] + basis.u[1] * s + basis.e1[1] * cs + basis.e2[1] * sn,
      c[2] + basis.u[2] * s + basis.e1[2] * cs + basis.e2[2] * sn
    ];
  }

  function cylinderPositions(axis, c, r, s0, s1, n) {
    var b = axisBasis(axis), o = [];
    var cs0 = [c[0] + b.u[0] * s0, c[1] + b.u[1] * s0, c[2] + b.u[2] * s0];
    var cs1 = [c[0] + b.u[0] * s1, c[1] + b.u[1] * s1, c[2] + b.u[2] * s1];
    for (var k = 0; k < n; k++) {
      var a0 = ringPoint(c, b, s0, r, k, n), a1 = ringPoint(c, b, s0, r, k + 1, n);
      var b0 = ringPoint(c, b, s1, r, k, n), b1 = ringPoint(c, b, s1, r, k + 1, n);
      pushQuad(o, a0[0], a0[1], a0[2], a1[0], a1[1], a1[2], b1[0], b1[1], b1[2], b0[0], b0[1], b0[2]);
      pushTri(o, cs1[0], cs1[1], cs1[2], b0[0], b0[1], b0[2], b1[0], b1[1], b1[2]);
      pushTri(o, cs0[0], cs0[1], cs0[2], a1[0], a1[1], a1[2], a0[0], a0[1], a0[2]);
    }
    return o;
  }

  function tubePositions(axis, c, rOuter, rInner, s0, s1, n) {
    var b = axisBasis(axis), o = [];
    for (var k = 0; k < n; k++) {
      var oa0 = ringPoint(c, b, s0, rOuter, k, n), oa1 = ringPoint(c, b, s0, rOuter, k + 1, n);
      var ob0 = ringPoint(c, b, s1, rOuter, k, n), ob1 = ringPoint(c, b, s1, rOuter, k + 1, n);
      pushQuad(o, oa0[0], oa0[1], oa0[2], oa1[0], oa1[1], oa1[2], ob1[0], ob1[1], ob1[2], ob0[0], ob0[1], ob0[2]); // outer wall
      var ia0 = ringPoint(c, b, s0, rInner, k, n), ia1 = ringPoint(c, b, s0, rInner, k + 1, n);
      var ib0 = ringPoint(c, b, s1, rInner, k, n), ib1 = ringPoint(c, b, s1, rInner, k + 1, n);
      pushQuad(o, ia0[0], ia0[1], ia0[2], ib0[0], ib0[1], ib0[2], ib1[0], ib1[1], ib1[2], ia1[0], ia1[1], ia1[2]); // inner bore (inward)
      pushQuad(o, ib0[0], ib0[1], ib0[2], ob0[0], ob0[1], ob0[2], ob1[0], ob1[1], ob1[2], ib1[0], ib1[1], ib1[2]); // ring cap s1 (+u)
      pushQuad(o, ia0[0], ia0[1], ia0[2], ia1[0], ia1[1], ia1[2], oa1[0], oa1[1], oa1[2], oa0[0], oa0[1], oa0[2]); // ring cap s0 (-u)
    }
    return o;
  }

  function hexBoltPositions(cx, cy, zTop, acrossFlats, headH, shankD, shankLen) {
    var o = [];
    var rc = acrossFlats / Math.sqrt(3);
    var z0 = zTop, z1 = zTop + headH;
    var n = 6;
    for (var k = 0; k < n; k++) {
      var t0 = (Math.PI / 3) * k + Math.PI / 6, t1 = (Math.PI / 3) * (k + 1) + Math.PI / 6;
      var a0x = cx + rc * Math.cos(t0), a0y = cy + rc * Math.sin(t0);
      var a1x = cx + rc * Math.cos(t1), a1y = cy + rc * Math.sin(t1);
      pushQuad(o, a0x, a0y, z0, a1x, a1y, z0, a1x, a1y, z1, a0x, a0y, z1); // side
      pushTri(o, cx, cy, z1, a0x, a0y, z1, a1x, a1y, z1); // top
      pushTri(o, cx, cy, z0, a1x, a1y, z0, a0x, a0y, z0); // bottom
    }
    var sh = cylinderPositions("z", [cx, cy, 0], shankD / 2, zTop - shankLen, zTop, 14);
    for (var i = 0; i < sh.length; i++) o.push(sh[i]);
    return o;
  }

  function concatPositions() {
    var total = 0, a;
    for (a = 0; a < arguments.length; a++) total += arguments[a].length;
    var out = new Float32Array(total), off = 0;
    for (a = 0; a < arguments.length; a++) { out.set(arguments[a], off); off += arguments[a].length; }
    return out;
  }

  function buildDemoAssemblySpecs() {
    var specs = [];
    var Z = 62;
    specs.push({ id: "base_plate", name: "底板 base_plate", groupId: "frame", groupName: "机架", materialId: "aluminum_6061", positions: boxPositions(-100, -65, 0, 100, 65, 12) });
    specs.push({ id: "housing", name: "空心轴承座 housing", groupId: "frame", groupName: "机架", materialId: "steel_304", positions: tubePositions("x", [0, 0, Z], 36, 22, -30, 30, 44) });
    specs.push({ id: "support_left", name: "左支座 support_L", groupId: "frame", groupName: "机架", materialId: "aluminum_6061", positions: boxPositions(-32, -18, 12, -6, 18, 27) });
    specs.push({ id: "support_right", name: "右支座 support_R", groupId: "frame", groupName: "机架", materialId: "aluminum_6061", positions: boxPositions(6, -18, 12, 32, 18, 27) });
    specs.push({
      id: "shaft", name: "阶梯轴 shaft", groupId: "drive", groupName: "传动", materialId: "aluminum_6061",
      positions: concatPositions(
        new Float32Array(cylinderPositions("x", [0, 0, Z], 13, -96, 96, 36)),
        new Float32Array(cylinderPositions("x", [0, 0, Z], 17, -44, -30, 32)),
        new Float32Array(cylinderPositions("x", [0, 0, Z], 17, 30, 44, 32))
      )
    });
    specs.push({ id: "bushing", name: "铜轴套 bushing", groupId: "drive", groupName: "传动", materialId: "brass_c360", positions: tubePositions("x", [0, 0, Z], 21.5, 14.2, -30, 30, 44) });
    specs.push({
      id: "pulley", name: "带轮 pulley", groupId: "drive", groupName: "传动", materialId: "pla_matte",
      positions: concatPositions(
        new Float32Array(cylinderPositions("x", [0, 0, Z], 30, 66, 86, 36)),
        new Float32Array(cylinderPositions("x", [0, 0, Z], 16, 44, 66, 28))
      )
    });
    var boltPos = [[-86, -52], [86, -52], [86, 52], [-86, 52]];
    for (var i = 0; i < boltPos.length; i++) {
      specs.push({
        id: "bolt_" + (i + 1), name: "六角螺栓 M10 #" + (i + 1), groupId: "fasteners", groupName: "紧固件", materialId: "matte_black",
        positions: new Float32Array(hexBoltPositions(boltPos[i][0], boltPos[i][1], 12, 18, 7, 10, 12))
      });
    }
    return specs;
  }

  // ------------------------------------------------------------------ part building
  function buildEdges(pos, triCount, normals) {
    var map = {};
    var edges = [];
    function keyOf(o) { return Math.round(pos[o] * 1e4) + "|" + Math.round(pos[o + 1] * 1e4) + "|" + Math.round(pos[o + 2] * 1e4); }
    for (var t = 0; t < triCount; t++) {
      var o = t * 9;
      var k = [keyOf(o), keyOf(o + 3), keyOf(o + 6)];
      for (var e = 0; e < 3; e++) {
        var i0 = e * 3, i1 = ((e + 1) % 3) * 3;
        var a = k[e], b = k[(e + 1) % 3];
        if (a === b) continue;
        var ek = a < b ? a + "#" + b : b + "#" + a;
        var rec = map[ek];
        if (rec) { rec.t2 = t; }
        else {
          rec = { ax: pos[o + i0], ay: pos[o + i0 + 1], az: pos[o + i0 + 2], bx: pos[o + i1], by: pos[o + i1 + 1], bz: pos[o + i1 + 2], t1: t, t2: -1, crease: true };
          map[ek] = rec;
          edges.push(rec);
        }
      }
    }
    for (var i = 0; i < edges.length; i++) {
      var ed = edges[i];
      if (ed.t2 < 0) { ed.crease = true; continue; }
      var d = normals[ed.t1 * 3] * normals[ed.t2 * 3] + normals[ed.t1 * 3 + 1] * normals[ed.t2 * 3 + 1] + normals[ed.t1 * 3 + 2] * normals[ed.t2 * 3 + 2];
      ed.crease = d < 0.866; // dihedral > 30°
    }
    return edges;
  }

  function buildPart(spec, index) {
    var pos = spec.positions instanceof Float32Array ? spec.positions : new Float32Array(spec.positions);
    var triCount = Math.floor(pos.length / 9);
    var normals = new Float32Array(triCount * 3);
    var centroids = new Float32Array(triCount * 3);
    var min = [Infinity, Infinity, Infinity], max = [-Infinity, -Infinity, -Infinity];
    var area = 0, vol6 = 0;
    for (var t = 0; t < triCount; t++) {
      var o = t * 9;
      var ax = pos[o], ay = pos[o + 1], az = pos[o + 2];
      var bx = pos[o + 3], by = pos[o + 4], bz = pos[o + 5];
      var cx = pos[o + 6], cy = pos[o + 7], cz = pos[o + 8];
      for (var v = 0; v < 9; v += 3) {
        var px = pos[o + v], py = pos[o + v + 1], pz = pos[o + v + 2];
        if (px < min[0]) min[0] = px; if (px > max[0]) max[0] = px;
        if (py < min[1]) min[1] = py; if (py > max[1]) max[1] = py;
        if (pz < min[2]) min[2] = pz; if (pz > max[2]) max[2] = pz;
      }
      var ux = bx - ax, uy = by - ay, uz = bz - az;
      var vx = cx - ax, vy = cy - ay, vz = cz - az;
      var nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      var nl = Math.sqrt(nx * nx + ny * ny + nz * nz) || 1;
      normals[t * 3] = nx / nl; normals[t * 3 + 1] = ny / nl; normals[t * 3 + 2] = nz / nl;
      centroids[t * 3] = (ax + bx + cx) / 3; centroids[t * 3 + 1] = (ay + by + cy) / 3; centroids[t * 3 + 2] = (az + bz + cz) / 3;
      area += 0.5 * nl;
      vol6 += ax * (by * cz - bz * cy) + ay * (bz * cx - bx * cz) + az * (bx * cy - by * cx);
    }
    var size = [max[0] - min[0], max[1] - min[1], max[2] - min[2]];
    var center = [(min[0] + max[0]) / 2, (min[1] + max[1]) / 2, (min[2] + max[2]) / 2];
    var matId = spec.materialId && MATERIAL_MAP[spec.materialId] ? spec.materialId : "aluminum_6061";
    return {
      id: spec.id || ("part_" + index),
      name: spec.name || (spec.id || ("part_" + index)),
      groupId: spec.groupId || "default",
      groupName: spec.groupName || "模型",
      positions: pos, triCount: triCount, normals: normals, centroids: centroids,
      bbox: { min: min, max: max }, size: size, center: center,
      area: area, volume: Math.abs(vol6) / 6,
      edges: buildEdges(pos, triCount, normals),
      materialId: matId, colorOverride: null, visible: true, _clip: null
    };
  }

  // ------------------------------------------------------------------ section cap helpers (plane loops)
  function qkey(p) { return Math.round(p[0] * 1e4) + "_" + Math.round(p[1] * 1e4) + "_" + Math.round(p[2] * 1e4); }

  function chainLoops(segs, ax) {
    var n = segs.length / 2;
    if (!n) return [];
    var adj = {};
    var used = new Uint8Array(n);
    var i;
    for (i = 0; i < n; i++) {
      var ka = qkey(segs[i * 2]), kb = qkey(segs[i * 2 + 1]);
      (adj[ka] = adj[ka] || []).push(i);
      (adj[kb] = adj[kb] || []).push(i);
    }
    var uIdx = (ax + 1) % 3, vIdx = (ax + 2) % 3;
    var loops = [];
    for (var s0 = 0; s0 < n; s0++) {
      if (used[s0]) continue;
      used[s0] = 1;
      var startKey = qkey(segs[s0 * 2]);
      var curKey = qkey(segs[s0 * 2 + 1]);
      var loop = [segs[s0 * 2], segs[s0 * 2 + 1]];
      var closed = false;
      var guard = 0;
      while (guard++ < n + 2) {
        if (curKey === startKey) { closed = true; break; }
        var cand = adj[curKey] || [];
        var next = -1;
        for (var c = 0; c < cand.length; c++) { if (!used[cand[c]]) { next = cand[c]; break; } }
        if (next < 0) break;
        used[next] = 1;
        var pa = segs[next * 2], pb = segs[next * 2 + 1];
        if (qkey(pa) === curKey) { loop.push(pb); curKey = qkey(pb); }
        else { loop.push(pa); curKey = qkey(pa); }
      }
      if (closed && loop.length >= 3) {
        var pts = [];
        for (var j = 0; j < loop.length - 1; j++) pts.push([loop[j][uIdx], loop[j][vIdx]]);
        if (pts.length >= 3) loops.push(pts);
      }
    }
    return loops;
  }

  function polyArea2D(pts) {
    var a = 0;
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i], q = pts[(i + 1) % pts.length];
      a += p[0] * q[1] - q[0] * p[1];
    }
    return a / 2;
  }
  function pointInPoly2D(pt, poly) {
    var inside = false;
    for (var i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      var xi = poly[i][0], yi = poly[i][1], xj = poly[j][0], yj = poly[j][1];
      if (((yi > pt[1]) !== (yj > pt[1])) && (pt[0] < ((xj - xi) * (pt[1] - yi)) / ((yj - yi) || 1e-12) + xi)) inside = !inside;
    }
    return inside;
  }
  function loopsArea(loops) {
    var areas = [], probes = [];
    for (var i = 0; i < loops.length; i++) {
      areas.push(Math.abs(polyArea2D(loops[i])));
      // probe with a loop vertex (band tests on the centroid fail for concentric rings)
      probes.push(loops[i][0]);
    }
    var total = 0;
    for (var k = 0; k < loops.length; k++) {
      var depth = 0;
      for (var q = 0; q < loops.length; q++) { if (q !== k && pointInPoly2D(probes[k], loops[q])) depth++; }
      total += (depth % 2 === 0 ? 1 : -1) * areas[k];
    }
    return Math.max(0, total);
  }

  function computePartClip(part, ax, plane, keepSign) {
    var pos = part.positions, triCount = part.triCount;
    var out = [];
    var state = new Int8Array(triCount);
    var segs = [];
    var uIdx = (ax + 1) % 3, vIdx = (ax + 2) % 3;
    for (var t = 0; t < triCount; t++) {
      var o = t * 9;
      var d0 = keepSign * (pos[o + ax] - plane);
      var d1 = keepSign * (pos[o + 3 + ax] - plane);
      var d2 = keepSign * (pos[o + 6 + ax] - plane);
      if (d0 > 0 && d1 > 0 && d2 > 0) { state[t] = -1; continue; }
      if (d0 <= 0 && d1 <= 0 && d2 <= 0) {
        state[t] = 0;
        out.push(pos[o], pos[o + 1], pos[o + 2], pos[o + 3], pos[o + 4], pos[o + 5], pos[o + 6], pos[o + 7], pos[o + 8]);
        continue;
      }
      state[t] = 1;
      var tri = [
        [pos[o], pos[o + 1], pos[o + 2], d0],
        [pos[o + 3], pos[o + 4], pos[o + 5], d1],
        [pos[o + 6], pos[o + 7], pos[o + 8], d2]
      ];
      var crossPts = [];
      for (var e = 0; e < 3; e++) {
        var A = tri[e], B = tri[(e + 1) % 3];
        if ((A[3] > 0) !== (B[3] > 0)) {
          var tt = A[3] / (A[3] - B[3]);
          crossPts.push([A[0] + (B[0] - A[0]) * tt, A[1] + (B[1] - A[1]) * tt, A[2] + (B[2] - A[2]) * tt]);
        }
      }
      if (crossPts.length === 2) segs.push(crossPts[0], crossPts[1]);
      var poly = [];
      for (var k = 0; k < 3; k++) {
        var P = tri[k], Q = tri[(k + 1) % 3];
        if (P[3] <= 0) poly.push(P);
        if ((P[3] > 0) !== (Q[3] > 0)) {
          var t2 = P[3] / (P[3] - Q[3]);
          poly.push([P[0] + (Q[0] - P[0]) * t2, P[1] + (Q[1] - P[1]) * t2, P[2] + (Q[2] - P[2]) * t2]);
        }
      }
      for (var f = 1; f + 1 < poly.length; f++) {
        out.push(poly[0][0], poly[0][1], poly[0][2], poly[f][0], poly[f][1], poly[f][2], poly[f + 1][0], poly[f + 1][1], poly[f + 1][2]);
      }
    }
    var loops = chainLoops(segs, ax);
    return { tris: new Float32Array(out), count: out.length / 9, state: state, loops: loops, loopCount: loops.length, loopArea: loopsArea(loops), uIdx: uIdx, vIdx: vIdx };
  }

  function clipSegToKept(ed, ax, plane, keepSign) {
    var da = keepSign * ((ax === 0 ? ed.ax : (ax === 1 ? ed.ay : ed.az)) - plane);
    var db = keepSign * ((ax === 0 ? ed.bx : (ax === 1 ? ed.by : ed.bz)) - plane);
    if (da > 0 && db > 0) return null;
    if (da <= 0 && db <= 0) return [ed.ax, ed.ay, ed.az, ed.bx, ed.by, ed.bz];
    var tt = da / (da - db);
    var ix = ed.ax + (ed.bx - ed.ax) * tt, iy = ed.ay + (ed.by - ed.ay) * tt, iz = ed.az + (ed.bz - ed.az) * tt;
    if (da > 0) return [ix, iy, iz, ed.bx, ed.by, ed.bz];
    return [ed.ax, ed.ay, ed.az, ix, iy, iz];
  }

  // ------------------------------------------------------------------ projection & shading helpers
  function projectPoint(cam, x, y, z) {
    var vx = x - cam.eye[0], vy = y - cam.eye[1], vz = z - cam.eye[2];
    var xv = vx * cam.right[0] + vy * cam.right[1] + vz * cam.right[2];
    var yv = vx * cam.up[0] + vy * cam.up[1] + vz * cam.up[2];
    var zv = vx * cam.fwd[0] + vy * cam.fwd[1] + vz * cam.fwd[2];
    var z = zv <= 0.0001 ? 0.0001 : zv;
    var ndcX = xv / (z * cam.tanHalf * cam.aspect);
    var ndcY = yv / (z * cam.tanHalf);
    return [(ndcX * 0.5 + 0.5) * cam.w, (1 - (ndcY * 0.5 + 0.5)) * cam.h, zv];
  }

  // Phong shading: Lambert diffuse (key + fill) + ambient + Blinn-Phong specular; two-sided (normal flipped toward camera)
  function shadeFace(ax, ay, az, bx, by, bz, cx, cy, cz, base, mat, light, eye) {
    var ux = bx - ax, uy = by - ay, uz = bz - az;
    var vx = cx - ax, vy = cy - ay, vz = cz - az;
    var nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
    var nl = Math.sqrt(nx * nx + ny * ny + nz * nz) || 1;
    nx /= nl; ny /= nl; nz /= nl;
    var cxx = (ax + bx + cx) / 3, cyy = (ay + by + cy) / 3, czz = (az + bz + cz) / 3;
    var ex = eye[0] - cxx, ey = eye[1] - cyy, ez = eye[2] - czz;
    var el = Math.sqrt(ex * ex + ey * ey + ez * ez) || 1;
    ex /= el; ey /= el; ez /= el;
    if (nx * ex + ny * ey + nz * ez < 0) { nx = -nx; ny = -ny; nz = -nz; }
    var dKey = Math.max(nx * LIGHT_DIR_KEY[0] + ny * LIGHT_DIR_KEY[1] + nz * LIGHT_DIR_KEY[2], 0);
    var dFill = Math.max(nx * LIGHT_DIR_FILL[0] + ny * LIGHT_DIR_FILL[1] + nz * LIGHT_DIR_FILL[2], 0);
    var hemi = 0.72 + 0.28 * (nz * 0.5 + 0.5);
    var k = light.ambient * hemi + light.key * dKey * 0.86 + light.fill * dFill * 0.55;
    var r = base[0] * k, g = base[1] * k, b = base[2] * k;
    var hx = LIGHT_DIR_KEY[0] + ex, hy = LIGHT_DIR_KEY[1] + ey, hz = LIGHT_DIR_KEY[2] + ez;
    var hl = Math.sqrt(hx * hx + hy * hy + hz * hz) || 1;
    var ndh = Math.max((nx * hx + ny * hy + nz * hz) / hl, 0);
    var spec = Math.pow(ndh, mat.shininess) * mat.specular * (0.30 + 0.70 * light.key);
    var tint = 0.65 + 0.35 * (mat.metallic || 0);
    r += 255 * spec * tint; g += 255 * spec * tint; b += 255 * spec * tint;
    return [clamp(Math.round(r), 0, 255), clamp(Math.round(g), 0, 255), clamp(Math.round(b), 0, 255)];
  }
  function css(c, a) {
    if (a === undefined || a === null) return "rgb(" + c[0] + "," + c[1] + "," + c[2] + ")";
    return "rgba(" + c[0] + "," + c[1] + "," + c[2] + "," + a + ")";
  }
  function mixColor(a, b, t) { return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t]; }

  // ------------------------------------------------------------------ AISViewer
  function AISViewer(canvas) {
    if (!canvas) throw new Error("AISViewer requires a canvas element");
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    if (!this.ctx) throw new Error("Canvas 2D context unavailable");
    this.backend = { name: "softraster" };
    this.parts = [];
    this.groups = [];
    this.sceneBbox = { min: [0, 0, 0], max: [0, 0, 0], size: [0, 0, 0], center: [0, 0, 0] };
    this.radius = 1;
    this.center = [0, 0, 0];
    this.yaw = -0.72;
    this.pitch = 0.56;
    this.dist = 10;
    this.wireframe = false;
    this.shadeMode = "solid";
    this.section = { enabled: false, axis: "x", t: 0.5, flip: false };
    this.lighting = { preset: "studio", key: 1.0, fill: 0.35, ambient: 0.30 };
    this.selectedPartId = null;
    this.measure = { mode: false, preset: "free", p1: null, p2: null, snapped1: false, snapped2: false };
    this.source = { kind: "none", label: "" };
    this.onChange = null;
    this._clipKey = "";
    this._clipInfo = null;
    this._cam = null;
    this._sceneRev = 0;
    this._bindEvents();
    this._resizeObserver = null;
    var self = this;
    if (typeof ResizeObserver !== "undefined") {
      this._resizeObserver = new ResizeObserver(function () { self.render(); });
      this._resizeObserver.observe(canvas);
    }
  }

  AISViewer.prototype._emit = function (type, detail) {
    if (typeof this.onChange === "function") this.onChange(type, detail || null);
  };

  AISViewer.prototype._partById = function (id) {
    for (var i = 0; i < this.parts.length; i++) if (this.parts[i].id === id) return this.parts[i];
    return null;
  };
  AISViewer.prototype._groupById = function (id) {
    for (var i = 0; i < this.groups.length; i++) if (this.groups[i].id === id) return this.groups[i];
    return null;
  };
  AISViewer.prototype._partVisible = function (p) {
    if (!p.visible) return false;
    var g = this._groupById(p.groupId);
    return !g || g.visible !== false;
  };
  AISViewer.prototype._partMaterial = function (p) { return MATERIAL_MAP[p.materialId] || MATERIALS[0]; };
  AISViewer.prototype._partColor = function (p) { return p.colorOverride ? p.colorOverride : this._partMaterial(p).color; };

  AISViewer.prototype._buildGroups = function (parts) {
    var map = {}, list = [];
    for (var i = 0; i < parts.length; i++) {
      var p = parts[i];
      var g = map[p.groupId];
      if (!g) { g = { id: p.groupId, name: p.groupName || p.groupId, collapsed: false, visible: true, parts: [] }; map[p.groupId] = g; list.push(g); }
      g.parts.push(p.id);
    }
    return list;
  };

  AISViewer.prototype._recomputeScene = function () {
    var min = [Infinity, Infinity, Infinity], max = [-Infinity, -Infinity, -Infinity];
    for (var i = 0; i < this.parts.length; i++) {
      var b = this.parts[i].bbox;
      for (var a = 0; a < 3; a++) { if (b.min[a] < min[a]) min[a] = b.min[a]; if (b.max[a] > max[a]) max[a] = b.max[a]; }
    }
    if (!this.parts.length) { min = [0, 0, 0]; max = [0, 0, 0]; }
    var size = [max[0] - min[0], max[1] - min[1], max[2] - min[2]];
    var center = [(min[0] + max[0]) / 2, (min[1] + max[1]) / 2, (min[2] + max[2]) / 2];
    var radius = Math.max(0.5 * Math.sqrt(size[0] * size[0] + size[1] * size[1] + size[2] * size[2]), 1e-3);
    this.sceneBbox = { min: min, max: max, size: size, center: center };
    this.center = center;
    this.radius = radius;
  };

  AISViewer.prototype._loadSpecs = function (specs, meta) {
    var parts = [];
    for (var i = 0; i < specs.length; i++) {
      if (!specs[i].positions || specs[i].positions.length < 9) continue;
      parts.push(buildPart(specs[i], i));
    }
    if (!parts.length) throw new Error("模型不含任何三角面");
    this.parts = parts;
    this.groups = this._buildGroups(parts);
    this.selectedPartId = null;
    this.section = { enabled: false, axis: "x", t: 0.5, flip: false };
    this.measure = { mode: false, preset: "free", p1: null, p2: null, snapped1: false, snapped2: false };
    this.source = meta || { kind: "model", label: "" };
    this._recomputeScene();
    this._sceneRev++;
    this._clipKey = "";
    this._clipInfo = null;
    this.wireframe = this.shadeMode === "wire";
    this.resetView();
    this._emit("scene");
    return this.getSceneInfo();
  };

  AISViewer.prototype.loadStl = function (arrayBuffer, opts) {
    opts = opts || {};
    var positions = parseStl(arrayBuffer);
    return this._loadSpecs([{ id: "stl_part", name: opts.name || "STL 模型", groupId: "model", groupName: opts.groupName || "模型", materialId: opts.materialId || "aluminum_6061", positions: positions }], { kind: "stl", label: opts.label || "STL 模型" });
  };

  AISViewer.prototype.loadObj = function (text, opts) {
    opts = opts || {};
    var raw = parseObj(text);
    if (!raw.length) throw new Error("OBJ 中没有可用的三角面（需要 v / f 记录）");
    var specs = [];
    for (var i = 0; i < raw.length; i++) {
      var nm = raw[i].name || "obj";
      var gid = raw.length === 1 ? "obj" : "obj_" + nm;
      specs.push({ id: "obj_" + i, name: nm, groupId: gid, groupName: raw.length === 1 ? "OBJ 模型" : nm, materialId: opts.materialId || MATERIALS[i % MATERIALS.length].id, positions: raw[i].positions });
    }
    return this._loadSpecs(specs, { kind: "obj", label: "OBJ 模型" });
  };

  AISViewer.prototype.loadGlb = function (arrayBuffer, opts) {
    opts = opts || {};
    var parsed = parseGlb(arrayBuffer);
    var raw = parsed.parts;
    var specs = [];
    for (var i = 0; i < raw.length; i++) {
      var nm = raw[i].name || ("node_" + i);
      var us = nm.indexOf("_");
      var prefix = us > 0 ? nm.slice(0, us) : nm;
      var gm = GLB_GROUP_LABELS[prefix.toLowerCase()] || { id: prefix, name: prefix };
      specs.push({ id: "glb_" + nm, name: nm, groupId: "glb_" + gm.id, groupName: gm.name, materialId: (opts.materials && opts.materials[i]) || MATERIALS[i % MATERIALS.length].id, positions: raw[i].positions });
    }
    return this._loadSpecs(specs, { kind: "glb", label: "GLB 模型（glTF 2.0）", unit: parsed.unit });
  };

  AISViewer.prototype.loadDemoAssembly = function () {
    return this._loadSpecs(buildDemoAssemblySpecs(), { kind: "demo", label: "内置装配演示 · 传动支架组件" });
  };

  AISViewer.prototype.clear = function () {
    this.parts = [];
    this.groups = [];
    this.selectedPartId = null;
    this.measure = { mode: this.measure.mode, preset: "free", p1: null, p2: null, snapped1: false, snapped2: false };
    this.source = { kind: "none", label: "" };
    this._recomputeScene();
    this._sceneRev++;
    this._clipKey = "";
    this._clipInfo = null;
    this.render();
    this._emit("scene");
  };

  // ---------------------------------------------------------------- view / mode
  AISViewer.prototype.resetView = function () {
    this.yaw = -0.72;
    this.pitch = 0.56;
    var w = this.canvas.clientWidth || 1, h = this.canvas.clientHeight || 1;
    var aspect = w / h;
    var fovX = 2 * Math.atan(Math.tan(FOV_Y / 2) * aspect);
    var fov = Math.min(FOV_Y, fovX);
    this.dist = (this.radius / Math.sin(fov / 2)) * 1.12;
    this.render();
  };

  AISViewer.prototype._camera = function (w, h) {
    var center = this.center || [0, 0, 0];
    var cp = Math.cos(this.pitch), sp = Math.sin(this.pitch);
    var eye = [center[0] + this.dist * cp * Math.cos(this.yaw), center[1] + this.dist * cp * Math.sin(this.yaw), center[2] + this.dist * sp];
    var fwd = norm3([center[0] - eye[0], center[1] - eye[1], center[2] - eye[2]]);
    var right = norm3(cross3(fwd, [0, 0, 1]));
    var up = cross3(right, fwd);
    return { eye: eye, fwd: fwd, right: right, up: up, tanHalf: Math.tan(FOV_Y / 2), aspect: w / Math.max(1, h), w: w, h: h };
  };

  AISViewer.prototype.worldToScreen = function (p) {
    var w = this.canvas.clientWidth || 1, h = this.canvas.clientHeight || 1;
    var cam = this._camera(w, h);
    var s = projectPoint(cam, p[0], p[1], p[2]);
    return [s[0], s[1], s[2]];
  };

  AISViewer.prototype.setShadeMode = function (mode) {
    if (mode !== "solid" && mode !== "wire" && mode !== "solid-edge") mode = "solid";
    this.shadeMode = mode;
    this.wireframe = mode === "wire";
    this.render();
    this._emit("shade");
  };
  AISViewer.prototype.getShadeMode = function () { return this.shadeMode; };
  // legacy API kept for backward compatibility with the earlier project/STL flows
  AISViewer.prototype.setWireframe = function (flag) {
    this.setShadeMode(flag ? "wire" : "solid");
  };

  // ---------------------------------------------------------------- section clipping
  AISViewer.prototype.setSection = function (patch) {
    if (patch) {
      if ("enabled" in patch) this.section.enabled = !!patch.enabled;
      if (patch.axis && AXIS_INDEX[patch.axis] !== undefined) this.section.axis = patch.axis;
      if (typeof patch.t === "number" && isFinite(patch.t)) this.section.t = clamp(patch.t, 0, 1);
      if ("flip" in patch) this.section.flip = !!patch.flip;
    }
    this.render();
    this._emit("section");
  };

  AISViewer.prototype.getSection = function () {
    var b = this.sceneBbox;
    var ax = AXIS_INDEX[this.section.axis] || 0;
    var lo = b.min[ax], hi = b.max[ax];
    var plane = lo + (hi - lo) * this.section.t;
    var ci = this._clipInfo && this._clipInfo.enabled ? this._clipInfo : null;
    return {
      enabled: this.section.enabled, axis: this.section.axis, axisIndex: ax, t: this.section.t, flip: this.section.flip,
      plane: plane, min: lo, max: hi, keep: this.section.flip ? ">=" : "<=",
      loops: ci ? ci.loopCount : 0, capArea: ci ? ci.capArea : 0
    };
  };

  AISViewer.prototype._prepareClip = function () {
    var s = this.section;
    var b = this.sceneBbox;
    var ax = AXIS_INDEX[s.axis] || 0;
    var lo = b.min[ax], hi = b.max[ax];
    var plane = lo + (hi - lo) * s.t;
    var keepSign = s.flip ? -1 : 1; // +1: keep coord <= plane; -1: keep coord >= plane
    var normal = [0, 0, 0];
    normal[ax] = s.flip ? -1 : 1; // normal pointing to the removed side
    var info = {
      enabled: !!s.enabled, axis: s.axis, axisIdx: ax, axisIndex: ax, plane: plane, min: lo, max: hi,
      keepSign: keepSign, normal: normal, t: s.t, flip: !!s.flip, loopCount: 0, capArea: 0, hasCaps: false
    };
    if (!info.enabled) { this._clipInfo = info; return info; }
    var key = this._sceneRev + "|" + ax + "|" + plane.toFixed(4) + "|" + (s.flip ? 1 : 0);
    if (this._clipKey === key && this._clipInfo && this._clipInfo.enabled) return this._clipInfo;
    var totalLoops = 0, totalArea = 0;
    for (var i = 0; i < this.parts.length; i++) {
      var c = computePartClip(this.parts[i], ax, plane, keepSign);
      this.parts[i]._clip = c;
      totalLoops += c.loopCount;
      totalArea += c.loopArea;
    }
    info.loopCount = totalLoops;
    info.capArea = totalArea;
    info.hasCaps = totalLoops > 0;
    this._clipKey = key;
    this._clipInfo = info;
    return info;
  };

  // ---------------------------------------------------------------- lighting / materials
  AISViewer.prototype.setLighting = function (patch) {
    var L = this.lighting;
    if (patch) {
      if (patch.preset && LIGHTING_PRESETS[patch.preset]) {
        var pr = LIGHTING_PRESETS[patch.preset];
        L.preset = patch.preset;
        L.key = pr.key; L.fill = pr.fill; L.ambient = pr.ambient;
      } else if (patch.preset) {
        L.preset = patch.preset;
      }
      if (typeof patch.key === "number" && isFinite(patch.key)) { L.key = clamp(patch.key, 0, 2); if (!patch.preset) L.preset = "custom"; }
      if (typeof patch.fill === "number" && isFinite(patch.fill)) { L.fill = clamp(patch.fill, 0, 1.5); if (!patch.preset) L.preset = "custom"; }
      if (typeof patch.ambient === "number" && isFinite(patch.ambient)) { L.ambient = clamp(patch.ambient, 0, 1.5); if (!patch.preset) L.preset = "custom"; }
    }
    this.render();
    this._emit("lighting");
  };
  AISViewer.prototype.getLighting = function () { return { preset: this.lighting.preset, key: this.lighting.key, fill: this.lighting.fill, ambient: this.lighting.ambient }; };

  AISViewer.prototype.getMaterials = function () {
    var out = [];
    for (var i = 0; i < MATERIALS.length; i++) {
      var m = MATERIALS[i];
      out.push({ id: m.id, nameZh: m.nameZh, nameEn: m.nameEn, color: m.color.slice(), colorHex: rgbToHex(m.color), specular: m.specular, shininess: m.shininess, metallic: m.metallic });
    }
    return out;
  };

  AISViewer.prototype.applyMaterial = function (materialId) {
    if (!MATERIAL_MAP[materialId]) return null;
    if (this.selectedPartId) {
      var p = this._partById(this.selectedPartId);
      if (p) { p.materialId = materialId; p.colorOverride = null; }
    } else {
      for (var i = 0; i < this.parts.length; i++) { this.parts[i].materialId = materialId; this.parts[i].colorOverride = null; }
    }
    this.render();
    this._emit("material");
    return this.getSelectedPart() || this.getSceneInfo();
  };

  AISViewer.prototype.applyColor = function (hex) {
    var rgb = hexToRgb(hex);
    if (!rgb) return null;
    if (this.selectedPartId) {
      var p = this._partById(this.selectedPartId);
      if (p) p.colorOverride = rgb;
    } else {
      for (var i = 0; i < this.parts.length; i++) this.parts[i].colorOverride = rgb;
    }
    this.render();
    this._emit("material");
    return this.getSelectedPart() || this.getSceneInfo();
  };

  AISViewer.prototype.setPartMaterial = function (partId, materialId) {
    var p = this._partById(partId);
    if (!p || !MATERIAL_MAP[materialId]) return null;
    p.materialId = materialId;
    p.colorOverride = null;
    this.render();
    this._emit("material");
    return this.getPartInfo(partId);
  };

  AISViewer.prototype.setPartColor = function (partId, hex) {
    var p = this._partById(partId);
    var rgb = hexToRgb(hex);
    if (!p || !rgb) return null;
    p.colorOverride = rgb;
    this.render();
    this._emit("material");
    return this.getPartInfo(partId);
  };

  // ---------------------------------------------------------------- grouping / visibility
  AISViewer.prototype.getGroups = function () {
    var out = [];
    for (var i = 0; i < this.groups.length; i++) {
      var g = this.groups[i];
      out.push({ id: g.id, name: g.name, collapsed: !!g.collapsed, visible: g.visible !== false, partIds: g.parts.slice(), partCount: g.parts.length });
    }
    return out;
  };

  AISViewer.prototype._afterVisChange = function () { this.render(); this._emit("vis"); };

  AISViewer.prototype.setGroupVisible = function (gid, flag) {
    var g = this._groupById(gid);
    if (!g) return;
    g.visible = !!flag;
    this._afterVisChange();
  };
  AISViewer.prototype.toggleGroupVisible = function (gid) {
    var g = this._groupById(gid);
    if (!g) return;
    g.visible = g.visible === false;
    this._afterVisChange();
  };
  AISViewer.prototype.setGroupCollapsed = function (gid, flag) {
    var g = this._groupById(gid);
    if (!g) return;
    g.collapsed = !!flag;
    this._emit("groups");
  };
  AISViewer.prototype.toggleGroupCollapsed = function (gid) {
    var g = this._groupById(gid);
    if (!g) return;
    g.collapsed = !g.collapsed;
    this._emit("groups");
  };
  AISViewer.prototype.isolateGroup = function (gid) {
    if (!this._groupById(gid)) return;
    for (var i = 0; i < this.groups.length; i++) this.groups[i].visible = this.groups[i].id === gid;
    this._afterVisChange();
  };
  AISViewer.prototype.showAll = function () {
    for (var i = 0; i < this.groups.length; i++) this.groups[i].visible = true;
    for (var j = 0; j < this.parts.length; j++) this.parts[j].visible = true;
    this._afterVisChange();
  };
  AISViewer.prototype.setPartVisible = function (pid, flag) {
    var p = this._partById(pid);
    if (!p) return;
    p.visible = !!flag;
    if (p.visible) { var g = this._groupById(p.groupId); if (g && !g.visible && this._visibleCountInGroup(g) === 1) { /* keep group flag as user set */ } }
    this._afterVisChange();
  };
  AISViewer.prototype._visibleCountInGroup = function (g) {
    var n = 0;
    for (var i = 0; i < g.parts.length; i++) { var p = this._partById(g.parts[i]); if (p && p.visible) n++; }
    return n;
  };

  // ---------------------------------------------------------------- selection & attributes
  AISViewer.prototype.selectPart = function (id) {
    if (id && !this._partById(id)) return null;
    this.selectedPartId = id || null;
    this.render();
    this._emit("select");
    return this.getSelectedPart();
  };
  AISViewer.prototype.getSelectedPart = function () { return this.selectedPartId ? this.getPartInfo(this.selectedPartId) : null; };

  AISViewer.prototype.getPartInfo = function (id) {
    var p = this._partById(id);
    if (!p) return null;
    var mat = this._partMaterial(p);
    var color = this._partColor(p);
    var g = this._groupById(p.groupId);
    return {
      id: p.id, name: p.name, groupId: p.groupId, groupName: g ? g.name : p.groupName,
      groupVisible: g ? g.visible !== false : true,
      materialId: p.materialId, materialNameZh: mat.nameZh, materialNameEn: mat.nameEn,
      customColor: !!p.colorOverride, colorHex: rgbToHex(color),
      visible: this._partVisible(p), ownVisible: !!p.visible, selected: this.selectedPartId === p.id,
      triangles: p.triCount, bboxSize: p.size.slice(), bboxMin: p.bbox.min.slice(), bboxMax: p.bbox.max.slice(),
      volume: p.volume, area: p.area
    };
  };

  AISViewer.prototype.getParts = function () {
    var out = [];
    for (var i = 0; i < this.parts.length; i++) out.push(this.getPartInfo(this.parts[i].id));
    return out;
  };

  AISViewer.prototype.getSceneInfo = function () {
    var tris = 0;
    for (var i = 0; i < this.parts.length; i++) tris += this.parts[i].triCount;
    return {
      kind: this.source.kind, label: this.source.label,
      partCount: this.parts.length, groupCount: this.groups.length, triangles: tris,
      bbox: this.sceneBbox.size.slice(), center: this.sceneBbox.center.slice(), radius: this.radius,
      shadeMode: this.shadeMode, lighting: this.getLighting(), section: this.getSection(),
      selectedPartId: this.selectedPartId, measureMode: !!this.measure.mode, measurePreset: this.measure.preset
    };
  };

  // ---------------------------------------------------------------- measurement
  AISViewer.prototype.setMeasureMode = function (flag) {
    this.measure.mode = !!flag;
    this.render();
    this._emit("measure");
  };

  AISViewer.prototype.clearMeasure = function () {
    this.measure.p1 = null;
    this.measure.p2 = null;
    this.measure.snapped1 = false;
    this.measure.snapped2 = false;
    this.render();
    this._emit("measure");
  };

  AISViewer.prototype.setMeasurePreset = function (preset) {
    var m = this.measure;
    m.preset = preset || "free";
    m.p1 = null; m.p2 = null; m.snapped1 = false; m.snapped2 = false;
    var b = this.sceneBbox;
    var p = null;
    if (m.preset === "bbox-x") p = [[b.min[0], b.min[1], b.min[2]], [b.max[0], b.min[1], b.min[2]]];
    else if (m.preset === "bbox-y") p = [[b.min[0], b.min[1], b.min[2]], [b.min[0], b.max[1], b.min[2]]];
    else if (m.preset === "bbox-z") p = [[b.min[0], b.min[1], b.min[2]], [b.min[0], b.min[1], b.max[2]]];
    else if (m.preset === "bbox-diag") p = [[b.min[0], b.min[1], b.min[2]], [b.max[0], b.max[1], b.max[2]]];
    else if (m.preset === "part-diag" || m.preset === "part-max") {
      var part = this._partById(this.selectedPartId);
      if (part) {
        var mn = part.bbox.min, mx = part.bbox.max;
        if (m.preset === "part-diag") p = [[mn[0], mn[1], mn[2]], [mx[0], mx[1], mx[2]]];
        else {
          var dims = [mx[0] - mn[0], mx[1] - mn[1], mx[2] - mn[2]];
          var k = dims[0] >= dims[1] && dims[0] >= dims[2] ? 0 : (dims[1] >= dims[2] ? 1 : 2);
          var q0 = [mn[0], mn[1], mn[2]], q1 = [mn[0], mn[1], mn[2]];
          q1[k] = mx[k];
          p = [q0, q1];
        }
      }
    }
    if (p) { m.p1 = p[0]; m.p2 = p[1]; m.snapped1 = true; m.snapped2 = true; }
    this.render();
    this._emit("measure");
    return this.getMeasure();
  };

  AISViewer.prototype.getMeasure = function () {
    var m = this.measure;
    var res = {
      mode: !!m.mode, preset: m.preset, p1: m.p1 ? m.p1.slice() : null, p2: m.p2 ? m.p2.slice() : null,
      snapped1: !!m.snapped1, snapped2: !!m.snapped2, distance: null, dx: null, dy: null, dz: null,
      unit: "mm", complete: false, error: null
    };
    if (m.p1 && m.p2) {
      res.dx = m.p2[0] - m.p1[0]; res.dy = m.p2[1] - m.p1[1]; res.dz = m.p2[2] - m.p1[2];
      res.distance = Math.sqrt(res.dx * res.dx + res.dy * res.dy + res.dz * res.dz);
      res.complete = true;
    }
    if ((m.preset === "part-diag" || m.preset === "part-max") && !this.selectedPartId) res.error = "no_selection";
    return res;
  };

  AISViewer.prototype._addMeasurePoint = function (pt, snapped) {
    var m = this.measure;
    if (!m.p1 || (m.p1 && m.p2)) { m.p1 = pt.slice(); m.snapped1 = !!snapped; m.p2 = null; m.snapped2 = false; }
    else { m.p2 = pt.slice(); m.snapped2 = !!snapped; }
    this.render();
    this._emit("measure");
  };

  // ---------------------------------------------------------------- ray casting / picking
  AISViewer.prototype._rayAt = function (sx, sy) {
    var w = this.canvas.clientWidth || 1, h = this.canvas.clientHeight || 1;
    var cam = this._camera(w, h);
    var ndcX = (sx / w) * 2 - 1;
    var ndcY = 1 - (sy / h) * 2;
    var dir = norm3([
      cam.fwd[0] + cam.right[0] * (ndcX * cam.tanHalf * cam.aspect) + cam.up[0] * (ndcY * cam.tanHalf),
      cam.fwd[1] + cam.right[1] * (ndcX * cam.tanHalf * cam.aspect) + cam.up[1] * (ndcY * cam.tanHalf),
      cam.fwd[2] + cam.right[2] * (ndcX * cam.tanHalf * cam.aspect) + cam.up[2] * (ndcY * cam.tanHalf)
    ]);
    return { o: cam.eye, d: dir };
  };

  function rayTriangle(ox, oy, oz, dx, dy, dz, ax, ay, az, bx, by, bz, cx, cy, cz) {
    var e1x = bx - ax, e1y = by - ay, e1z = bz - az;
    var e2x = cx - ax, e2y = cy - ay, e2z = cz - az;
    var px = dy * e2z - dz * e2y, py = dz * e2x - dx * e2z, pz = dx * e2y - dy * e2x;
    var det = e1x * px + e1y * py + e1z * pz;
    if (Math.abs(det) < 1e-12) return -1;
    var inv = 1 / det;
    var tx = ox - ax, ty = oy - ay, tz = oz - az;
    var u = (tx * px + ty * py + tz * pz) * inv;
    if (u < -1e-6 || u > 1 + 1e-6) return -1;
    var qx = ty * e1z - tz * e1y, qy = tz * e1x - tx * e1z, qz = tx * e1y - ty * e1x;
    var v = (dx * qx + dy * qy + dz * qz) * inv;
    if (v < -1e-6 || u + v > 1 + 1e-6) return -1;
    var t = (e2x * qx + e2y * qy + e2z * qz) * inv;
    return t > 1e-6 ? t : -1;
  }

  AISViewer.prototype._rayHit = function (sx, sy) {
    var ray = this._rayAt(sx, sy);
    var clipInfo = this.section.enabled ? this._prepareClip() : null;
    var best = null;
    for (var pi = 0; pi < this.parts.length; pi++) {
      var p = this.parts[pi];
      if (!this._partVisible(p)) continue;
      var pos = p.positions;
      for (var t = 0; t < p.triCount; t++) {
        var o = t * 9;
        var tt = rayTriangle(ray.o[0], ray.o[1], ray.o[2], ray.d[0], ray.d[1], ray.d[2],
          pos[o], pos[o + 1], pos[o + 2], pos[o + 3], pos[o + 4], pos[o + 5], pos[o + 6], pos[o + 7], pos[o + 8]);
        if (tt < 0 || (best && tt >= best.t)) continue;
        var hx = ray.o[0] + ray.d[0] * tt, hy = ray.o[1] + ray.d[1] * tt, hz = ray.o[2] + ray.d[2] * tt;
        if (clipInfo) {
          var ax = clipInfo.axisIdx;
          var coord = ax === 0 ? hx : (ax === 1 ? hy : hz);
          if (clipInfo.keepSign * (coord - clipInfo.plane) > 0) continue; // removed side
        }
        best = { t: tt, partId: p.id, point: [hx, hy, hz] };
      }
    }
    return best;
  };

  AISViewer.prototype.pickPartAt = function (sx, sy) {
    var hit = this._rayHit(sx, sy);
    return hit ? hit.partId : null;
  };

  AISViewer.prototype._pickMeasurePoint = function (sx, sy) {
    var hit = this._rayHit(sx, sy);
    if (!hit) return null;
    var w = this.canvas.clientWidth || 1, h = this.canvas.clientHeight || 1;
    var cam = this._camera(w, h);
    var clipInfo = this.section.enabled ? this._clipInfo : null;
    var bestV = null, bestD = 12 * 12;
    for (var pi = 0; pi < this.parts.length; pi++) {
      var p = this.parts[pi];
      if (!this._partVisible(p)) continue;
      var pos = p.positions;
      for (var i = 0; i < pos.length; i += 3) {
        if (clipInfo && clipInfo.enabled) {
          var ax = clipInfo.axisIdx;
          var c = pos[i + ax];
          if (clipInfo.keepSign * (c - clipInfo.plane) > 0) continue;
        }
        var s = projectPoint(cam, pos[i], pos[i + 1], pos[i + 2]);
        if (s[2] <= NEAR) continue;
        var dx = s[0] - sx, dy = s[1] - sy;
        var d2 = dx * dx + dy * dy;
        if (d2 < bestD) { bestD = d2; bestV = [pos[i], pos[i + 1], pos[i + 2]]; }
      }
    }
    if (bestV) return { point: bestV, snapped: true };
    return { point: hit.point, snapped: false };
  };

  // ---------------------------------------------------------------- events
  AISViewer.prototype._localXY = function (clientX, clientY) {
    var r = this.canvas.getBoundingClientRect();
    return [clientX - r.left, clientY - r.top];
  };

  AISViewer.prototype._handleClick = function (clientX, clientY) {
    var xy = this._localXY(clientX, clientY);
    if (this.measure.mode) {
      var pt = this._pickMeasurePoint(xy[0], xy[1]);
      if (pt) this._addMeasurePoint(pt.point, pt.snapped);
      else this._emit("measure_miss");
      return;
    }
    var hit = this.pickPartAt(xy[0], xy[1]);
    this.selectPart(hit || null);
  };

  AISViewer.prototype._bindEvents = function () {
    var self = this;
    var drag = null;
    this.canvas.addEventListener("pointerdown", function (ev) {
      drag = { x: ev.clientX, y: ev.clientY, sx: ev.clientX, sy: ev.clientY, id: ev.pointerId, moved: false };
      try { if (self.canvas.setPointerCapture) self.canvas.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
    });
    this.canvas.addEventListener("pointermove", function (ev) {
      if (!drag || ev.pointerId !== drag.id) return;
      var dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
      drag.x = ev.clientX; drag.y = ev.clientY;
      if (Math.abs(ev.clientX - drag.sx) + Math.abs(ev.clientY - drag.sy) > 3) drag.moved = true;
      if (!drag.moved) return;
      self.yaw -= dx * 0.01;
      self.pitch += dy * 0.01;
      self.pitch = Math.max(-1.45, Math.min(1.45, self.pitch));
      self.render();
    });
    function endDrag(ev) {
      if (!drag || ev.pointerId !== drag.id) return;
      var d = drag;
      drag = null;
      if (!d.moved && ev.type === "pointerup") self._handleClick(ev.clientX, ev.clientY);
    }
    this.canvas.addEventListener("pointerup", endDrag);
    this.canvas.addEventListener("pointercancel", endDrag);
    this.canvas.addEventListener("wheel", function (ev) {
      ev.preventDefault();
      var factor = Math.exp(ev.deltaY * 0.0012);
      var r = self.radius || 1;
      self.dist = Math.max(r * 0.18, Math.min(r * 25, self.dist * factor));
      self.render();
    }, { passive: false });
    this.canvas.addEventListener("dblclick", function () { self.resetView(); });
  };

  // ---------------------------------------------------------------- drawing helpers
  AISViewer.prototype._drawGrid = function (ctx, cam) {
    var b = this.sceneBbox;
    var span = Math.max(b.size[0], b.size[1], 1);
    var extent = span * 1.7;
    var raw = extent / 14;
    var pow = Math.pow(10, Math.floor(Math.log10(raw)));
    var step = pow;
    if (raw / pow >= 5) step = 5 * pow; else if (raw / pow >= 2) step = 2 * pow;
    var half = Math.ceil(extent / 2 / step) * step;
    var cx = b.center[0], cy = b.center[1], z = b.min[2];
    ctx.save();
    ctx.lineWidth = 1;
    ctx.strokeStyle = "rgba(120, 150, 190, 0.16)";
    ctx.beginPath();
    for (var d = -half; d <= half + 1e-6; d += step) {
      var a = projectPoint(cam, cx + d, cy - half, z), b2 = projectPoint(cam, cx + d, cy + half, z);
      if (a[2] > NEAR && b2[2] > NEAR) { ctx.moveTo(a[0], a[1]); ctx.lineTo(b2[0], b2[1]); }
      var c = projectPoint(cam, cx - half, cy + d, z), e = projectPoint(cam, cx + half, cy + d, z);
      if (c[2] > NEAR && e[2] > NEAR) { ctx.moveTo(c[0], c[1]); ctx.lineTo(e[0], e[1]); }
    }
    ctx.stroke();
    ctx.restore();
  };

  AISViewer.prototype._drawAxes = function (ctx, cam) {
    var b = this.sceneBbox;
    var len = Math.max(b.size[0], b.size[1], b.size[2], 1) * 0.18;
    var o = [b.min[0], b.min[1], b.min[2]];
    var axes = [
      { d: [len, 0, 0], c: [236, 92, 92], t: "X" },
      { d: [0, len, 0], c: [86, 208, 120], t: "Y" },
      { d: [0, 0, len], c: [96, 160, 244], t: "Z" }
    ];
    var po = projectPoint(cam, o[0], o[1], o[2]);
    if (po[2] <= NEAR) return;
    ctx.save();
    ctx.lineWidth = 1.6;
    ctx.font = "11px SFMono-Regular, Consolas, Menlo, monospace";
    for (var i = 0; i < 3; i++) {
      var p = projectPoint(cam, o[0] + axes[i].d[0], o[1] + axes[i].d[1], o[2] + axes[i].d[2]);
      if (p[2] <= NEAR) continue;
      ctx.strokeStyle = css(axes[i].c, 0.9);
      ctx.beginPath(); ctx.moveTo(po[0], po[1]); ctx.lineTo(p[0], p[1]); ctx.stroke();
      ctx.fillStyle = css(axes[i].c, 0.95);
      ctx.fillText(axes[i].t, p[0] + 3, p[1] - 2);
    }
    ctx.restore();
  };

  AISViewer.prototype._drawSectionFrame = function (ctx, cam, clip) {
    var b = this.sceneBbox;
    var ax = clip.axisIdx;
    var u = (ax + 1) % 3, v = (ax + 2) % 3;
    var padU = b.size[u] * 0.06 + 1, padV = b.size[v] * 0.06 + 1;
    var corners = [[b.min[u] - padU, b.min[v] - padV], [b.max[u] + padU, b.min[v] - padV], [b.max[u] + padU, b.max[v] + padV], [b.min[u] - padU, b.max[v] + padV]];
    var pts = [];
    for (var i = 0; i < 4; i++) {
      var p3 = [0, 0, 0];
      p3[ax] = clip.plane; p3[u] = corners[i][0]; p3[v] = corners[i][1];
      var s = projectPoint(cam, p3[0], p3[1], p3[2]);
      if (s[2] <= NEAR) return;
      pts.push(s);
    }
    ctx.save();
    ctx.setLineDash([6, 4]);
    ctx.lineWidth = 1.2;
    ctx.strokeStyle = "rgba(255, 179, 71, 0.75)";
    ctx.beginPath();
    ctx.moveTo(pts[0][0], pts[0][1]);
    for (var k = 1; k < 4; k++) ctx.lineTo(pts[k][0], pts[k][1]);
    ctx.closePath();
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.restore();
  };

  function drawTag(ctx, x, y, text, fg, bg) {
    ctx.save();
    ctx.font = "11.5px SFMono-Regular, Consolas, Menlo, monospace";
    var tw = ctx.measureText(text).width;
    var w = tw + 12, h = 20;
    var px = clamp(x - w / 2, 4, Math.max(4, ctx.canvas.width / ((typeof window !== "undefined" && window.devicePixelRatio) || 1) - w - 4));
    var py = clamp(y - h - 6, 4, 4000);
    ctx.fillStyle = bg || "rgba(8, 12, 18, 0.88)";
    ctx.strokeStyle = fg || "#ffd166";
    ctx.lineWidth = 1;
    ctx.beginPath();
    if (ctx.roundRect) { ctx.roundRect(px, py, w, h, 5); } else { ctx.rect(px, py, w, h); }
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = fg || "#ffd166";
    ctx.textBaseline = "middle";
    ctx.fillText(text, px + 6, py + h / 2 + 0.5);
    ctx.restore();
  }

  // ---------------------------------------------------------------- render
  AISViewer.prototype.render = function () {
    var canvas = this.canvas, ctx = this.ctx;
    if (!canvas || !ctx) return;
    var w = canvas.clientWidth || 0, h = canvas.clientHeight || 0;
    if (w < 2 || h < 2) { w = canvas.width || 320; h = canvas.height || 240; }
    var dpr = (typeof window !== "undefined" && window.devicePixelRatio) || 1;
    var pw = Math.max(1, Math.round(w * dpr)), ph = Math.max(1, Math.round(h * dpr));
    if (canvas.width !== pw || canvas.height !== ph) { canvas.width = pw; canvas.height = ph; }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    var bg = ctx.createLinearGradient(0, 0, 0, h);
    bg.addColorStop(0, "#111a27");
    bg.addColorStop(0.55, "#0c131d");
    bg.addColorStop(1, "#070a10");
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, w, h);
    if (!this.parts.length) { this._cam = null; return; }

    var cam = this._camera(w, h);
    this._cam = cam;
    this._drawGrid(ctx, cam);
    this._drawAxes(ctx, cam);
    var clip = this._prepareClip();
    if (clip.enabled) this._drawSectionFrame(ctx, cam, clip);

    var light = this.lighting;
    var items = [];
    var vis = [];
    var i, pi, p;
    for (i = 0; i < this.parts.length; i++) {
      if (this._partVisible(this.parts[i])) vis.push(i);
    }

    // 1) solid / wire triangle items
    for (var vi = 0; vi < vis.length; vi++) {
      pi = vis[vi];
      p = this.parts[pi];
      var base = this._partColor(p);
      var mat = this._partMaterial(p);
      var cp = clip.enabled ? p._clip : null;
      var tris = cp ? cp.tris : p.positions;
      var nTris = cp ? cp.count : p.triCount;
      var isSel = this.selectedPartId === p.id;
      if (this.shadeMode === "wire") {
        var wcol = isSel ? [255, 209, 102] : mixColor(base, [235, 245, 255], 0.35);
        var wcss = css(wcol, isSel ? 1 : 0.82);
        for (var t = 0; t < nTris; t++) {
          var o = t * 9;
          var a = projectPoint(cam, tris[o], tris[o + 1], tris[o + 2]); if (a[2] <= NEAR) continue;
          var b = projectPoint(cam, tris[o + 3], tris[o + 4], tris[o + 5]); if (b[2] <= NEAR) continue;
          var c = projectPoint(cam, tris[o + 6], tris[o + 7], tris[o + 8]); if (c[2] <= NEAR) continue;
          items.push({ k: 0, d: (a[2] + b[2] + c[2]) / 3, ax: a[0], ay: a[1], bx: b[0], by: b[1], cx: c[0], cy: c[1], stroke: wcss, lw: isSel ? 1.5 : 1.0, alpha: 1 });
        }
      } else {
        for (var t2 = 0; t2 < nTris; t2++) {
          var o2 = t2 * 9;
          var a2 = projectPoint(cam, tris[o2], tris[o2 + 1], tris[o2 + 2]); if (a2[2] <= NEAR) continue;
          var b2 = projectPoint(cam, tris[o2 + 3], tris[o2 + 4], tris[o2 + 5]); if (b2[2] <= NEAR) continue;
          var c2 = projectPoint(cam, tris[o2 + 6], tris[o2 + 7], tris[o2 + 8]); if (c2[2] <= NEAR) continue;
          var rgb = shadeFace(tris[o2], tris[o2 + 1], tris[o2 + 2], tris[o2 + 3], tris[o2 + 4], tris[o2 + 5], tris[o2 + 6], tris[o2 + 7], tris[o2 + 8], base, mat, light, cam.eye);
          items.push({ k: 1, d: (a2[2] + b2[2] + c2[2]) / 3, ax: a2[0], ay: a2[1], bx: b2[0], by: b2[1], cx: c2[0], cy: c2[1], fill: css(rgb) });
        }
      }
    }

    // 2) feature edges (solid-edge mode for all visible parts; selection outline for the selected part)
    if (this.shadeMode === "solid-edge" || this.selectedPartId) {
      for (var vj = 0; vj < vis.length; vj++) {
        pi = vis[vj];
        p = this.parts[pi];
        var sel = this.selectedPartId === p.id;
        if (!sel && this.shadeMode !== "solid-edge") continue;
        var facing = new Int8Array(p.triCount);
        var eye = cam.eye;
        for (var ft = 0; ft < p.triCount; ft++) {
          facing[ft] = (p.normals[ft * 3] * (eye[0] - p.centroids[ft * 3]) + p.normals[ft * 3 + 1] * (eye[1] - p.centroids[ft * 3 + 1]) + p.normals[ft * 3 + 2] * (eye[2] - p.centroids[ft * 3 + 2])) > 0 ? 1 : -1;
        }
        var state = clip.enabled && p._clip ? p._clip.state : null;
        var ebase = this._partColor(p);
        var ecol = sel ? "rgba(103, 232, 249, 0.98)" : css(mixColor(ebase, [6, 10, 16], 0.55), 0.9);
        var lw = sel ? 2.4 : 1.1;
        var nudge = this.radius * (sel ? 0.05 : 0.022);
        for (var ei = 0; ei < p.edges.length; ei++) {
          var ed = p.edges[ei];
          if (state) {
            var r1 = state[ed.t1] < 0, r2 = ed.t2 < 0 ? true : state[ed.t2] < 0;
            if (r1 && r2) continue;
          }
          var sil = ed.t2 < 0 || facing[ed.t1] !== facing[ed.t2];
          if (!ed.crease && !sil) continue;
          var seg = state ? clipSegToKept(ed, clip.axisIdx, clip.plane, clip.keepSign) : [ed.ax, ed.ay, ed.az, ed.bx, ed.by, ed.bz];
          if (!seg) continue;
          var pa = projectPoint(cam, seg[0], seg[1], seg[2]); if (pa[2] <= NEAR) continue;
          var pb = projectPoint(cam, seg[3], seg[4], seg[5]); if (pb[2] <= NEAR) continue;
          items.push({ k: 0, d: (pa[2] + pb[2]) / 2 - nudge, ax: pa[0], ay: pa[1], bx: pb[0], by: pb[1], cx: pb[0], cy: pb[1], stroke: ecol, lw: lw, alpha: 1, glow: sel ? 1 : 0 });
        }
      }
    }

    items.sort(function (u, v) { return v.d - u.d; });
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    for (i = 0; i < items.length; i++) {
      var it = items[i];
      if (it.k === 1) {
        ctx.beginPath();
        ctx.moveTo(it.ax, it.ay); ctx.lineTo(it.bx, it.by); ctx.lineTo(it.cx, it.cy); ctx.closePath();
        ctx.fillStyle = it.fill;
        ctx.fill();
      } else {
        ctx.beginPath();
        ctx.moveTo(it.ax, it.ay); ctx.lineTo(it.bx, it.by);
        ctx.strokeStyle = it.stroke;
        if (it.glow) {
          ctx.globalAlpha = 0.26;
          ctx.lineWidth = it.lw * 3;
          ctx.stroke();
        }
        ctx.globalAlpha = it.alpha === undefined ? 1 : it.alpha;
        ctx.lineWidth = it.lw;
        ctx.stroke();
        ctx.globalAlpha = 1;
      }
    }

    // 3) section caps (hatched cross-sections) — only when camera is on the removed side of the plane
    var capLoopsDrawn = 0;
    if (clip.enabled && clip.hasCaps) {
      var planePt = [0, 0, 0];
      planePt[clip.axisIdx] = clip.plane;
      var camSide = (cam.eye[0] - planePt[0]) * clip.normal[0] + (cam.eye[1] - planePt[1]) * clip.normal[1] + (cam.eye[2] - planePt[2]) * clip.normal[2];
      if (camSide > 0) {
        for (var vk = 0; vk < vis.length; vk++) {
          pi = vis[vk];
          p = this.parts[pi];
          var pc = p._clip;
          if (!pc || !pc.loops || !pc.loops.length) continue;
          var path = new Path2D();
          var ok = true;
          var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
          for (var li = 0; li < pc.loops.length && ok; li++) {
            var loop = pc.loops[li];
            for (var lj = 0; lj < loop.length; lj++) {
              var p3 = [0, 0, 0];
              p3[clip.axisIdx] = clip.plane;
              p3[pc.uIdx] = loop[lj][0];
              p3[pc.vIdx] = loop[lj][1];
              var sp = projectPoint(cam, p3[0], p3[1], p3[2]);
              if (sp[2] <= NEAR) { ok = false; break; }
              if (lj === 0) path.moveTo(sp[0], sp[1]); else path.lineTo(sp[0], sp[1]);
              if (sp[0] < minX) minX = sp[0]; if (sp[0] > maxX) maxX = sp[0];
              if (sp[1] < minY) minY = sp[1]; if (sp[1] > maxY) maxY = sp[1];
            }
            path.closePath();
          }
          if (!ok) continue;
          capLoopsDrawn += pc.loops.length;
          var cbase = this._partColor(p);
          var capFill = mixColor(cbase, [255, 176, 84], 0.45);
          var capStroke = this.selectedPartId === p.id ? "rgba(103, 232, 249, 0.98)" : "rgba(255, 179, 71, 0.95)";
          ctx.fillStyle = css(capFill);
          ctx.fill(path, "evenodd");
          ctx.save();
          ctx.clip(path, "evenodd");
          ctx.strokeStyle = "rgba(35, 22, 6, 0.42)";
          ctx.lineWidth = 1;
          ctx.beginPath();
          var hgt = maxY - minY;
          for (var hd = minX - hgt; hd < maxX; hd += 7) {
            ctx.moveTo(hd, maxY);
            ctx.lineTo(hd + hgt, minY);
          }
          ctx.stroke();
          ctx.restore();
          ctx.strokeStyle = capStroke;
          ctx.lineWidth = 1.25;
          ctx.stroke(path);
        }
      }
    }
    this._lastCapLoops = capLoopsDrawn;

    // 4) measurement overlay (always on top)
    this._drawMeasure(ctx, cam);

    // 5) section plane label (on top, top-right corner so it never covers #viewport-stats)
    if (clip.enabled) {
      var lb = "SECTION " + clip.axis.toUpperCase() + " = " + clip.plane.toFixed(2) + " mm";
      ctx.save();
      ctx.font = "12.5px SFMono-Regular, Consolas, Menlo, monospace";
      var ltw = ctx.measureText(lb).width;
      var lwBox = ltw + 16;
      var lbx = Math.max(8, w - lwBox - 12), lby = Math.max(8, h - 24 - 30);
      ctx.fillStyle = "rgba(40, 26, 4, 0.82)";
      ctx.strokeStyle = "rgba(255, 179, 71, 0.8)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.rect(lbx, lby, lwBox, 24);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = "#ffcf8a";
      ctx.textBaseline = "middle";
      ctx.fillText(lb, lbx + 8, lby + 12.5);
      ctx.restore();
    }
  };

  AISViewer.prototype._drawMeasure = function (ctx, cam) {
    var m = this.measure;
    if (!m.p1) return;
    var s1 = projectPoint(cam, m.p1[0], m.p1[1], m.p1[2]);
    if (s1[2] <= NEAR) return;
    var col = "#ffd166";
    ctx.save();
    ctx.lineWidth = 2;
    ctx.strokeStyle = col;
    ctx.fillStyle = col;
    if (m.p2) {
      var s2 = projectPoint(cam, m.p2[0], m.p2[1], m.p2[2]);
      if (s2[2] > NEAR) {
        ctx.beginPath(); ctx.moveTo(s1[0], s1[1]); ctx.lineTo(s2[0], s2[1]); ctx.stroke();
        ctx.beginPath(); ctx.arc(s2[0], s2[1], 4.5, 0, Math.PI * 2); ctx.fill();
        ctx.strokeStyle = "#0b1119"; ctx.lineWidth = 1.5; ctx.stroke();
        ctx.strokeStyle = col; ctx.lineWidth = 2;
        var dx = m.p2[0] - m.p1[0], dy = m.p2[1] - m.p1[1], dz = m.p2[2] - m.p1[2];
        var dist = Math.sqrt(dx * dx + dy * dy + dz * dz);
        drawTag(ctx, (s1[0] + s2[0]) / 2, (s1[1] + s2[1]) / 2, "d = " + dist.toFixed(2) + " mm", "#ffd166", "rgba(10, 14, 20, 0.9)");
        ctx.fillStyle = "rgba(8, 12, 18, 0.9)";
        ctx.strokeStyle = col; ctx.lineWidth = 1;
        ctx.beginPath(); ctx.arc(s2[0], s2[1], 4.5, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      }
    }
    ctx.fillStyle = col;
    ctx.beginPath(); ctx.arc(s1[0], s1[1], 4.5, 0, Math.PI * 2); ctx.fill();
    ctx.strokeStyle = "#0b1119"; ctx.lineWidth = 1.5; ctx.stroke();
    ctx.fillStyle = col;
    ctx.font = "11px SFMono-Regular, Consolas, Menlo, monospace";
    ctx.fillText("P1", s1[0] + 7, s1[1] - 6);
    if (m.p2) {
      var s2b = projectPoint(cam, m.p2[0], m.p2[1], m.p2[2]);
      if (s2b[2] > NEAR) ctx.fillText("P2", s2b[0] + 7, s2b[1] - 6);
    }
    ctx.restore();
  };

  AISViewer.prototype.dispose = function () {
    if (this._resizeObserver) this._resizeObserver.disconnect();
  };

  window.AISViewer = AISViewer;
  window.AIS_VIEWER_BACKEND_DEFAULT = "softraster-stl-obj-glb";
})();
