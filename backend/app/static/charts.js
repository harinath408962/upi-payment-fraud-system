/**
 * Zero-dependency interactive SVG chart library for UPI Financial Analytics.
 * Supports light/dark themes via CSS custom properties, dynamic tooltips,
 * responsive viewBox scaling, empty states, and INR / count formatting.
 */
(function (global) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";

  function el(tag, attrs = {}, parent = null) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [key, val] of Object.entries(attrs)) {
      if (val !== null && val !== undefined) {
        node.setAttribute(key, String(val));
      }
    }
    if (parent) parent.appendChild(node);
    return node;
  }

  function clear(container) {
    if (container) container.replaceChildren();
  }

  function showEmpty(container, message = "No data available for the selected filters") {
    clear(container);
    const wrap = document.createElement("div");
    wrap.className = "chart-empty";
    wrap.textContent = message;
    container.appendChild(wrap);
  }

  // Shared floating tooltip singleton
  let tooltipEl = null;
  function getTooltip() {
    if (!tooltipEl) {
      tooltipEl = document.createElement("div");
      tooltipEl.className = "chart-tooltip";
      tooltipEl.setAttribute("role", "tooltip");
      tooltipEl.hidden = true;
      document.body.appendChild(tooltipEl);
    }
    return tooltipEl;
  }

  function showTooltip(event, title, rows) {
    const tip = getTooltip();
    tip.replaceChildren();
    if (title) {
      const h = document.createElement("div");
      h.className = "chart-tooltip-title";
      h.textContent = title;
      tip.appendChild(h);
    }
    for (const row of rows) {
      const line = document.createElement("div");
      line.className = "chart-tooltip-row";
      if (row.color) {
        const dot = document.createElement("span");
        dot.className = "chart-tooltip-dot";
        dot.style.background = row.color;
        line.appendChild(dot);
      }
      const lbl = document.createElement("span");
      lbl.className = "chart-tooltip-label";
      lbl.textContent = row.label;
      const val = document.createElement("strong");
      val.className = "chart-tooltip-val";
      val.textContent = row.value;
      line.append(lbl, val);
      tip.appendChild(line);
    }
    tip.hidden = false;
    positionTooltip(event);
  }

  function positionTooltip(event) {
    const tip = getTooltip();
    if (tip.hidden) return;
    const pad = 14;
    const rect = tip.getBoundingClientRect();
    let x = event.clientX + pad;
    let y = event.clientY - rect.height / 2;
    if (x + rect.width > window.innerWidth - 10) {
      x = event.clientX - rect.width - pad;
    }
    if (y < 10) y = 10;
    if (y + rect.height > window.innerHeight - 10) {
      y = window.innerHeight - rect.height - 10;
    }
    tip.style.left = `${x}px`;
    tip.style.top = `${y}px`;
  }

  function hideTooltip() {
    const tip = getTooltip();
    tip.hidden = true;
  }

  function formatCompact(n, isCurrency = false, currency = "INR") {
    const num = Number(n) || 0;
    const prefix = isCurrency ? (currency === "INR" ? "₹" : `${currency} `) : "";
    const abs = Math.abs(num);
    if (abs >= 1e7) return `${prefix}${(num / 1e7).toFixed(1)}Cr`;
    if (abs >= 1e5) return `${prefix}${(num / 1e5).toFixed(1)}L`;
    if (abs >= 1e3) return `${prefix}${(num / 1e3).toFixed(1)}k`;
    return `${prefix}${Number.isInteger(num) ? num : num.toFixed(1)}`;
  }

  function niceMax(maxVal) {
    if (maxVal <= 0) return 4;
    const exp = Math.floor(Math.log10(maxVal));
    const base = Math.pow(10, exp);
    const frac = maxVal / base;
    let nice = 10;
    if (frac <= 1) nice = 1;
    else if (frac <= 2) nice = 2;
    else if (frac <= 2.5) nice = 2.5;
    else if (frac <= 5) nice = 5;
    return nice * base;
  }

  function shortDateLabel(label) {
    if (!label) return "";
    if (/^\d{4}-\d{2}-\d{2}$/.test(label)) {
      const [, m, d] = label.split("-");
      const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
      return `${parseInt(d, 10)} ${months[parseInt(m, 10) - 1] || m}`;
    }
    if (/^\d{4}-\d{2}$/.test(label)) {
      const [y, m] = label.split("-");
      const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
      return `${months[parseInt(m, 10) - 1] || m} ${y.slice(2)}`;
    }
    return String(label);
  }

  function renderLegend(container, items) {
    if (!items || items.length === 0) return;
    const leg = document.createElement("div");
    leg.className = "chart-legend";
    for (const item of items) {
      const chip = document.createElement("span");
      chip.className = "chart-legend-item";
      const sw = document.createElement("span");
      sw.className = "chart-legend-swatch";
      sw.style.background = item.color;
      chip.append(sw, document.createTextNode(item.label));
      if (item.value !== undefined) {
        const val = document.createElement("strong");
        val.className = "chart-legend-value";
        val.textContent = item.value;
        chip.appendChild(val);
      }
      leg.appendChild(chip);
    }
    container.appendChild(leg);
  }

  function renderLineAreaChart(container, config) {
    const {
      labels = [],
      series = [],
      isCurrency = false,
      currency = "INR",
      height = 240,
      formatValue = (v) => (isCurrency ? formatCompact(v, true, currency) : String(v)),
      showLegend = true,
      fillArea = true,
    } = config;

    if (!labels.length || !series.length) {
      showEmpty(container, config.emptyMessage);
      return;
    }

    const allVals = series.flatMap((s) => s.values.map((v) => Number(v) || 0));
    const rawMax = Math.max(0, ...allVals);
    if (rawMax === 0 && config.hideWhenZero !== false) {
      showEmpty(container, config.emptyMessage || "No recorded activity in this period");
      return;
    }
    const maxY = niceMax(rawMax);

    clear(container);
    const width = 680;
    const pad = { top: 18, right: 20, bottom: 38, left: isCurrency ? 64 : 46 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;

    const svg = el("svg", {
      viewBox: `0 0 ${width} ${height}`,
      class: "chart-svg",
      role: "img",
      "aria-label": config.ariaLabel || "Time series chart",
    });

    const defs = el("defs", {}, svg);
    series.forEach((s, idx) => {
      const grad = el("linearGradient", {
        id: `area-grad-${Math.random().toString(36).slice(2, 8)}-${idx}`,
        x1: "0", y1: "0", x2: "0", y2: "1",
      }, defs);
      el("stop", { offset: "0%", "stop-color": s.color, "stop-opacity": "0.22" }, grad);
      el("stop", { offset: "100%", "stop-color": s.color, "stop-opacity": "0.01" }, grad);
      s._gradId = grad.getAttribute("id");
    });

    const ticks = 4;
    for (let i = 0; i <= ticks; i++) {
      const val = (maxY * i) / ticks;
      const y = pad.top + plotH - (plotH * i) / ticks;
      el("line", {
        x1: pad.left, x2: width - pad.right,
        y1: y, y2: y,
        class: "chart-gridline",
      }, svg);
      const t = el("text", {
        x: pad.left - 8, y: y + 4,
        "text-anchor": "end",
        class: "chart-axis-label",
      }, svg);
      t.textContent = formatCompact(val, isCurrency, currency);
    }

    const xFor = (i) =>
      labels.length === 1
        ? pad.left + plotW / 2
        : pad.left + (plotW * i) / (labels.length - 1);
    const yFor = (v) => pad.top + plotH - (plotH * Math.max(0, Number(v) || 0)) / maxY;

    // Draw series
    series.forEach((s) => {
      const pts = s.values.map((v, i) => [xFor(i), yFor(v)]);
      const lineD = pts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
      if (fillArea && s.area !== false && pts.length > 0) {
        const baseY = pad.top + plotH;
        const areaD = `${lineD} L${pts[pts.length - 1][0].toFixed(1)},${baseY} L${pts[0][0].toFixed(1)},${baseY} Z`;
        el("path", { d: areaD, fill: `url(#${s._gradId})`, class: "chart-area" }, svg);
      }
      el("path", {
        d: lineD,
        fill: "none",
        stroke: s.color,
        "stroke-width": s.width || 2.4,
        "stroke-linejoin": "round",
        "stroke-linecap": "round",
        class: "chart-line",
      }, svg);
      if (labels.length <= 24) {
        pts.forEach(([x, y]) => {
          el("circle", {
            cx: x, cy: y, r: labels.length === 1 ? 4.5 : 3,
            fill: s.color, stroke: "var(--surface)", "stroke-width": 1.5,
          }, svg);
        });
      }
    });

    // X-axis labels
    const maxLabels = 7;
    const step = Math.max(1, Math.ceil(labels.length / maxLabels));
    labels.forEach((lbl, i) => {
      if (i % step !== 0 && i !== labels.length - 1) return;
      const t = el("text", {
        x: xFor(i), y: height - 12,
        "text-anchor": "middle",
        class: "chart-axis-label",
      }, svg);
      t.textContent = shortDateLabel(lbl);
    });

    // Hover crosshair & hit zones
    const crosshair = el("line", {
      y1: pad.top, y2: pad.top + plotH,
      class: "chart-crosshair",
      opacity: 0,
    }, svg);

    const bandW = labels.length === 1 ? plotW : plotW / (labels.length - 1);
    labels.forEach((lbl, i) => {
      const cx = xFor(i);
      const hit = el("rect", {
        x: Math.max(pad.left, cx - bandW / 2),
        y: pad.top,
        width: Math.min(bandW, plotW),
        height: plotH,
        fill: "transparent",
        style: "cursor: crosshair;",
      }, svg);
      hit.addEventListener("mouseenter", (e) => {
        crosshair.setAttribute("x1", String(cx));
        crosshair.setAttribute("x2", String(cx));
        crosshair.setAttribute("opacity", "1");
        showTooltip(
          e,
          shortDateLabel(lbl),
          series.map((s) => ({
            label: s.label,
            color: s.color,
            value: formatValue(s.values[i] ?? 0),
          }))
        );
      });
      hit.addEventListener("mousemove", positionTooltip);
      hit.addEventListener("mouseleave", () => {
        crosshair.setAttribute("opacity", "0");
        hideTooltip();
      });
    });

    container.appendChild(svg);
    if (showLegend && series.length > 1) {
      renderLegend(container, series.map((s) => ({ label: s.label, color: s.color })));
    }
  }

  function renderBarChart(container, config) {
    const {
      labels = [],
      series = [],
      stacked = false,
      isCurrency = false,
      currency = "INR",
      height = 240,
      formatValue = (v) => (isCurrency ? formatCompact(v, true, currency) : String(v)),
      showLegend = true,
      onBarClick = null,
    } = config;

    if (!labels.length || !series.length) {
      showEmpty(container, config.emptyMessage);
      return;
    }

    let rawMax = 0;
    if (stacked) {
      for (let i = 0; i < labels.length; i++) {
        const sum = series.reduce((acc, s) => acc + Math.max(0, Number(s.values[i]) || 0), 0);
        if (sum > rawMax) rawMax = sum;
      }
    } else {
      rawMax = Math.max(0, ...series.flatMap((s) => s.values.map((v) => Math.max(0, Number(v) || 0))));
    }
    if (rawMax === 0) {
      showEmpty(container, config.emptyMessage || "No recorded data for this period");
      return;
    }
    const maxY = niceMax(rawMax);

    clear(container);
    const width = 680;
    const pad = { top: 18, right: 18, bottom: 40, left: isCurrency ? 64 : 44 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;

    const svg = el("svg", {
      viewBox: `0 0 ${width} ${height}`,
      class: "chart-svg",
      role: "img",
      "aria-label": config.ariaLabel || "Bar chart",
    });

    const ticks = 4;
    for (let i = 0; i <= ticks; i++) {
      const val = (maxY * i) / ticks;
      const y = pad.top + plotH - (plotH * i) / ticks;
      el("line", { x1: pad.left, x2: width - pad.right, y1: y, y2: y, class: "chart-gridline" }, svg);
      const t = el("text", { x: pad.left - 8, y: y + 4, "text-anchor": "end", class: "chart-axis-label" }, svg);
      t.textContent = formatCompact(val, isCurrency, currency);
    }

    const groupW = plotW / labels.length;
    const innerPad = Math.min(groupW * 0.24, 16);
    const usableW = Math.max(6, groupW - innerPad * 2);

    labels.forEach((lbl, i) => {
      const gx = pad.left + i * groupW + innerPad;
      if (stacked) {
        let curY = pad.top + plotH;
        const barW = Math.min(usableW, 44);
        const bx = gx + (usableW - barW) / 2;
        series.forEach((s) => {
          const val = Math.max(0, Number(s.values[i]) || 0);
          if (val <= 0) return;
          const h = (plotH * val) / maxY;
          curY -= h;
          el("rect", {
            x: bx, y: curY, width: barW, height: Math.max(1.5, h),
            rx: 2, fill: s.color, class: "chart-bar",
          }, svg);
        });
      } else {
        const barW = Math.max(4, Math.min(usableW / series.length - 2, 34));
        const totalBarsW = barW * series.length + (series.length - 1) * 2;
        const startX = gx + (usableW - totalBarsW) / 2;
        series.forEach((s, si) => {
          const val = Math.max(0, Number(s.values[i]) || 0);
          const h = (plotH * val) / maxY;
          const y = pad.top + plotH - h;
          el("rect", {
            x: startX + si * (barW + 2),
            y, width: barW, height: Math.max(val > 0 ? 2 : 0, h),
            rx: 3, fill: s.color, class: "chart-bar",
          }, svg);
        });
      }

      const maxLbl = 10;
      const step = Math.max(1, Math.ceil(labels.length / maxLbl));
      if (i % step === 0 || i === labels.length - 1) {
        const t = el("text", {
          x: pad.left + i * groupW + groupW / 2,
          y: height - 13,
          "text-anchor": "middle",
          class: "chart-axis-label",
        }, svg);
        const txt = shortDateLabel(lbl);
        t.textContent = txt.length > 12 ? `${txt.slice(0, 11)}…` : txt;
      }

      const hit = el("rect", {
        x: pad.left + i * groupW,
        y: pad.top,
        width: groupW,
        height: plotH,
        fill: "transparent",
        style: onBarClick ? "cursor: pointer;" : "cursor: default;",
      }, svg);
      hit.addEventListener("mouseenter", (e) => {
        showTooltip(
          e,
          shortDateLabel(lbl),
          series.map((s) => ({
            label: s.label,
            color: s.color,
            value: formatValue(s.values[i] ?? 0),
          }))
        );
      });
      hit.addEventListener("mousemove", positionTooltip);
      hit.addEventListener("mouseleave", hideTooltip);
      if (onBarClick) {
        hit.addEventListener("click", () => onBarClick(lbl, i));
      }
    });

    container.appendChild(svg);
    if (showLegend && series.length > 1) {
      renderLegend(container, series.map((s) => ({ label: s.label, color: s.color })));
    }
  }

  function renderDonutChart(container, config) {
    const {
      segments = [],
      centerLabel = "Total",
      centerValue = null,
      size = 190,
      thickness = 28,
      onSegmentClick = null,
    } = config;

    const valid = segments.filter((s) => Number(s.value) > 0);
    const total = valid.reduce((sum, s) => sum + Number(s.value), 0);
    if (total <= 0) {
      showEmpty(container, config.emptyMessage || "No distribution data");
      return;
    }

    clear(container);
    const layout = document.createElement("div");
    layout.className = "donut-layout";

    const r = (size - thickness) / 2 - 4;
    const cx = size / 2;
    const cy = size / 2;
    const circ = 2 * Math.PI * r;

    const svg = el("svg", {
      viewBox: `0 0 ${size} ${size}`,
      width: size,
      height: size,
      class: "donut-svg",
      role: "img",
      "aria-label": config.ariaLabel || "Distribution chart",
    });

    el("circle", {
      cx, cy, r,
      fill: "none",
      stroke: "var(--line)",
      "stroke-width": thickness,
    }, svg);

    let offset = 0;
    valid.forEach((seg) => {
      const frac = Number(seg.value) / total;
      const dash = frac * circ;
      const gap = valid.length > 1 ? 2 : 0;
      const arc = el("circle", {
        cx, cy, r,
        fill: "none",
        stroke: seg.color,
        "stroke-width": thickness,
        "stroke-dasharray": `${Math.max(0, dash - gap)} ${circ}`,
        "stroke-dashoffset": `${-offset}`,
        transform: `rotate(-90 ${cx} ${cy})`,
        class: "donut-segment",
        style: onSegmentClick ? "cursor: pointer;" : "cursor: default;",
      }, svg);
      arc.addEventListener("mouseenter", (e) => {
        arc.setAttribute("stroke-width", String(thickness + 5));
        showTooltip(e, seg.label, [
          { label: "Count", color: seg.color, value: `${Number(seg.value).toLocaleString()} (${(frac * 100).toFixed(1)}%)` },
        ]);
      });
      arc.addEventListener("mousemove", positionTooltip);
      arc.addEventListener("mouseleave", () => {
        arc.setAttribute("stroke-width", String(thickness));
        hideTooltip();
      });
      if (onSegmentClick) {
        arc.addEventListener("click", () => onSegmentClick(seg));
      }
      offset += dash;
    });

    const valText = el("text", {
      x: cx, y: cy - 2,
      "text-anchor": "middle",
      class: "donut-center-value",
    }, svg);
    valText.textContent = centerValue !== null ? String(centerValue) : total.toLocaleString();

    const lblText = el("text", {
      x: cx, y: cy + 16,
      "text-anchor": "middle",
      class: "donut-center-label",
    }, svg);
    lblText.textContent = centerLabel;

    layout.appendChild(svg);

    const legend = document.createElement("ul");
    legend.className = "donut-legend";
    segments.forEach((seg) => {
      const li = document.createElement("li");
      if (onSegmentClick && Number(seg.value) > 0) {
        li.className = "is-clickable";
        li.addEventListener("click", () => onSegmentClick(seg));
      }
      const left = document.createElement("span");
      left.className = "donut-legend-name";
      const dot = document.createElement("span");
      dot.className = "chart-legend-swatch";
      dot.style.background = seg.color;
      left.append(dot, document.createTextNode(seg.label));
      const right = document.createElement("strong");
      const pct = total > 0 ? ((Number(seg.value) / total) * 100).toFixed(1) : "0.0";
      right.textContent = `${Number(seg.value).toLocaleString()} (${pct}%)`;
      li.append(left, right);
      legend.appendChild(li);
    });
    layout.appendChild(legend);
    container.appendChild(layout);
  }

  function renderHorizontalBarChart(container, config) {
    const {
      items = [],
      formatValue = (v) => String(v),
      emptyMessage = "No data available",
    } = config;
    if (!items.length || items.every((it) => (Number(it.value) || 0) <= 0 && !it.maxValue)) {
      showEmpty(container, emptyMessage);
      return;
    }
    clear(container);
    const maxVal = Math.max(
      1,
      ...items.map((it) => Number(it.maxValue ?? it.value) || 0)
    );
    const list = document.createElement("div");
    list.className = "hbar-list";
    for (const item of items) {
      const row = document.createElement("div");
      row.className = "hbar-row";
      const head = document.createElement("div");
      head.className = "hbar-head";
      const lbl = document.createElement("span");
      lbl.className = "hbar-label";
      lbl.textContent = item.label;
      const val = document.createElement("strong");
      val.className = "hbar-value";
      val.textContent = formatValue(item.value, item);
      head.append(lbl, val);

      const track = document.createElement("div");
      track.className = "hbar-track";
      const fill = document.createElement("div");
      fill.className = "hbar-fill";
      const pct = Math.min(100, Math.max(0, ((Number(item.value) || 0) / (item.maxValue || maxVal)) * 100));
      fill.style.width = `${pct.toFixed(1)}%`;
      fill.style.background = item.color || "var(--teal)";
      track.appendChild(fill);

      row.append(head, track);
      if (item.sublabel) {
        const sub = document.createElement("span");
        sub.className = "hbar-sublabel";
        sub.textContent = item.sublabel;
        row.appendChild(sub);
      }
      list.appendChild(row);
    }
    container.appendChild(list);
  }

  function renderGauge(container, config) {
    const {
      value = 0,
      max = 100,
      label = "Risk Score",
      displayValue = null,
      color = "#087f75",
    } = config;
    clear(container);
    const pct = Math.min(1, Math.max(0, Number(value) / max));
    const width = 200;
    const height = 122;
    const r = 74;
    const cx = width / 2;
    const cy = 98;
    const halfCirc = Math.PI * r;
    const svg = el("svg", {
      viewBox: `0 0 ${width} ${height}`,
      class: "gauge-svg",
      role: "img",
      "aria-label": `${label}: ${displayValue ?? value}`,
    });

    const arcPath = `M ${cx - r} ${cy} A ${r} ${r} 0 0 1 ${cx + r} ${cy}`;
    el("path", {
      d: arcPath,
      fill: "none",
      stroke: "var(--line)",
      "stroke-width": 16,
      "stroke-linecap": "round",
    }, svg);
    el("path", {
      d: arcPath,
      fill: "none",
      stroke: color,
      "stroke-width": 16,
      "stroke-linecap": "round",
      "stroke-dasharray": `${(halfCirc * pct).toFixed(1)} ${halfCirc.toFixed(1)}`,
    }, svg);

    const vText = el("text", {
      x: cx, y: cy - 12,
      "text-anchor": "middle",
      class: "gauge-value",
    }, svg);
    vText.textContent = displayValue !== null ? String(displayValue) : `${Math.round(pct * 100)}%`;

    const lText = el("text", {
      x: cx, y: cy + 12,
      "text-anchor": "middle",
      class: "gauge-label",
    }, svg);
    lText.textContent = label;

    container.appendChild(svg);
  }

  function renderSparkline(container, values, color = "#087f75") {
    clear(container);
    if (!values || values.length < 2) return;
    const nums = values.map((v) => Number(v) || 0);
    const min = Math.min(...nums);
    const max = Math.max(...nums);
    const range = max - min || 1;
    const w = 88;
    const h = 26;
    const svg = el("svg", { viewBox: `0 0 ${w} ${h}`, class: "kpi-sparkline", "aria-hidden": "true" });
    const pts = nums.map((n, i) => {
      const x = (i / (nums.length - 1)) * (w - 4) + 2;
      const y = h - 3 - ((n - min) / range) * (h - 6);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    el("polyline", {
      points: pts.join(" "),
      fill: "none",
      stroke: color,
      "stroke-width": 2,
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
    }, svg);
    container.appendChild(svg);
  }

  global.UPICharts = {
    renderLineAreaChart,
    renderBarChart,
    renderDonutChart,
    renderHorizontalBarChart,
    renderGauge,
    renderSparkline,
    showEmpty,
  };
})(window);
