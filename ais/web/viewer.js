/* AI Design Studio — 离线 STL 3D 预览器 (viewer.js)
 *
 * 零依赖、零 CDN、断网可用：
 *   - 默认后端：原生 WebGL（等角/透视、平面着色 + 双光源 + 地面网格 + 坐标轴三色线）
 *   - 兜底后端：Canvas 2D 软渲染（WebGL 不可用时仍可看线框/等角投影）
 *   - STL 解析：同时支持二进制 STL（84 + 50*n 字节）与 ASCII STL
 *   - 交互：左键拖拽旋转、滚轮缩放、双击重置视角、自动适配包围盒
 *   - 支持线框模式（wireframe toggle）与实体着色模式
 *
 * three.js vendored 挂点（不强依赖，不联网）：
 *   若把 three.js（MIT）与 STLLoader/OrbitControls 放到 ais/web/vendor/ 下，并在 index.html
 *   里以 <script src="/static/vendor/three.min.js"> 方式本地加载（见 vendor/README.md），
 *   可设置 window.AIS_USE_THREE_RENDERER = function (canvas, meshData) { ... return {...} }；
 *   构造 AISViewer 时会优先使用该适配器。默认永远走下面的原生 WebGL 渲染器。
 */
(function () {
  "use strict";

  // ------------------------------------------------------------------ math
  function mat4Identity() {
    return new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]);
  }
  function mat4Multiply(a, b) {
    var out = new Float32Array(16);
    for (var c = 0; c < 4; c++) {
      for (var r = 0; r < 4; r++) {
        out[c * 4 + r] =
          a[0 * 4 + r] * b[c * 4 + 0] +
          a[1 * 4 + r] * b[c * 4 + 1] +
          a[2 * 4 + r] * b[c * 4 + 2] +
          a[3 * 4 + r] * b[c * 4 + 3];
      }
    }
    return out;
  }
  function mat4Perspective(fovy, aspect, near, far) {
    var f = 1.0 / Math.tan(fovy / 2);
    var nf = 1 / (near - far);
    return new Float32Array([
      f / aspect, 0, 0, 0,
      0, f, 0, 0,
      0, 0, (far + near) * nf, -1,
      0, 0, 2 * far * near * nf, 0,
    ]);
  }
  function mat4LookAt(eye, target, up) {
    var zx = eye[0] - target[0], zy = eye[1] - target[1], zz = eye[2] - target[2];
    var zl = Math.hypot(zx, zy, zz) || 1;
    zx /= zl; zy /= zl; zz /= zl;
    var xx = up[1] * zz - up[2] * zy, xy = up[2] * zx - up[0] * zz, xz = up[0] * zy - up[1] * zx;
    var xl = Math.hypot(xx, xy, xz);
    if (xl < 1e-9) { xx = 1; xy = 0; xz = 0; } else { xx /= xl; xy /= xl; xz /= xl; }
    var yx = zy * xz - zz * xy, yy = zz * xx - zx * xz, yz = zx * xy - zy * xx;
    return new Float32Array([
      xx, yx, zx, 0,
      xy, yy, zy, 0,
      xz, yz, zz, 0,
      -(xx * eye[0] + xy * eye[1] + xz * eye[2]),
      -(yx * eye[0] + yy * eye[1] + yz * eye[2]),
      -(zx * eye[0] + zy * eye[1] + zz * eye[2]),
      1,
    ]);
  }

  // ------------------------------------------------------------------ STL parse
  function parseBinaryStl(buffer, dv) {
    var n = dv.getUint32(80, true);
    if (84 + n * 50 !== buffer.byteLength) return null;
    var pos = new Float32Array(n * 9);
    var off = 84;
    for (var i = 0; i < n; i++) {
      off += 12; // skip stored normal — recomputed per-face from vertices
      for (var v = 0; v < 9; v++) {
        pos[i * 9 + v] = dv.getFloat32(off, true);
        off += 4;
      }
      off += 2; // attribute byte count
    }
    return pos;
  }

  function parseAsciiStl(text) {
    var re = /vertex\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)/g;
    var vals = [];
    var m;
    while ((m = re.exec(text)) !== null) {
      vals.push(parseFloat(m[1]), parseFloat(m[2]), parseFloat(m[3]));
    }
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

  // Build solid (pos+normal interleaved), edge lines, bbox.
  function buildMesh(positions) {
    var triCount = positions.length / 9;
    var solid = new Float32Array(triCount * 18); // 6 floats per vertex * 3 verts
    var edges = new Float32Array(triCount * 18); // 3 edges * 2 verts * 3 floats
    var min = [Infinity, Infinity, Infinity];
    var max = [-Infinity, -Infinity, -Infinity];
    for (var t = 0; t < triCount; t++) {
      var o = t * 9;
      var ax = positions[o], ay = positions[o + 1], az = positions[o + 2];
      var bx = positions[o + 3], by = positions[o + 4], bz = positions[o + 5];
      var cx = positions[o + 6], cy = positions[o + 7], cz = positions[o + 8];
      for (var k = 0; k < 3; k++) {
        var px = positions[o + k * 3], py = positions[o + k * 3 + 1], pz = positions[o + k * 3 + 2];
        if (px < min[0]) min[0] = px; if (px > max[0]) max[0] = px;
        if (py < min[1]) min[1] = py; if (py > max[1]) max[1] = py;
        if (pz < min[2]) min[2] = pz; if (pz > max[2]) max[2] = pz;
      }
      var ux = bx - ax, uy = by - ay, uz = bz - az;
      var vx = cx - ax, vy = cy - ay, vz = cz - az;
      var nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      var nl = Math.hypot(nx, ny, nz) || 1;
      nx /= nl; ny /= nl; nz /= nl;
      var so = t * 18;
      solid[so] = ax; solid[so + 1] = ay; solid[so + 2] = az; solid[so + 3] = nx; solid[so + 4] = ny; solid[so + 5] = nz;
      solid[so + 6] = bx; solid[so + 7] = by; solid[so + 8] = bz; solid[so + 9] = nx; solid[so + 10] = ny; solid[so + 11] = nz;
      solid[so + 12] = cx; solid[so + 13] = cy; solid[so + 14] = cz; solid[so + 15] = nx; solid[so + 16] = ny; solid[so + 17] = nz;
      var eo = t * 18;
      edges[eo] = ax; edges[eo + 1] = ay; edges[eo + 2] = az; edges[eo + 3] = bx; edges[eo + 4] = by; edges[eo + 5] = bz;
      edges[eo + 6] = bx; edges[eo + 7] = by; edges[eo + 8] = bz; edges[eo + 9] = cx; edges[eo + 10] = cy; edges[eo + 11] = cz;
      edges[eo + 12] = cx; edges[eo + 13] = cy; edges[eo + 14] = cz; edges[eo + 15] = ax; edges[eo + 16] = ay; edges[eo + 17] = az;
    }
    var center = [(min[0] + max[0]) / 2, (min[1] + max[1]) / 2, (min[2] + max[2]) / 2];
    var size = [max[0] - min[0], max[1] - min[1], max[2] - min[2]];
    var radius = Math.max(0.5 * Math.hypot(size[0], size[1], size[2]), 1e-3);
    return { positions: positions, solid: solid, edges: edges, min: min, max: max, center: center, size: size, radius: radius, triCount: triCount };
  }

  function buildGrid(mesh) {
    // ground grid on the z = min[2] plane
    var span = Math.max(mesh.size[0], mesh.size[1], mesh.size[2], 1) * 1.6;
    var step = Math.pow(10, Math.floor(Math.log10(span / 8)));
    var half = Math.ceil(span / 2 / step) * step;
    var cx = mesh.center[0], cy = mesh.center[1], z = mesh.min[2];
    var linesCount = Math.round((2 * half) / step) + 1;
    var out = [];
    for (var i = 0; i < linesCount; i++) {
      var d = -half + i * step;
      out.push(cx + d, cy - half, z, 0.16, 0.2, 0.27, cx + d, cy + half, z, 0.16, 0.2, 0.27);
      out.push(cx - half, cy + d, z, 0.16, 0.2, 0.27, cx + half, cy + d, z, 0.16, 0.2, 0.27);
    }
    return new Float32Array(out);
  }

  function buildAxes(mesh) {
    var l = Math.max(mesh.size[0], mesh.size[1], mesh.size[2], 1) * 0.22;
    var o = [mesh.min[0], mesh.min[1], mesh.min[2]];
    return new Float32Array([
      o[0], o[1], o[2], 0.98, 0.35, 0.35, o[0] + l, o[1], o[2], 0.98, 0.35, 0.35, // X red
      o[0], o[1], o[2], 0.35, 0.85, 0.45, o[0], o[1] + l, o[2], 0.35, 0.85, 0.45, // Y green
      o[0], o[1], o[2], 0.35, 0.6, 0.98, o[0], o[1], o[2] + l, 0.35, 0.6, 0.98, // Z blue
    ]);
  }

  // ------------------------------------------------------------------ WebGL backend
  var SOLID_VS =
    "attribute vec3 aPos; attribute vec3 aNormal;" +
    "uniform mat4 uMVP; uniform mat4 uModel;" +
    "varying vec3 vN; varying vec3 vWorld;" +
    "void main(){ vN = mat3(uModel) * aNormal; vec4 w = uModel * vec4(aPos,1.0); vWorld = w.xyz; gl_Position = uMVP * vec4(aPos,1.0); }";
  var SOLID_FS =
    "precision mediump float; varying vec3 vN; varying vec3 vWorld; uniform vec3 uColor; uniform vec3 uEye;" +
    "void main(){ vec3 n = normalize(vN); if(!gl_FrontFacing) n = -n;" +
    " vec3 l1 = normalize(vec3(0.45, 0.65, 0.85)); vec3 l2 = normalize(vec3(-0.6, -0.35, 0.5));" +
    " float d = max(dot(n,l1),0.0)*0.72 + max(dot(n,l2),0.0)*0.28;" +
    " vec3 v = normalize(uEye - vWorld); float rim = pow(1.0 - max(dot(n,v),0.0), 2.2)*0.18;" +
    " vec3 c = uColor * (0.24 + 0.76*d) + vec3(0.55,0.75,1.0)*rim;" +
    " gl_FragColor = vec4(c, 1.0); }";
  var LINE_VS =
    "attribute vec3 aPos; attribute vec3 aColor; uniform mat4 uMVP; varying vec3 vC;" +
    "void main(){ vC = aColor; gl_Position = uMVP * vec4(aPos,1.0); }";
  var LINE_FS =
    "precision mediump float; varying vec3 vC; void main(){ gl_FragColor = vec4(vC, 1.0); }";

  function compile(gl, type, src) {
    var sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      throw new Error("WebGL shader compile failed: " + gl.getShaderInfoLog(sh));
    }
    return sh;
  }
  function link(gl, vsSrc, fsSrc) {
    var p = gl.createProgram();
    gl.attachShader(p, compile(gl, gl.VERTEX_SHADER, vsSrc));
    gl.attachShader(p, compile(gl, gl.FRAGMENT_SHADER, fsSrc));
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
      throw new Error("WebGL program link failed: " + gl.getProgramInfoLog(p));
    }
    return p;
  }

  function WebGLBackend(canvas) {
    var gl = canvas.getContext("webgl", { antialias: true, alpha: false }) || canvas.getContext("experimental-webgl");
    if (!gl) return null;
    var solidProg = link(gl, SOLID_VS, SOLID_FS);
    var lineProg = link(gl, LINE_VS, LINE_FS);
    var u = {
      mvp: gl.getUniformLocation(solidProg, "uMVP"),
      model: gl.getUniformLocation(solidProg, "uModel"),
      color: gl.getUniformLocation(solidProg, "uColor"),
      eye: gl.getUniformLocation(solidProg, "uEye"),
      lineMvp: gl.getUniformLocation(lineProg, "uMVP"),
    };
    var buffers = { solid: gl.createBuffer(), edges: gl.createBuffer(), grid: gl.createBuffer(), axes: gl.createBuffer() };
    var counts = { solid: 0, edges: 0, grid: 0, axes: 0 };

    function upload(name, arr) {
      gl.bindBuffer(gl.ARRAY_BUFFER, buffers[name]);
      gl.bufferData(gl.ARRAY_BUFFER, arr, gl.STATIC_DRAW);
    }

    function resize() {
      var dpr = window.devicePixelRatio || 1;
      var w = Math.max(1, Math.floor(canvas.clientWidth * dpr));
      var h = Math.max(1, Math.floor(canvas.clientHeight * dpr));
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
    }

    function draw(view) {
      resize();
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.clearColor(0.055, 0.075, 0.105, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.enable(gl.DEPTH_TEST);
      gl.depthFunc(gl.LEQUAL);

      var mesh = view.mesh;
      var mvp = view.mvp;
      var eye = view.eye;

      // grid + axes (lines)
      gl.useProgram(lineProg);
      gl.uniformMatrix4fv(u.lineMvp, false, mvp);
      function drawLines(buf, count) {
        if (!count) return;
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        var aPos = gl.getAttribLocation(lineProg, "aPos");
        var aColor = gl.getAttribLocation(lineProg, "aColor");
        gl.enableVertexAttribArray(aPos);
        gl.vertexAttribPointer(aPos, 3, gl.FLOAT, false, 24, 0);
        gl.enableVertexAttribArray(aColor);
        gl.vertexAttribPointer(aColor, 3, gl.FLOAT, false, 24, 12);
        gl.drawArrays(gl.LINES, 0, count);
      }
      if (mesh) {
        drawLines(buffers.grid, counts.grid);
        drawLines(buffers.axes, counts.axes);
      }

      if (!mesh) return;
      if (view.wireframe) {
        gl.useProgram(lineProg);
        gl.bindBuffer(gl.ARRAY_BUFFER, buffers.edges);
        var aPosW = gl.getAttribLocation(lineProg, "aPos");
        var aColW = gl.getAttribLocation(lineProg, "aColor");
        gl.enableVertexAttribArray(aPosW);
        gl.vertexAttribPointer(aPosW, 3, gl.FLOAT, false, 24, 0);
        gl.disableVertexAttribArray(aColW);
        gl.vertexAttrib3f(aColW, 0.52, 0.74, 0.98);
        gl.drawArrays(gl.LINES, 0, counts.edges);
        return;
      }

      gl.useProgram(solidProg);
      gl.uniformMatrix4fv(u.mvp, false, mvp);
      gl.uniformMatrix4fv(u.model, false, view.model);
      gl.uniform3f(u.color, 0.47, 0.66, 0.91);
      gl.uniform3f(u.eye, eye[0], eye[1], eye[2]);
      gl.bindBuffer(gl.ARRAY_BUFFER, buffers.solid);
      var aPos = gl.getAttribLocation(solidProg, "aPos");
      var aNormal = gl.getAttribLocation(solidProg, "aNormal");
      gl.enableVertexAttribArray(aPos);
      gl.vertexAttribPointer(aPos, 3, gl.FLOAT, false, 24, 0);
      gl.enableVertexAttribArray(aNormal);
      gl.vertexAttribPointer(aNormal, 3, gl.FLOAT, false, 24, 12);
      gl.drawArrays(gl.TRIANGLES, 0, counts.solid);
    }

    return {
      name: "webgl",
      upload: function (mesh) {
        upload("solid", mesh.solid); counts.solid = mesh.solid.length / 6;
        upload("edges", mesh.edges); counts.edges = mesh.edges.length / 3;
        var grid = buildGrid(mesh);
        upload("grid", grid); counts.grid = grid.length / 6;
        var axes = buildAxes(mesh);
        upload("axes", axes); counts.axes = axes.length / 6;
      },
      draw: draw,
    };
  }

  // ------------------------------------------------------------------ Canvas2D fallback
  function Canvas2DBackend(canvas) {
    var ctx = canvas.getContext("2d");
    if (!ctx) return null;

    function resize() {
      var dpr = window.devicePixelRatio || 1;
      var w = Math.max(1, Math.floor(canvas.clientWidth * dpr));
      var h = Math.max(1, Math.floor(canvas.clientHeight * dpr));
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w; canvas.height = h;
      }
    }
    function draw(view) {
      resize();
      var w = canvas.width, h = canvas.height;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.fillStyle = "#0e131b";
      ctx.fillRect(0, 0, w, h);
      var mesh = view.mesh;
      if (!mesh) return;
      // project world points with view.mvp using software mat4-vec4
      var m = view.mvp;
      function proj(p) {
        var x = p[0], y = p[1], z = p[2];
        var cx = m[0] * x + m[4] * y + m[8] * z + m[12];
        var cy = m[1] * x + m[5] * y + m[9] * z + m[13];
        var cw = m[3] * x + m[7] * y + m[11] * z + m[15];
        if (Math.abs(cw) < 1e-9) cw = 1e-9;
        return [(cx / cw * 0.5 + 0.5) * w, (1 - (cy / cw * 0.5 + 0.5)) * h];
      }
      var pos = mesh.positions;
      var tris = mesh.triCount;
      var order = [];
      var depth = new Float32Array(tris);
      for (var t = 0; t < tris; t++) {
        var o = t * 9;
        var zc = (pos[o + 2] + pos[o + 5] + pos[o + 8]) / 3;
        depth[t] = zc;
        order.push(t);
      }
      order.sort(function (a, b) { return depth[a] - depth[b]; });
      ctx.lineWidth = 1;
      for (var k = 0; k < order.length; k++) {
        var ti = order[k];
        var b = ti * 9;
        var p0 = proj([pos[b], pos[b + 1], pos[b + 2]]);
        var p1 = proj([pos[b + 3], pos[b + 4], pos[b + 5]]);
        var p2 = proj([pos[b + 6], pos[b + 7], pos[b + 8]]);
        if (view.wireframe) {
          ctx.strokeStyle = "rgba(130,190,250,0.75)";
          ctx.beginPath(); ctx.moveTo(p0[0], p0[1]); ctx.lineTo(p1[0], p1[1]); ctx.lineTo(p2[0], p2[1]); ctx.closePath(); ctx.stroke();
        } else {
          var ux = pos[b + 3] - pos[b], uy = pos[b + 4] - pos[b + 1], uz = pos[b + 5] - pos[b + 2];
          var vx = pos[b + 6] - pos[b], vy = pos[b + 7] - pos[b + 1], vz = pos[b + 8] - pos[b + 2];
          var nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
          var nl = Math.hypot(nx, ny, nz) || 1;
          var l = Math.abs((nx * 0.45 + ny * 0.65 + nz * 0.85) / (nl * Math.hypot(0.45, 0.65, 0.85)));
          var shade = Math.round(70 + l * 140);
          ctx.fillStyle = "rgb(" + Math.round(shade * 0.62) + "," + Math.round(shade * 0.82) + "," + Math.round(Math.min(255, shade * 1.05)) + ")";
          ctx.beginPath(); ctx.moveTo(p0[0], p0[1]); ctx.lineTo(p1[0], p1[1]); ctx.lineTo(p2[0], p2[1]); ctx.closePath(); ctx.fill();
        }
      }
    }
    return { name: "canvas2d", upload: function () {}, draw: draw };
  }

  // ------------------------------------------------------------------ AISViewer
  function AISViewer(canvas) {
    if (!canvas) throw new Error("AISViewer requires a canvas element");
    this.canvas = canvas;
    this.mesh = null;
    this.wireframe = false;
    this.yaw = -0.72;
    this.pitch = 0.56;
    this.dist = 10;
    this.backend = null;
    this._vendor = null;
    var self = this;

    // three.js vendored hook (only when explicitly enabled + loaded from local /static/vendor)
    if (typeof window !== "undefined" && typeof window.AIS_USE_THREE_RENDERER === "function" && window.THREE) {
      try {
        this._vendor = window.AIS_USE_THREE_RENDERER(canvas, this);
      } catch (err) {
        if (window.console) console.warn("three.js vendored renderer failed, falling back to native WebGL:", err);
        this._vendor = null;
      }
    }
    if (!this._vendor) {
      var glb = WebGLBackend(canvas);
      this.backend = glb || Canvas2DBackend(canvas);
    } else {
      this.backend = { name: "three-vendored", upload: function () {}, draw: function () {} };
    }
    this._bindEvents();
    this._resizeObserver = null;
    if (typeof ResizeObserver !== "undefined") {
      this._resizeObserver = new ResizeObserver(function () { self.render(); });
      this._resizeObserver.observe(canvas);
    }
  }

  AISViewer.prototype._bindEvents = function () {
    var self = this;
    var drag = null;
    this.canvas.addEventListener("pointerdown", function (ev) {
      drag = { x: ev.clientX, y: ev.clientY, id: ev.pointerId };
      if (self.canvas.setPointerCapture) self.canvas.setPointerCapture(ev.pointerId);
    });
    this.canvas.addEventListener("pointermove", function (ev) {
      if (!drag || ev.pointerId !== drag.id) return;
      var dx = ev.clientX - drag.x;
      var dy = ev.clientY - drag.y;
      drag.x = ev.clientX; drag.y = ev.clientY;
      self.yaw -= dx * 0.01;
      self.pitch += dy * 0.01;
      self.pitch = Math.max(-1.5, Math.min(1.5, self.pitch));
      self.render();
    });
    function endDrag(ev) {
      if (drag && ev.pointerId === drag.id) drag = null;
    }
    this.canvas.addEventListener("pointerup", endDrag);
    this.canvas.addEventListener("pointercancel", endDrag);
    this.canvas.addEventListener("wheel", function (ev) {
      ev.preventDefault();
      var factor = Math.exp(ev.deltaY * 0.0012);
      var r = self.mesh ? self.mesh.radius : 1;
      self.dist = Math.max(r * 0.18, Math.min(r * 25, self.dist * factor));
      self.render();
    }, { passive: false });
    this.canvas.addEventListener("dblclick", function () { self.resetView(); });
  };

  AISViewer.prototype.loadStl = function (arrayBuffer) {
    var positions = parseStl(arrayBuffer);
    this.mesh = buildMesh(positions);
    this.backend.upload(this.mesh);
    if (this._vendor && this._vendor.loadMesh) this._vendor.loadMesh(this.mesh);
    this.resetView();
    return { triangles: this.mesh.triCount, bbox: this.mesh.size, center: this.mesh.center };
  };

  AISViewer.prototype.clear = function () {
    this.mesh = null;
    this.render();
  };

  AISViewer.prototype.setWireframe = function (flag) {
    this.wireframe = !!flag;
    this.render();
  };

  AISViewer.prototype.resetView = function () {
    this.yaw = -0.72;
    this.pitch = 0.56;
    if (this.mesh) {
      // fit the bounding sphere into a 35° vertical FOV
      this.dist = (this.mesh.radius / Math.sin((35 * Math.PI) / 180 / 2)) * 1.08;
    } else {
      this.dist = 10;
    }
    this.render();
  };

  AISViewer.prototype._camera = function () {
    var center = this.mesh ? this.mesh.center : [0, 0, 0];
    var cp = Math.cos(this.pitch), sp = Math.sin(this.pitch);
    var eye = [
      center[0] + this.dist * cp * Math.cos(this.yaw),
      center[1] + this.dist * cp * Math.sin(this.yaw),
      center[2] + this.dist * sp,
    ];
    var aspect = this.canvas.width / Math.max(1, this.canvas.height);
    var near = Math.max(this.dist * 0.01, 0.01);
    var far = this.dist * 50 + 100;
    var proj = mat4Perspective((35 * Math.PI) / 180, aspect, near, far);
    var view = mat4LookAt(eye, center, [0, 0, 1]);
    return { eye: eye, mvp: mat4Multiply(proj, view), model: mat4Identity() };
  };

  AISViewer.prototype.render = function () {
    var cam = this._camera();
    var frame = { mesh: this.mesh, wireframe: this.wireframe, mvp: cam.mvp, model: cam.model, eye: cam.eye };
    this.backend.draw(frame);
    if (this._vendor && this._vendor.render) this._vendor.render(frame);
  };

  AISViewer.prototype.dispose = function () {
    if (this._resizeObserver) this._resizeObserver.disconnect();
  };

  window.AISViewer = AISViewer;
  window.AIS_VIEWER_BACKEND_DEFAULT = "webgl-stl";
})();
