// Behavioural test: a terminal "mfa_required" frame with a stepup_url shows a
// "Confirm second factor" link (no auto-redirect).
// Run: node tests/js/app-terminal-stepup.test.mjs  (exit 0 = pass).

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";
import vm from "node:vm";

const here = path.dirname(fileURLToPath(import.meta.url));
const src = readFileSync(path.resolve(here, "../../static/js/app.js"), "utf8");

const listeners = {};
const on = (n, fn) => {
  (listeners[n] ||= []).push(fn);
};
const inserted = [];
const host = {
  getAttribute: (a) => (a === "data-station-id" ? "7" : null),
  parentNode: { insertBefore: (el) => inserted.push(el) },
  nextSibling: null,
};
const document = {
  hidden: false,
  addEventListener: on,
  dispatchEvent: () => true,
  querySelector: () => null,
  querySelectorAll: () => [],
  getElementById: (id) => (id === "xterm-container" ? host : null),
  createElement: () => ({
    attrs: {},
    children: [],
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    appendChild(c) {
      this.children.push(c);
    },
  }),
  documentElement: { setAttribute() {}, getAttribute: () => "dark" },
  body: { addEventListener: on },
};
const written = [];
class Terminal {
  open() {}
  write(s) {
    written.push(s);
  }
  onData() {}
}
const sockets = [];
class WebSocket {
  constructor() {
    this.handlers = {};
    sockets.push(this);
  }
  addEventListener(n, fn) {
    this.handlers[n] = fn;
  }
}
WebSocket.OPEN = 1;
const location = { protocol: "https:", host: "x.example.org", hash: "", href: "" };
vm.runInNewContext(src, {
  document,
  window: {},
  location,
  history: {},
  localStorage: { getItem: () => null, setItem() {} },
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  CustomEvent: class {},
  Terminal,
  WebSocket,
  setTimeout,
  setInterval,
});
for (const fn of listeners["DOMContentLoaded"] || []) fn();

const frame = {
  type: "error",
  code: "mfa_required",
  message: "needs 2FA",
  stepup_url: "/oidc/authenticate/?stepup=1&next=%2Fen%2Fstations%2F7%2F",
};
sockets[0].handlers["message"]({ data: JSON.stringify(frame) });

assert.equal(inserted.length, 1, "notice inserted next to the terminal");
const link = inserted[0].children[0];
assert.equal(link.href, frame.stepup_url);
assert.equal(link.textContent, "Confirm second factor");
assert.equal(location.href, "", "no auto-redirect");

console.log("app-terminal-stepup: ok");
