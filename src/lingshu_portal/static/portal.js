// lingshu 运维门户的少量脚本（CSP 只允许同源脚本，不用内联事件）。
"use strict";

// 危险操作二次确认：<form data-confirm="...">
document.addEventListener("submit", (event) => {
  const form = event.target;
  const message = form instanceof HTMLFormElement ? form.dataset.confirm : undefined;
  if (message && !window.confirm(message)) {
    event.preventDefault();
  }
});

// 柱状图悬停提示：<rect class="hit" data-tip="...">
function bindChartTooltips(root) {
  root.querySelectorAll(".chart").forEach((figure) => {
    const tip = figure.querySelector(".tooltip");
    const svg = figure.querySelector("svg");
    if (!tip || !svg || figure.dataset.bound) return;
    figure.dataset.bound = "1";
    svg.addEventListener("mousemove", (event) => {
      const hit = event.target.closest ? event.target.closest(".hit") : null;
      if (!hit) {
        tip.hidden = true;
        return;
      }
      const box = figure.getBoundingClientRect();
      const r = hit.getBoundingClientRect();
      tip.textContent = hit.dataset.tip;
      tip.style.left = `${r.left + r.width / 2 - box.left}px`;
      tip.style.top = `${event.clientY - box.top}px`;
      tip.hidden = false;
    });
    svg.addEventListener("mouseleave", () => {
      tip.hidden = true;
    });
  });
}

document.addEventListener("DOMContentLoaded", () => bindChartTooltips(document));
document.addEventListener("htmx:afterSwap", (event) => bindChartTooltips(event.target));
