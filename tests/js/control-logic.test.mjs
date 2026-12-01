// Pure-logic unit tests for static/js/control-logic.js.
// Run: node tests/js/control-logic.test.mjs  (exit 0 = pass).
// Invoked from pytest via tests/test_control_logic_js.py.

import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";

const require = createRequire(import.meta.url);
const here = path.dirname(fileURLToPath(import.meta.url));
const L = require(path.resolve(here, "../../static/js/control-logic.js"));

let passed = 0;
function ok(name, fn) {
  fn();
  passed += 1;
  console.log("ok - " + name);
}

// --- DE-locale parse --------------------------------------------------------
ok("parseNumber comma decimal", () => {
  assert.equal(L.parseNumber("145,5"), 145.5);
});
ok("parseNumber dot decimal", () => {
  assert.equal(L.parseNumber("145.5"), 145.5);
});
ok("parseNumber integer", () => {
  assert.equal(L.parseNumber("146"), 146);
});
ok("parseNumber rejects non-numeric", () => {
  assert.equal(L.parseNumber("abc"), null);
});
ok("parseNumber rejects trailing garbage", () => {
  assert.equal(L.parseNumber("1.2x"), null);
});
ok("parseNumber rejects empty", () => {
  assert.equal(L.parseNumber(""), null);
  assert.equal(L.parseNumber(null), null);
  assert.equal(L.parseNumber(undefined), null);
});
ok("parseNumber passes through finite number", () => {
  assert.equal(L.parseNumber(145.5), 145.5);
  assert.equal(L.parseNumber(NaN), null);
});

// --- serialize dot-decimal --------------------------------------------------
ok("formatNumber integer float renders no fraction", () => {
  assert.equal(L.formatNumber(146.0), "146");
});
ok("formatNumber keeps decimal, dot only", () => {
  const s = L.formatNumber(145.5);
  assert.equal(s, "145.5");
  assert.equal(s.indexOf(","), -1);
  assert.equal(s.toLowerCase().indexOf("e"), -1);
});
ok("formatNumber empty for non-finite", () => {
  assert.equal(L.formatNumber(NaN), "");
  assert.equal(L.formatNumber(null), "");
});

// --- PTT keyboard guards ----------------------------------------------------
const body = { tagName: "BODY", isContentEditable: false };
const input = { tagName: "INPUT", isContentEditable: false };

ok("shouldIgnoreKey ignores auto-repeat", () => {
  assert.equal(L.shouldIgnoreKey({ repeat: true, key: " " }, body, " "), true);
});
ok("shouldIgnoreKey ignores typing in input", () => {
  assert.equal(L.shouldIgnoreKey({ repeat: false, key: " " }, input, " "), true);
});
ok("shouldIgnoreKey ignores contenteditable", () => {
  const ce = { tagName: "DIV", isContentEditable: true };
  assert.equal(L.shouldIgnoreKey({ repeat: false, key: " " }, ce, " "), true);
});
ok("shouldIgnoreKey allows correct key not-typing not-repeat", () => {
  assert.equal(L.shouldIgnoreKey({ repeat: false, key: " " }, body, " "), false);
});
ok("shouldIgnoreKey ignores wrong key", () => {
  assert.equal(L.shouldIgnoreKey({ repeat: false, key: "a" }, body, " "), true);
});
ok("isPttKey accepts Spacebar alias", () => {
  assert.equal(L.isPttKey({ key: "Spacebar" }, " "), true);
  assert.equal(L.isPttKey({ key: " " }, " "), true);
  assert.equal(L.isPttKey({ key: "x" }, " "), false);
});

