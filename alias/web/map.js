// GraphView: a small 2D force-directed graph on <canvas>. No dependencies.
// Nodes: {id, type, label, flags[], distance}. Edges: {source, target, kind}.
(function () {
  "use strict";

  const TYPE_COLORS = {
    project: "#f0b429", step: "#e3a008", conversation: "#3fb6ff", note: "#7ee787",
    transcript: "#4b8f6a", artifact: "#d2a8ff", rea_target: "#ff9f6b", campaign: "#7ee787",
  };
  const EDGE_COLORS = {
    recalled: "#3fb6ff", read: "#3fb6ff", wrote: "#7ee787", produced: "#d2a8ff",
    links_to: "#8b949e", captured_as: "#4b8f6a", has_step: "#e3a008", has_chat: "#e3a008",
    blocks: "#f85149", investigates: "#ff9f6b", campaign_of: "#7ee787", survey: "#7ee787", engine: "#7ee787",
    investigates_system: "#7ee787", built_from: "#7ee787", answers: "#d2a8ff", amends_spec: "#d2a8ff",
  };
  const RADIUS = { project: 13, step: 8, conversation: 9, note: 8, transcript: 6, artifact: 7, rea_target: 11, campaign: 14 };
  const uiZoom = () => parseFloat(getComputedStyle(document.body).zoom) || 1;     // Settings > Layout > UI scale

  class GraphView {
    constructor(canvas) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.nodes = []; this.edges = []; this.byId = {};
      this.scale = 1; this.ox = 0; this.oy = 0;
      this.selected = null; this.hover = null;
      this.alpha = 0; this.onSelect = null; this.onOpen = null;
      this.hidden = new Set();
      this._bind();
      new ResizeObserver(() => this._resize()).observe(canvas.parentElement);
      this._resize();
    }

    setData(data) {
      const old = this.byId;
      this.nodes = data.nodes.map(n => ({ ...n, x: old[n.id]?.x, y: old[n.id]?.y, vx: 0, vy: 0 }));
      this.byId = Object.fromEntries(this.nodes.map(n => [n.id, n]));
      this.edges = data.edges.filter(e => this.byId[e.source] && this.byId[e.target])
        .map(e => ({ ...e, s: this.byId[e.source], t: this.byId[e.target] }));
      this.degree = {};
      for (const e of this.edges) { this.degree[e.source] = (this.degree[e.source] || 0) + 1; this.degree[e.target] = (this.degree[e.target] || 0) + 1; }
      const focus = data.focus && this.byId[data.focus];
      this.nodes.forEach((n, i) => {
        if (n.x === undefined) {
          const ang = (i / this.nodes.length) * Math.PI * 2 + Math.random() * 0.5;
          const r = n === focus ? 0 : 80 + (n.distance || 1) * 90 + Math.random() * 40;
          n.x = Math.cos(ang) * r; n.y = Math.sin(ang) * r;
        }
      });
      if (focus) { focus.x = 0; focus.y = 0; focus.fixed = true; }
      this.selected = focus || (this.selected && this.byId[this.selected.id]) || null;
      this.ox = this.w / 2; this.oy = this.h / 2; this.scale = 1;
      this.alpha = 1;
      this._run();
    }

    setHiddenTypes(types) { this.hidden = new Set(types); this._draw(); }
    visible(n) { return !this.hidden.has(n.type); }

    select(id) {
      this.selected = this.byId[id] || null;
      if (this.onSelect) this.onSelect(this.selected);
      this._draw();
    }

    neighborsOf(node) {
      return this.edges.filter(e => e.s === node || e.t === node)
        .map(e => ({ kind: e.kind, outgoing: e.s === node, other: e.s === node ? e.t : e.s }));
    }

    // ---------------------------------------------------------------- physics
    _tick() {
      const ns = this.nodes, k = 4200, rest = 95;
      for (let i = 0; i < ns.length; i++) {
        const a = ns[i];
        for (let j = i + 1; j < ns.length; j++) {
          const b = ns[j];
          let dx = a.x - b.x, dy = a.y - b.y, d2 = dx * dx + dy * dy || 0.01;
          if (d2 > 250000) continue;
          const f = k / d2, d = Math.sqrt(d2);
          dx /= d; dy /= d;
          a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
        }
      }
      for (const e of this.edges) {
        const dx = e.t.x - e.s.x, dy = e.t.y - e.s.y, d = Math.sqrt(dx * dx + dy * dy) || 0.01;
        const f = (d - rest) * 0.04;
        const fx = dx / d * f, fy = dy / d * f;
        e.s.vx += fx; e.s.vy += fy; e.t.vx -= fx; e.t.vy -= fy;
      }
      for (const n of ns) {
        n.vx -= n.x * 0.006; n.vy -= n.y * 0.006;
        if (n.fixed || n === this.dragging) { n.vx = n.vy = 0; continue; }
        n.vx *= 0.82; n.vy *= 0.82;
        n.x += Math.max(-30, Math.min(30, n.vx * this.alpha));
        n.y += Math.max(-30, Math.min(30, n.vy * this.alpha));
      }
      this.alpha *= 0.985;
    }

    _run() {
      if (this._running) return;
      this._running = true;
      const step = () => {
        for (let i = 0; i < 3; i++) this._tick();
        this._draw();
        if (this.alpha > 0.03 || this.dragging) requestAnimationFrame(step); else this._running = false;
      };
      requestAnimationFrame(step);
    }

    // ---------------------------------------------------------------- drawing
    _resize() {
      // CSS px (clientWidth ignores the UI-scale zoom); the backing store adds the zoom for sharpness.
      const box = this.canvas.parentElement;
      const dpr = (window.devicePixelRatio || 1) * uiZoom();
      const firstSize = !this.w;
      this.w = box.clientWidth; this.h = box.clientHeight;
      this.canvas.width = this.w * dpr; this.canvas.height = this.h * dpr;
      this.canvas.style.width = this.w + "px"; this.canvas.style.height = this.h + "px";
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      if (firstSize) { this.ox = this.w / 2; this.oy = this.h / 2; }
      this._draw();
    }

    _toScreen(n) { return [n.x * this.scale + this.ox, n.y * this.scale + this.oy]; }

    _draw() {
      const c = this.ctx, css = getComputedStyle(document.documentElement);
      c.clearRect(0, 0, this.w, this.h);
      const sel = this.selected;
      const near = new Set(sel ? this.neighborsOf(sel).map(x => x.other.id).concat([sel.id]) : []);
      for (const e of this.edges) {
        if (!this.visible(e.s) || !this.visible(e.t)) continue;
        const [x1, y1] = this._toScreen(e.s), [x2, y2] = this._toScreen(e.t);
        const lit = sel && (e.s === sel || e.t === sel);
        c.strokeStyle = EDGE_COLORS[e.kind] || "#8b949e";
        c.globalAlpha = sel ? (lit ? 0.95 : 0.12) : 0.45;
        c.lineWidth = lit ? 2 : 1;
        c.beginPath(); c.moveTo(x1, y1); c.lineTo(x2, y2); c.stroke();
        // arrow head at the target
        const ang = Math.atan2(y2 - y1, x2 - x1), r = (RADIUS[e.t.type] || 7) * this.scale + 2;
        const ax = x2 - Math.cos(ang) * r, ay = y2 - Math.sin(ang) * r;
        c.beginPath(); c.moveTo(ax, ay);
        c.lineTo(ax - Math.cos(ang - 0.4) * 7, ay - Math.sin(ang - 0.4) * 7);
        c.lineTo(ax - Math.cos(ang + 0.4) * 7, ay - Math.sin(ang + 0.4) * 7);
        c.closePath(); c.fillStyle = c.strokeStyle; c.fill();
      }
      c.globalAlpha = 1;
      const text = css.getPropertyValue("--text").trim() || "#e6edf3";
      c.font = `${12 * Math.min(1.2, Math.max(0.85, this.scale))}px Segoe UI, sans-serif`;
      for (const n of this.nodes) {
        if (!this.visible(n)) continue;
        const [x, y] = this._toScreen(n);
        const r = ((RADIUS[n.type] || 7) + Math.min(6, (this.degree[n.id] || 0) * 0.6)) * this.scale;
        c.globalAlpha = sel && !near.has(n.id) ? 0.3 : 1;
        c.beginPath(); c.arc(x, y, r, 0, Math.PI * 2);
        c.fillStyle = TYPE_COLORS[n.type] || "#8b949e"; c.fill();
        const ring = n.flags.includes("failed") ? "#ff6b6b" : n.flags.includes("stale") ? "#f0b429"
          : n.flags.includes("orphan") ? "#8b949e" : null;
        if (ring) {
          c.setLineDash(n.flags.includes("failed") ? [] : [3, 3]);
          c.strokeStyle = ring; c.lineWidth = 2.5;
          c.beginPath(); c.arc(x, y, r + 3, 0, Math.PI * 2); c.stroke(); c.setLineDash([]);
        }
        if (n.flags.includes("ai_written")) {
          c.beginPath(); c.arc(x + r * 0.75, y - r * 0.75, 2.5, 0, Math.PI * 2); c.fillStyle = text; c.fill();
        }
        if (n === sel || n === this.hover) {
          c.strokeStyle = text; c.lineWidth = 2;
          c.beginPath(); c.arc(x, y, r + 1.5, 0, Math.PI * 2); c.stroke();
        }
        if (this.scale > 0.75 || n === sel || n === this.hover || n.distance === 0 || near.has(n.id)) {
          const label = n.label.length > 30 ? n.label.slice(0, 29) + "…" : n.label;
          c.fillStyle = text;
          c.fillText(label, x + r + 4, y + 4);
        }
      }
      c.globalAlpha = 1;
    }

    // ---------------------------------------------------------------- input
    _hit(mx, my) {
      for (let i = this.nodes.length - 1; i >= 0; i--) {
        const n = this.nodes[i];
        if (!this.visible(n)) continue;
        const [x, y] = this._toScreen(n);
        const r = ((RADIUS[n.type] || 7) + 4) * this.scale + 3;
        if ((mx - x) ** 2 + (my - y) ** 2 <= r * r) return n;
      }
      return null;
    }

    _bind() {
      const cv = this.canvas;
      let down = null, moved = false;
      const pos = (e) => {               // pointer in CSS px of the canvas (Settings > UI scale zooms the page)
        const r = cv.getBoundingClientRect(), z = uiZoom();
        return [(e.clientX - r.left) / z, (e.clientY - r.top) / z];
      };
      cv.addEventListener("mousedown", (e) => {
        const [mx, my] = pos(e);
        const n = this._hit(mx, my);
        down = { mx, my, ox: this.ox, oy: this.oy, node: n };
        moved = false;
        if (n) { this.dragging = n; this.alpha = Math.max(this.alpha, 0.3); this._run(); }
      });
      window.addEventListener("mousemove", (e) => {
        const [mx, my] = pos(e);
        if (!down) {
          const h = this._hit(mx, my);
          if (h !== this.hover) { this.hover = h; cv.style.cursor = h ? "pointer" : "grab"; this._draw(); }
          return;
        }
        if (Math.abs(mx - down.mx) + Math.abs(my - down.my) > 3) moved = true;
        if (down.node) {
          down.node.x = (mx - this.ox) / this.scale; down.node.y = (my - this.oy) / this.scale;
          down.node.fixed = true;
        } else {
          this.ox = down.ox + (mx - down.mx); this.oy = down.oy + (my - down.my); this._draw();
        }
      });
      window.addEventListener("mouseup", () => {
        if (down && !moved) this.select(down.node ? down.node.id : null);
        if (down && down.node && !moved && down.node.distance !== 0) down.node.fixed = false;
        down = null; this.dragging = null;
      });
      cv.addEventListener("dblclick", (e) => {
        const [mx, my] = pos(e);
        const n = this._hit(mx, my);
        if (n && this.onOpen) this.onOpen(n);
      });
      cv.addEventListener("wheel", (e) => {
        e.preventDefault();
        const [mx, my] = pos(e);
        const f = Math.exp(-e.deltaY * 0.0015);
        const ns = Math.max(0.2, Math.min(4, this.scale * f));
        this.ox = mx - (mx - this.ox) * (ns / this.scale);
        this.oy = my - (my - this.oy) * (ns / this.scale);
        this.scale = ns;
        this._draw();
      }, { passive: false });
    }
  }

  GraphView.TYPE_COLORS = TYPE_COLORS;
  GraphView.EDGE_COLORS = EDGE_COLORS;
  window.GraphView = GraphView;
})();
