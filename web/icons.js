// Original line icons, drawn on a 24 × 24 grid.
const paths = {
  home: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  monitor: "M5 3h14q2 0 2 2v10q0 2-2 2H5q-2 0-2-2V5q0-2 2-2M12 17v4M8 21h8",
  folder: "M3 6a2 2 0 0 1 2-2h5l3 3h6a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM3 10h18",
  branch: "M6 3v12m0 0a3 3 0 1 0 .01 0M18 3a3 3 0 1 0 .01 0M18 9c0 6-8 2-10 7",
  jobs: "M9 4H6q-2 0-2 2v13q0 2 2 2h12q2 0 2-2V6q0-2-2-2h-3M9 2h6v4H9zM8 13l3 3 5-6",
  mr: "M6 8v8M6 2a3 3 0 1 0 .01 0M6 16a3 3 0 1 0 .01 0M18 16a3 3 0 1 0 .01 0M18 16v-6q0-5-5-5m3-3-3 3 3 3",
  script: "M15 3H6q-2 0-2 2v14q0 2 2 2h12q2 0 2-2V8ZM14 3v6h6M8 12l2 2-2 2m5 0h3",
  settings: "m10 3 .5-1h3L15 5l2 .8 3-.8 1.5 3-2 2v4l2 2-1.5 3-3-.8-2 .8-1.5 3h-3L9 19l-2-.8-3 .8-1.5-3 2-2v-4l-2-2L4 5l3 .8L9 5zM12 8.5a3.5 3.5 0 1 0 .01 0",
  search: "M10.5 3a7.5 7.5 0 1 0 .01 0M16 16l5 5",
  refresh: "M3 4v6h6M4 9a8.5 8.5 0 0 1 15-3M21 20v-6h-6m5 1a8.5 8.5 0 0 1-15 3",
  check: "m4 12 5 5L20 6",
  plus: "M12 4v16M4 12h16",
  menu: "M3 5h18M3 12h18M3 19h18",
  close: "M5 5l14 14M5 19 19 5",
  right: "m9 5 7 7-7 7",
  left: "m15 5-7 7 7 7",
  arrow: "M3 12h18m-6-6 6 6-6 6",
  play: "M6 4v16l14-8z",
  pause: "M6 4h3v16H6zM15 4h3v16h-3z",
  stop: "M5 5h14v14H5z",
  alert: "M10.5 4a1.7 1.7 0 0 1 3 0l8 14a1.8 1.8 0 0 1-1.5 2.7H4A1.8 1.8 0 0 1 2.5 18zM12 9v4m0 3v.2",
  clock: "M12 2.5a9.5 9.5 0 1 0 .01 0M12 6.5V12l4 2",
  calendar: "M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M3 10h18M7 3v4m10-4v4M8 14h2m4 0h2M8 17h2",
  wallet: "M3 7v11q0 2 2 2h14q2 0 2-2V9q0-2-2-2H5q-2 0-2-1.5T5 4h12v3m4 4h-6v5h6",
  out: "M14 4h6v6m0-6L10 14M9 4H5q-2 0-2 2v13q0 2 2 2h13q2 0 2-2v-4",
  logout: "M10 3H5q-2 0-2 2v14q0 2 2 2h5m-1-9h12m-5-5 5 5-5 5",
  report: "M3 3v18h18M8 16v-4m5 4V5m5 11V9",
  lock: "M7 10V7a5 5 0 0 1 10 0v3M4 10h16v11H4zM12 14v3",
  copy: "M9 9h12v12H9zM15 5V3H3v12h2",
  pulse: "M2 12h5l3-8 4 16 3-8h5",
  edit: "M5 15 16 4q1.5-1.5 3 0l1 1q1.5 1.5 0 3L9 19l-6 2zM14 6l4 4",
  undo: "M8 4 3 9l5 5M3 9h11q6 0 6 5t-6 5h-4",
  spark: "M10 4q1 8 8 9-7 1-8 9-1-8-8-9 7-1 8-9ZM18 2v6M15 5h6",
};

export function svg(tag, attributes = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

export function icon(name, size = 17) {
  return svg("svg", {
    width: size, height: size, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
    "stroke-width": 1.8, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
  }, svg("path", {d: paths[name]}));
}