// --- PTT state machine ------------------------------------------------------
ok("nextPttPhase armed+down -> keying", () => {
  assert.equal(L.nextPttPhase("armed", "down"), "keying");
});
ok("nextPttPhase keying+confirm -> tx", () => {
  assert.equal(L.nextPttPhase("keying", "confirm"), "tx");
});
ok("nextPttPhase tx+release -> armed", () => {
  assert.equal(L.nextPttPhase("tx", "release"), "armed");
});
ok("nextPttPhase keying+release -> armed", () => {
  assert.equal(L.nextPttPhase("keying", "release"), "armed");
});
ok("nextPttPhase armed+confirm stays armed (no spurious tx)", () => {
  assert.equal(L.nextPttPhase("armed", "confirm"), "armed");
});
ok("isKeyed reflects keying/tx", () => {
  assert.equal(L.isKeyed("armed"), false);
  assert.equal(L.isKeyed("keying"), true);
  assert.equal(L.isKeyed("tx"), true);
});

// --- telemetry percent ------------------------------------------------------
ok("telemetryPercent midpoint", () => {
  assert.equal(L.telemetryPercent(50, 0, 100), 50);
});
ok("telemetryPercent clamps low/high", () => {
  assert.equal(L.telemetryPercent(-10, 0, 100), 0);
  assert.equal(L.telemetryPercent(200, 0, 100), 100);
});
ok("telemetryPercent missing range -> 0", () => {
  assert.equal(L.telemetryPercent(50, null, null), 0);
  assert.equal(L.telemetryPercent(50, 5, 5), 0);
});
ok("telemetryPercent parses DE-locale value", () => {
  assert.equal(L.telemetryPercent("2,5", 0, 5), 50);
});

// --- step + clamp -----------------------------------------------------------
ok("computeStep int up by 1", () => {
  assert.equal(L.computeStep(5, 1, null, 0, 10, "int"), 6);
});
ok("computeStep float default 0.1", () => {
  assert.equal(L.computeStep(145.5, 1, null, 144, 146, "float"), 145.6);
});
ok("computeStep clamps to max", () => {
  assert.equal(L.computeStep(146, 1, 1, 144, 146, "float"), 146);
});
ok("computeStep anchors to min when current unparseable", () => {
  assert.equal(L.computeStep("abc", 1, 1, 3, 10, "int"), 3);
  assert.equal(L.computeStep("abc", 1, 1, null, 10, "int"), null);
});

// --- lock derivation --------------------------------------------------------
ok("deriveLockState free", () => {
  assert.equal(L.deriveLockState("free", false), "free");
});
ok("deriveLockState held+you", () => {
  assert.equal(L.deriveLockState("held", true), "held");
});
ok("deriveLockState held+other", () => {
  assert.equal(L.deriveLockState("held", false), "other");
});

// --- holder offline / away hold (SSTV RX robustness) ------------------------
ok("lockAway: free or own lock shows nothing", () => {
  assert.deepEqual(L.lockAway("free", true, "sstv_rx"), { offline: false, note: "" });
  assert.deepEqual(L.lockAway("held", true, "sstv_rx"), { offline: false, note: "" });
});
ok("lockAway: online holder shows nothing", () => {
  assert.deepEqual(L.lockAway("other", false, null), { offline: false, note: "" });
  assert.deepEqual(L.lockAway("other", undefined, undefined), { offline: false, note: "" });
});
ok("lockAway: offline holder without a hold", () => {
  assert.deepEqual(L.lockAway("other", true, null), { offline: true, note: "" });
});
ok("lockAway: offline holder kept by SSTV reception", () => {
  assert.deepEqual(L.lockAway("other", true, "sstv_rx"), {
    offline: true,
    note: "SSTV reception running — holder offline",
  });
});
ok("lockAway: unknown hold reason shows only offline", () => {
  assert.deepEqual(L.lockAway("other", true, "mystery"), { offline: true, note: "" });
});

// --- error mapping ----------------------------------------------------------
ok("errorMessage maps known codes", () => {
  assert.equal(L.errorMessage("out_of_range"), "Out of range");
  assert.equal(L.errorMessage("timeout"), "No response");
});
ok("errorMessage falls back to raw code", () => {
  assert.equal(L.errorMessage("weird_code"), "weird_code");
  assert.equal(L.errorMessage(""), "");
});

