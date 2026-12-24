// Before anything paints: the saved light/dark theme (a file, not inline, so the CSP can forbid inline script).
try { var t = localStorage.getItem("theme"); if (t) document.documentElement.dataset.theme = t; } catch (e) {}