// --- subscribe interval -----------------------------------------------------
ok("subscribeInterval default 500 when no floor", () => {
  assert.equal(L.subscribeInterval([{ name: "rssi" }]), 500);
  assert.equal(L.subscribeInterval([]), 500);
});
ok("subscribeInterval honors slowest floor", () => {
  assert.equal(
    L.subscribeInterval([{ min_interval_ms: 300 }, { min_interval_ms: 1000 }]),
    1000,
  );
});
ok("subscribeInterval clamps below 250", () => {
  assert.equal(L.subscribeInterval([{ min_interval_ms: 100 }]), 250);
});

// --- keys -------------------------------------------------------------------
ok("widgetKey / moduleKey composite", () => {
  assert.equal(L.widgetKey("slot0", "fm0", "frequency"), "slot0 fm0 frequency");
  assert.equal(L.moduleKey("slot0", "fm0"), "slot0 fm0");
});

// --- §7 envelope ------------------------------------------------------------
// Regression: the agent's parse_message drops any frame whose "v" != 1, so
// every browser->server frame MUST be stamped. Missing this = every command /
// subscribe / ptt is silently rejected and the browser only sees "No response".
ok("PROTOCOL_VERSION is 1", () => {
  assert.equal(L.PROTOCOL_VERSION, 1);
});
ok("envelope stamps v:1 on a command frame", () => {
  const f = L.envelope({ type: "command", capability: "frequency", op: "set", value: 145.5 });
  assert.equal(f.v, 1);
  assert.equal(f.type, "command");
  assert.equal(f.capability, "frequency");
  assert.equal(f.value, 145.5);
});
ok("envelope stamps every frame type the agent parses", () => {
  for (const t of ["command", "subscribe", "unsubscribe", "ptt_keepalive"]) {
    assert.equal(L.envelope({ type: t }).v, 1, t + " must carry v:1");
  }
});
ok("envelope FORCES v to PROTOCOL_VERSION even if the caller supplies one", () => {
  // A wrong caller-supplied v (or undefined) must never leak through — the
  // agent would silently drop it. envelope() always overrides.
  assert.equal(L.envelope({ type: "command", v: 2 }).v, 1);
  assert.equal(L.envelope({ type: "command", v: undefined }).v, 1);
  assert.equal(L.envelope({ type: "command", v: "1" }).v, 1);
});
ok("envelope returns a copy and does not mutate the input", () => {
  const src = { type: "command" };
  const f = L.envelope(src);
  assert.equal(src.v, undefined); // input untouched
  assert.notEqual(f, src);
});

// --- slot address coercion --------------------------------------------------
// The agent's broker requires an INTEGER slot; the value round-trips through a
// Django CharField and the widget's string data-slot, so D5 must coerce an
// all-digits slot back to a Number before sending or the agent rejects it
// ("malformed addr" -> validation_failed).
ok("slotAddr coerces an all-digits string slot to a Number", () => {
  assert.strictEqual(L.slotAddr("1"), 1);
  assert.strictEqual(L.slotAddr("12"), 12);
  assert.strictEqual(L.slotAddr("0"), 0);
});
ok("slotAddr passes an already-numeric slot through", () => {
  assert.strictEqual(L.slotAddr(3), 3);
});
ok("slotAddr leaves a genuinely non-numeric slot untouched", () => {
  assert.strictEqual(L.slotAddr("slot1"), "slot1");
  assert.strictEqual(L.slotAddr("1a"), "1a");
});

// --- local date/time display (drain banner) ----------------------------------
ok("formatLocalDateTime renders dd.mm.yyyy HH:MM in local time", () => {
  assert.equal(L.formatLocalDateTime(new Date(2026, 9, 18, 10, 5)), "18.10.2026 10:05");
  assert.equal(L.formatLocalDateTime(new Date(2026, 0, 2, 3, 4)), "02.01.2026 03:04");
});
ok("formatLocalDateTime accepts an ISO string", () => {
  const d = new Date("2026-10-18T08:05:00+00:00");
  assert.equal(L.formatLocalDateTime("2026-10-18T08:05:00+00:00"), L.formatLocalDateTime(d));
});
ok("formatLocalDateTime returns empty for missing/invalid input", () => {
  assert.equal(L.formatLocalDateTime(null), "");
  assert.equal(L.formatLocalDateTime(""), "");
  assert.equal(L.formatLocalDateTime("not a date"), "");
});

// -- passive services ----------------------------------------------------
ok("passiveMuteDecision: entering passive mutes", () => {
  const d = L.passiveMuteDecision({ active: false, userUnmuted: false }, { state: "running" });
  assert.deepEqual(d, { active: true, userUnmuted: false, muteNow: true, unmuteNow: false });
});
ok("passiveMuteDecision: entering again forgets an earlier unmute", () => {
  const d = L.passiveMuteDecision({ active: false, userUnmuted: true }, { state: "running" });
  assert.equal(d.muteNow, true);
  assert.equal(d.userUnmuted, false);
});
ok("passiveMuteDecision: user unmute is respected while running", () => {
  const d = L.passiveMuteDecision({ active: true, userUnmuted: true }, { state: "running" });
  assert.equal(d.muteNow, false);
  assert.equal(d.unmuteNow, false);
  assert.equal(d.active, true);
  assert.equal(d.userUnmuted, true);
});
ok("passiveMuteDecision: repeated running frame does not re-mute", () => {
  const d = L.passiveMuteDecision({ active: true, userUnmuted: false }, { state: "running" });
  assert.equal(d.muteNow, false);
});
ok("passiveMuteDecision: leaving restores a passive-imposed mute", () => {
  const d = L.passiveMuteDecision({ active: true, userUnmuted: false }, { state: "stopping" });
  assert.deepEqual(d, { active: false, userUnmuted: false, muteNow: false, unmuteNow: true });
});
ok("passiveMuteDecision: leaving leaves a user-touched mixer alone", () => {
  const d = L.passiveMuteDecision({ active: true, userUnmuted: true }, { state: "off", reason: null });
  assert.equal(d.unmuteNow, false);
  assert.equal(d.active, false);
});
ok("passiveMuteDecision: non-running frames while idle do nothing", () => {
  for (const state of ["starting", "off", "agent_offline", "error"]) {
    const d = L.passiveMuteDecision({ active: false, userUnmuted: false }, { state });
    assert.equal(d.muteNow, false);
    assert.equal(d.unmuteNow, false);
  }
});
ok("passiveBadge: labels match the server-rendered badge", () => {
  assert.deepEqual(L.passiveBadge({ state: "running" }), { label: "Passive: APRS active", level: "ok", detail: "" });
  assert.equal(L.passiveBadge({ state: "starting" }).label, "Passive: APRS starting");
  assert.equal(L.passiveBadge({ state: "stopping" }).label, "Passive: in use");
  assert.equal(L.passiveBadge({ state: "agent_offline" }).level, "off");
  assert.equal(L.passiveBadge({ state: "error", reason: "sa818 timeout" }).label, "Passive: error: sa818 timeout");
});
ok("passiveBadge: idle reasons explain themselves, unknown codes are errors", () => {
  assert.equal(L.passiveBadge({ state: "off", reason: null }).label, "Passive: off");
  const wait = L.passiveBadge({ state: "off", reason: "idle_wait" });
  assert.equal(wait.label, "Passive: off");
  assert.equal(wait.detail, "Waiting for idle");
  assert.equal(L.passiveBadge({ state: "off", reason: "lock_held" }).label, "Passive: in use");
  const err = L.passiveBadge({ state: "off", reason: "no_rx_node" });
  assert.equal(err.level, "error");
  assert.equal(err.label, "Passive: error: no_rx_node");
});

console.log("\n" + passed + " assertions passed");
