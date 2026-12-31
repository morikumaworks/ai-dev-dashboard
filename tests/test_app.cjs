const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const test = require("node:test");
const { createDashboard, quotaView, quotaWindows, runningCounts, sourceStatus, splitAction, validMode } =
  require("../static/app.js");

class Node {
  constructor(tag, text = "") {
    this.tag = tag;
    this.children = [];
    this.value = text;
    this.className = "";
    this.hidden = false;
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = new Map();
    this.style.setProperty = (name, value) => this.style.set(name, value);
    this.classList = {
      contains: name => this.className.split(" ").includes(name),
      remove: name => { this.className = this.className.split(" ").filter(part => part !== name).join(" "); },
    };
  }

  get textContent() {
    return this.value + this.children.map(child => child.textContent).join("");
  }

  set textContent(value) {
    this.value = value;
    for (const child of [...this.children]) child.remove();
  }

  append(...children) {
    for (const child of children) this.insertBefore(child, null);
  }

  insertBefore(child, next) {
    child.remove();
    this.children.splice(next ? this.children.indexOf(next) : this.children.length, 0, child);
    child.parentNode = this;
  }

  remove() {
    if (!this.parentNode) return;
    this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
    this.parentNode = null;
    if (global.document.activeElement === this) global.document.activeElement = null;
  }

  get lastElementChild() { return this.children.at(-1); }
  getAttribute(name) { return this.attributes.get(name); }
  setAttribute(name, value) { this.attributes.set(name, value); }
  querySelector(selector) { return this.children.find(node => node.classList.contains(selector.slice(1))); }
  addEventListener(type, callback) { this.listeners.set(type, callback); }
  click() { this.listeners.get("click")?.(); }
  focus() { global.document.activeElement = this; }
  scrollIntoView() {}

  findAll(predicate) {
    return (predicate(this) ? [this] : []).concat(this.children.flatMap(child => child.findAll(predicate)));
  }

  withClass(name) { return this.findAll(node => node.classList.contains(name)); }

  visibleText() {
    return this.hidden ? "" : this.value + this.children.map(child => child.visibleText()).join("");
  }
}

const html = readFileSync(require.resolve("../static/index.html"), "utf8");

function dashboard(query = "") {
  global.document = { createElement: tag => new Node(tag), activeElement: null };
  const nodes = new Map();
  for (const [, tag, id] of html.matchAll(/<(\w+)\b[^>]*? id="([^"]+)"/g)) {
    const node = new Node(tag);
    if (id.startsWith("tab-")) {
      const count = new Node("span");
      count.className = "n";
      node.append(count);
    }
    if (id.startsWith("kpi-")) {
      for (const name of ["v", "s"]) {
        const child = new Node("span");
        child.className = name;
        node.append(child);
      }
    }
    nodes.set(id, node);
  }
  const get = id => nodes.get(id);
  const locator = { href: `http://localhost:8780/${query}` };
  const ticks = [];
  const render = createDashboard(get, locator,
    { replaceState: (_, __, url) => { locator.href = url.href; } },
    callback => { ticks.push(callback); });
  return { get, render, locator, ticks, tick: now => ticks.forEach(callback => callback(now)) };
}

const source = (code, status = "ok", data = {}) => ({
  code, name: code, status, last_success: "12-02 11:02", ...data,
});
const waiting = index => ({
  source: "B", certainty: "confirmed", id: `FX${index}`, text: "開始を判断", category: "判断待ち（開始）",
});
const warning = index => ({
  source: "X", certainty: "confirmed", task: `WARN${index}`, category: "安全上の警告",
  frame: "demo", end: "12-02 11:00", reasons: ["秘密らしい文字列 1件"],
});
const session = (category, data = {}) => ({
  source: "S", key: "abcdef12", cwd_name: "demo", category, liveness: "alive",
  last_event_at: "12-02 11:00", elapsed_seconds: 4, ...data,
});
const job = (task, state = "running") => ({
  source: "X", task, state, category: state === "running" ? "実行中" : "異常終了",
  elapsed_seconds: 125, log_age_seconds: 7,
});

function snapshot(sections = {}, sources = []) {
  return {
    generated_at: "12-02 11:02",
    sources: ["B", "U", "X", "Q1", "Q2", "S", "C"].map(code =>
      sources.find(entry => entry.code === code) ?? source(code)),
    sections: {
      action: [], running: [], usage: [], next: [], today: [], projects: [], stalls: [],
      safety_warnings: { total: 0, rows: [] }, deps: [], freshness: [], ...sections,
    },
  };
}

test("帯は全文を textContent と title に入れ、同じボタンで展開・折りたたみできる", () => {
  const { get, render } = dashboard();
  const full = '<img src=x onerror=alert(1)>' + "長".repeat(300);
  render(snapshot({ action: [{ ...waiting(1), text: full }] }));
  const [button] = get("action-body").withClass("strip");
  assert.equal(button.tag, "button");
  const [title] = button.withClass("m");
  assert.equal(title.title, `FX1  ${full}`);
  assert.equal(title.textContent, title.title);
  assert.deepEqual(title.children, []);
  assert.equal(button.getAttribute("aria-expanded"), "false");
  button.click();
  assert.equal(button.getAttribute("aria-expanded"), "true");
  button.click();
  assert.equal(button.getAttribute("aria-expanded"), "false");
});

test("残り・取得失敗・古い時点・0%・未取得を個別に判定する", () => {
  const codex = (used, status = "ok") => quotaView(source("Q1", status), { usedPercent: used }, "Q1");
  assert.equal(codex(25).remaining, 75);
  assert.equal(codex(80).tone, "low");
  assert.equal(codex(90).tone, "critical");
  assert.equal(codex(100).remaining, 0);
  assert.equal(codex(100).failure, false);
  assert.equal(codex(100).reason, "");
  assert.equal(codex(undefined, "error").remaining, null);
  assert.match(codex(undefined, "error").reason, /未取得（.+）/);
  assert.equal(codex(undefined, "error").failure, true);
  assert.equal(codex(80, "stale").time, "11:02 時点（古い値）");
  assert.equal(codex(80, "stale").failure, true);
  const window = { remaining: 90, captured_at: "12-02 10:59", source: "get_usage", old: true };
  const claude = quotaView(source("C"), window, "C");
  assert.equal(claude.remaining, 90);
  assert.equal(claude.time, "get_usage（10:59 時点）（古い値）");
  assert.equal(claude.failure, false);
  assert.equal(claude.old, true);
});

test("利用枠の描画で残り少・古い値・取得失敗・異常件数を区別する", () => {
  const { get, render } = dashboard();
  render(snapshot({ usage: [
    { source: "C", data: { five_hour: { remaining: 9, captured_at: "12-02 10:59", source: "get_usage", old: true } } },
    { source: "Q1", data: { primary: { usedPercent: 100, windowDurationMins: 300 } } },
  ] }, [source("Q1", "stale")]));
  const meters = get("usage-body").withClass("meter");
  assert.match(meters[0].textContent, /残り 9%.*残り少.*get_usage（10:59 時点）（古い値）/);
  assert.ok(meters[0].classList.contains("old"));
  assert.ok(meters[1].withClass("track")[0].classList.contains("na"));
  assert.match(meters[1].visibleText(), /—.*未取得/);
  assert.match(meters[2].textContent, /残り 0%/);
  assert.equal(meters[2].withClass("fill")[0].style.get("--w"), "0%");
  assert.ok(meters[2].withClass("track")[0].classList.contains("zero"));
  assert.equal(get("usage-body").withClass("failure").filter(node => !node.hidden).length, 1);
  assert.match(get("kpi-claude-quota").textContent, /9%古い/);
  assert.equal(get("kpi-faults").querySelector(".v").textContent, "0件");
  assert.equal(get("action-body").withClass("empty")[0].textContent, "対応が必要なものはありません");
  assert.match(get("source-marks").textContent, /Q1 △/);
  assert.match(get("panel-freshness").textContent, /古い値・取得失敗Q1/);
});

test("Claude の未取得理由を表示する", () => {
  const { get, render } = dashboard();
  const note = "未取得（どのセッションも get_usage をまだ呼んでいない、または記録の設定前）";
  render(snapshot({}, [source("C", "unavailable", { reason: "NOT_RECORDED", last_success: null, note })]));
  assert.ok(get("usage-body").textContent.includes(note));
  assert.ok(get("kpi-claude-quota").textContent.includes(note));
});

const claudeWindows = {
  five_hour: { remaining: 9, captured_at: "12-03 17:44", resets_at: "12-03 22:09", source: "get_usage" },
  seven_day: { remaining: 0, captured_at: "12-03 18:03", resets_at: "12-03 23:30", source: "get_usage" },
};

function claudeQuotaSnapshot(fiveHourPassed, weekPassed, fiveHour = claudeWindows.five_hour) {
  return snapshot({ usage: [{ source: "C", data: {
    five_hour: { ...fiveHour, reset_passed: fiveHourPassed },
    seven_day: { ...claudeWindows.seven_day, reset_passed: weekPassed },
  } }] });
}

function assertQuotaWaiting(meter, previous) {
  assert.match(meter.visibleText(), /—残量不明（再取得待ち）/);
  assert.ok(meter.withClass("n")[0].textContent.includes(previous));
  assert.equal(meter.withClass("track")[0].className, "track na");
  assert.equal(meter.withClass("fill")[0].className, "fill");
  assert.equal(meter.withClass("fill")[0].style.get("--w"), "0%");
  assert.doesNotMatch(meter.textContent, /残り少/);
  assert.equal(meter.withClass("critical-note").length, 0);
  assert.equal(meter.withClass("low-note").length, 0);
}

for (const [name, fiveHourPassed, weekPassed] of [
  ["5時間枠だけ", true, false],
  ["週枠だけ", false, true],
  ["両方の枠", true, true],
]) {
  test(`Claude の${name}がリセット予定を過ぎると該当枠だけ再取得待ちになる`, () => {
    const { get, render } = dashboard();
    render(claudeQuotaSnapshot(fiveHourPassed, weekPassed));
    const [fiveHour, week] = get("usage-body").withClass("meter");
    const card = get("kpi-claude-quota");
    const previous = "前回 残り 9%（17:44 取得）・リセット予定 22:09 を過ぎています";
    if (fiveHourPassed) {
      assertQuotaWaiting(fiveHour, previous);
      assert.equal(card.querySelector(".v").textContent, "—再取得待ち");
      assert.equal(card.querySelector(".s").textContent, previous);
      assert.equal(card.querySelector(".s").title, previous);
      assert.equal(card.className, "kpi na");
    } else {
      assert.match(fiveHour.visibleText(), /残り 9%残り少/);
      assert.equal(card.querySelector(".v").textContent, "9%残り少");
      assert.equal(card.className, "kpi available");
    }
    if (weekPassed) {
      assertQuotaWaiting(week, "前回 残り 0%（18:03 取得）・リセット予定 23:30 を過ぎています");
    } else {
      assert.match(week.visibleText(), /残り 0%残り少/);
      assert.equal(week.withClass("track")[0].className, "track zero");
    }
  });
}

test("Claude の5時間枠はリセット超過後、新しい記録で通常表示に戻る", () => {
  const { get, render } = dashboard();
  render(claudeQuotaSnapshot(false, false));
  const [meter] = get("usage-body").withClass("meter");
  const card = get("kpi-claude-quota");
  assert.equal(meter.withClass("fill")[0].className, "fill crit");
  assert.equal(card.querySelector(".v").textContent, "9%残り少");

  render(claudeQuotaSnapshot(true, false));
  assertQuotaWaiting(meter, "前回 残り 9%（17:44 取得）・リセット予定 22:09 を過ぎています");
  assert.equal(card.querySelector(".v").textContent, "—再取得待ち");

  render(claudeQuotaSnapshot(false, false, {
    ...claudeWindows.five_hour, remaining: 86, captured_at: "12-03 22:12", resets_at: "12-04 03:12",
  }));
  assert.match(meter.visibleText(), /残り 86%.*get_usage（22:12 時点）/);
  assert.doesNotMatch(meter.textContent, /再取得待ち|前回/);
  assert.equal(meter.withClass("track")[0].className, "track");
  assert.equal(meter.withClass("fill")[0].style.get("--w"), "86%");
  assert.equal(card.querySelector(".v").textContent, "86%");
  assert.match(card.querySelector(".s").textContent, /get_usage（22:12 時点）/);
});

test("Codex の枠は期間で識別し、委譲枠は有効なものを残り回数順に表示する", () => {
  const { get, render } = dashboard();
  const usage = [
    { source: "Q1", data: { primary: { usedPercent: 10, windowDurationMins: 10080 } } },
    { source: "Q2", data: { frames: [
      { frame: "active", expired: 0, remaining_runs: 3, remaining_seconds: 120,
        expires: "明日", consecutive_failures: 1 },
      { frame: "short", expired: 0, remaining_runs: 1 },
      { frame: "expired", expired: 1, remaining_runs: 0 },
    ] } },
  ];
  const quotas = quotaWindows(usage, new Map());
  assert.deepEqual(quotas.codex.map(row => row.remaining), [null, 90]);
  render(snapshot({ usage }));
  const text = get("usage-body").textContent;
  assert.match(text, /short.*残り 3 回active.*残り 2 分.*期限 明日.*連続失敗 1 回/);
  assert.doesNotMatch(text, /expired/);
});

test("Claude の稼働数は有効な状態・生存・鮮度で絞り、Codex は running のみを数える", () => {
  const rows = [
    session("作業中"), session("承認待ち", { liveness: "unknown" }), session("入力待ち"),
    session("作業中", { liveness: "dead" }), session("再起動前の記録"), session("応答完了（待機中）"),
    session("セッション終了"), job("FX1"), job("FX2", "error"),
  ];
  const sources = new Map([["S", source("S")], ["X", source("X")]]);
  assert.deepEqual(runningCounts(rows, sources), { claude: 3, codex: 1 });
  assert.deepEqual(runningCounts([], sources), { claude: 0, codex: 0 });
  sources.set("S", source("S", "stale", { reason: "STALE_AGE" }));
  assert.deepEqual(runningCounts(rows, sources), { claude: null, codex: 1 });
  sources.delete("S");
  assert.equal(runningCounts(rows, sources).claude, null);
  const { get, render } = dashboard();
  render(snapshot({ running: rows }, [source("S", "stale", { reason: "STALE_AGE" })]));
  assert.match(get("kpi-active").textContent, /Claude—Codex1件.*Claude 未取得（S：更新間隔を超過）.*11:02 時点（古い値）/);
  assert.match(get("claude-body").textContent, /—・未取得/);
  assert.match(get("codex-body").textContent, /経過 2 分/);
  assert.doesNotMatch(get("claude-body").textContent, /再起動前の記録Claude/);
});

test("本日の安全上の警告は別の指標と小見出し、過去分は専用タブに出す", () => {
  const { get, render } = dashboard();
  const failure = job("FAILED", "error");
  const approval = session("承認待ち");
  const actions = [warning(1), failure, approval, waiting(2)];
  const groups = splitAction(actions);
  assert.deepEqual([groups.waiting.length, groups.faults.length, groups.warnings.length], [2, 1, 1]);
  render(snapshot({ action: actions, stalls: [failure],
    safety_warnings: { total: 2, rows: [warning(1), warning(2)] } }));
  const text = get("action-body").textContent;
  assert.match(text, /承認待ち.*判断待ち.*異常終了.*確認を推奨（本日の安全上の警告）.*WARN1/);
  assert.doesNotMatch(text, /WARN2/);
  assert.match(get("panel-safety").textContent, /WARN2.*枠 demo.*秘密らしい文字列 1件/);
  assert.doesNotMatch(get("panel-stalls").textContent, /安全上の警告/);
  assert.match(get("kpi-warnings").textContent, /1件累計 2件・対処済みかは不明/);
  assert.equal(get("kpi-waiting").querySelector(".v").textContent, "2件");
  assert.equal(get("kpi-faults").querySelector(".v").textContent, "1件");
});

test("要対応6件、各稼働パネル4件、詳細20件を超えた行は内訳付きで開ける", () => {
  const { get, render } = dashboard();
  render(snapshot({
    action: Array.from({ length: 8 }, (_, i) => waiting(i)),
    running: [...Array.from({ length: 5 }, (_, i) => session("作業中", { key: `demo${i}` })),
      session("セッション終了", { key: "closed" }), ...Array.from({ length: 5 }, (_, i) => job(`JOB${i}`))],
    safety_warnings: { total: 23, rows: Array.from({ length: 23 }, (_, i) => warning(i)) },
  }));
  for (const [panel, limit, extra, label] of [
    ["action-body", 6, 2, "判断待ち（開始） 2件"], ["claude-body", 4, 2, "セッション終了 1件"],
    ["codex-body", 4, 1, "実行中 1件"], ["panel-safety", 20, 3, "安全上の警告 3件"],
  ]) {
    const body = get(panel);
    const [more] = body.withClass("more");
    assert.equal(body.withClass("strip").length, limit);
    assert.match(more.textContent, new RegExp(`ほか ${extra}件を表示`));
    assert.ok(more.textContent.includes(label));
    more.click();
    assert.equal(more.getAttribute("aria-expanded"), "true");
    assert.equal(body.withClass("strip").length, limit + extra);
    more.click();
    assert.equal(body.withClass("strip").length, limit);
  }
});

test("差分更新とキーボード操作でタブ・選択・フォーカス・全文・追加行・スクロールを保つ", () => {
  const { get, render, locator } = dashboard("?mode=summary&tab=safety");
  const rows = Array.from({ length: 24 }, (_, i) => warning(i));
  const payload = snapshot({ safety_warnings: { total: 24, rows } });
  render(payload);
  const panel = get("panel-safety");
  const [more] = panel.withClass("more");
  more.click();
  const strip = panel.withClass("strip")[22];
  strip.focus();
  strip.click();
  panel.scrollTop = 135;
  rows[22] = { ...rows[22], reasons: ["宣言外の変更 2件"] };
  rows.unshift(warning(100));
  render({ ...payload, generated_at: "12-02 11:03" });
  assert.equal(panel.hidden, false);
  assert.equal(get("tab-safety").getAttribute("aria-selected"), "true");
  assert.equal(get("tab-safety").tabIndex, 0);
  assert.equal(global.document.activeElement, strip);
  assert.equal(panel.scrollTop, 135);
  assert.equal(panel.withClass("strip")[23], strip);
  assert.equal(strip.getAttribute("aria-expanded"), "true");
  assert.match(strip.textContent, /宣言外の変更 2件/);
  assert.equal(panel.withClass("more")[0], more);
  assert.equal(more.getAttribute("aria-expanded"), "true");
  assert.equal(panel.withClass("strip").length, 25);

  const keys = (tab, key) => get(`tab-${tab}`).listeners.get("keydown")({ key, preventDefault() {} });
  keys("safety", "ArrowRight");
  assert.equal(get("tab-deps").getAttribute("aria-selected"), "true");
  keys("deps", "Home");
  keys("next", "ArrowLeft");
  assert.equal(get("tab-bots").getAttribute("aria-selected"), "true");
  keys("bots", "ArrowLeft");
  assert.equal(get("tab-freshness").getAttribute("aria-selected"), "true");
  keys("freshness", "Home");
  keys("next", "End");
  assert.equal(global.document.activeElement, get("tab-bots"));
  get("action-mode").click();
  render(payload);
  assert.equal(get("details").hidden, true);
  assert.equal(new URL(locator.href).searchParams.get("mode"), "action");
  assert.equal(new URL(locator.href).searchParams.get("tab"), "bots");
  get("kpi-warnings").click();
  assert.equal(get("details").hidden, false);
  assert.equal(get("tab-safety").getAttribute("aria-selected"), "true");
  assert.equal(strip.getAttribute("aria-expanded"), "true");
});

test("詳細の補助情報と従来の URL を表示できる", () => {
  const { get, render } = dashboard("?mode=detail");
  assert.equal(validMode("detail"), "summary");
  assert.equal(validMode("toString"), "summary");
  for (const code of ["S", "C"]) {
    const stale = source(code, "stale", { reason: "NOT_RECORDED", note: "設定前" });
    assert.equal(sourceStatus(stale), "11:02 時点の値（今回は記録が見つかりません）");
    assert.equal(sourceStatus({ ...stale, status: "unavailable" }), "設定前");
  }
  render(snapshot({
    next: [{ source: "B", title: "例", status: "状".repeat(100), next_step: "確認", note: "AI の推定" }],
    projects: [{ id: "FX1", group: "FX分析", category: "進行中" }],
    today: [{ source: "Q2", total_runs: 6, frames: [{ frame: "demo", runs: 6 }] }],
    freshness: [{ source: "S", corrupt: 1, skipped: 2, hidden: 3 }],
    running: [session("異常終了の疑い", { liveness: "dead", task_hint: "FX1" })],
  }));
  assert.match(get("panel-next").textContent, /次の一手 確認.*状{100}.*AI の推定/);
  assert.match(get("panel-projects").textContent, /FX分析.*進行中 1件/);
  assert.match(get("panel-today").textContent, /6 回.*終了した枠を含む.*demo 6 回/);
  assert.match(get("panel-freshness").textContent, /破損 1 件.*スキップ 2 件.*24時間経過で非表示 3 件/);
  assert.match(get("claude-body").textContent, /異常終了の疑い.*FX1.*プロセス終了を確認/);
});

test("0件は通常表示、変更のあった指標だけ一度強調する", () => {
  const { get, render } = dashboard();
  const card = get("kpi-waiting");
  render(snapshot());
  assert.match(card.textContent, /0件なし/);
  assert.equal(card.classList.contains("act"), false);
  assert.equal(get("action").classList.contains("has-actions"), false);

  const changed = snapshot({ action: [waiting(1)] });
  render(changed);
  assert.equal(card.classList.contains("changed"), true);
  assert.equal(card.classList.contains("act"), true);
  assert.equal(get("action").classList.contains("has-actions"), true);
  assert.equal(get("kpi-active").classList.contains("changed"), false);
  card.listeners.get("animationend")();
  render(changed);
  assert.equal(card.classList.contains("changed"), false);
});

test("格子は幅に応じて6・3・2列になり、帯に省略・展開のスタイルがある", () => {
  const css = readFileSync(require.resolve("../static/app.css"), "utf8");
  assert.match(css, /\.kpis\{[^}]*repeat\(6,minmax\(0,1fr\)\)/);
  for (const [width, columns] of [[1599, 3], [1199, 2]]) {
    assert.ok(css.split(`@media (max-width:${width}px)`)[1].split("}")[0]
      .includes(`repeat(${columns},minmax(0,1fr))`));
  }
  assert.match(css, /\.strip \.b\{[^}]*min-width:0/);
  assert.match(css, /\.strip \.m\{[^}]*text-overflow:ellipsis;white-space:nowrap/);
  assert.match(css, /\.strip\[aria-expanded=true\][^{]*\{[^}]*white-space:normal/);
  assert.match(css, /prefers-reduced-motion:no-preference/);
  assert.doesNotMatch(css, /(?:\.panel-body|\.tab-body|\.usage)[^{}]*\{[^}]*(?:overflow(?:-y)?:auto|(?:^|;)height:)/m);
});


test("B と U が欠けた集計は確認済み件数の下限か未取得を示し、要対応の確認済み行を残す", () => {
  const { get, render } = dashboard();
  for (const code of ["B", "U"]) {
    const actions = [{ ...waiting(1), source: code === "B" ? "U" : "B" }, warning(2)];
    render(snapshot({ action: actions }, [source(code, "error", { note: "読み取れません" })]));
    assert.equal(get("kpi-waiting").querySelector(".v").textContent, "1件以上");
    assert.equal(get("kpi-waiting").querySelector(".s").textContent, `${code}：取得失敗`);
    assert.equal(get("kpi-faults").querySelector(".v").textContent, "—");
    assert.equal(get("kpi-faults").querySelector(".s").textContent, `未取得（${code}：読み取れません）`);
    assert.equal(get("kpi-warnings").querySelector(".v").textContent, "1件");
    const body = get("action-body");
    assert.match(body.withClass("na")[0].textContent, /を取得できないため、判断待ち・停滞は不明です/);
    assert.equal(body.withClass("strip").length, 2);
    assert.doesNotMatch(body.visibleText(), /対応が必要なものはありません/);
  }
});

test("Claude の未導入・取得失敗・古い値・取得済みで指標と要対応の先頭が切り替わる", () => {
  const { get, render } = dashboard();
  const actions = Array.from({ length: 4 }, (_, i) => waiting(i));
  const stalls = Array.from({ length: 2 }, (_, i) => ({
    ...job(`STOP${i}`, "error"), source: "B", category: "中断", certainty: "confirmed",
  }));
  const sections = { action: [...actions, ...stalls], stalls };
  const value = id => get(`kpi-${id}`).querySelector(".v").textContent;
  const note = id => get(`kpi-${id}`).querySelector(".s").textContent;
  const first = () => get("action-body").children[1].children[0];
  const notRecorded = { reason: "NOT_RECORDED", last_success: null };
  const c = source("C", "unavailable", { ...notRecorded,
    note: "未取得（どのセッションも get_usage をまだ呼んでいない、または記録の設定前）" });

  render(snapshot(sections, [source("S", "unavailable", notRecorded), c]));
  assert.deepEqual([value("waiting"), value("faults")], ["4件", "2件"]);
  for (const id of ["waiting", "faults", "active"]) {
    assert.match(note(id), /Claude 分は未導入/);
  }
  assert.equal(note("claude-quota"), c.note);
  assert.equal(first().className, "hint source-note");
  assert.match(first().textContent, /Claude のセッションは未導入/);
  assert.equal(first().title, first().textContent);

  for (const s of [
    source("S", "error", { last_success: null, reason: "READ_FAILED" }),
    source("S", "unavailable", { reason: "NOT_RECORDED" }),
  ]) {
    render(snapshot(sections, [s, c]));
    assert.deepEqual([value("waiting"), value("faults")], ["4件以上", "2件以上"]);
    for (const id of ["waiting", "faults"]) assert.equal(note(id), "S：取得失敗");
    assert.equal(first().className, "empty na");
    assert.match(first().textContent, /Claude セッションを取得できない/);
    render(snapshot({}, [s, c]));
    assert.deepEqual([value("waiting"), value("faults")], ["—", "—"]);
    for (const id of ["waiting", "faults"]) assert.match(note(id), /^未取得（S：.+）$/);
    render(snapshot({ stalls: [{ ...stalls[0], certainty: "estimated" }] }, [s, c]));
    assert.equal(value("faults"), "—");
  }

  render(snapshot(sections, [source("S", "stale"), source("C", "stale")]));
  assert.deepEqual([value("waiting"), value("faults")], ["4件", "2件"]);
  for (const id of ["waiting", "faults"]) assert.match(note(id), /S：11:02 時点（古い値）/);
  assert.equal(first().className, "empty na");
  assert.match(first().textContent, /11:02 時点（古い値）/);

  render(snapshot(sections));
  assert.deepEqual([value("waiting"), value("faults")], ["4件", "2件"]);
  for (const id of ["waiting", "faults"]) assert.doesNotMatch(note(id), /未導入|取得失敗|古い値/);
  assert.ok(first().classList.contains("strip"));
});

test("指標カードの補足は省略付きの1行で、Claude の長い理由を title に保持する", () => {
  const css = readFileSync(require.resolve("../static/app.css"), "utf8");
  const noteRules = [...css.matchAll(/[^{}]*\.kpi\b[^{}]*\.s\b[^{}]*\{([^}]+)\}/g)]
    .map(([, declarations]) => declarations);
  assert.ok(noteRules.some(rule => /white-space:nowrap/.test(rule) &&
    /overflow:hidden/.test(rule) && /text-overflow:ellipsis/.test(rule)));
  for (const rule of noteRules) assert.doesNotMatch(rule, /white-space:(?!nowrap)[^;}]+/);
  const { get, render } = dashboard();
  const reason = "取得できない理由".repeat(50);
  render(snapshot({}, [source("S", "error", { note: reason })]));
  for (const id of ["waiting", "faults", "active"]) {
    const note = get(`kpi-${id}`).querySelector(".s");
    assert.ok(note.textContent.includes(reason));
    assert.equal(note.title, note.textContent);
  }
});

test("一覧見出しは Claude の稼働中と Codex の実行中だけを数える", () => {
  const { get, render } = dashboard();
  const running = [session("セッション終了"), job("STOP", "error")];
  render(snapshot({ running }));
  assert.match(get("claude-summary").textContent, /^稼働中 0件 ・ 終了・再起動前の記録 1件$/);
  assert.equal(get("codex-summary").textContent, "実行中 0件");
  assert.match(get("codex-body").visibleText(), /STOP/);
  render(snapshot({ running: [...running, session("作業中"), job("RUN")] }));
  assert.match(get("claude-summary").textContent, /^稼働中 1件/);
  assert.equal(get("codex-summary").textContent, "実行中 1件");
});

test("古い B と X の指標は時点を示し、最新の要対応が0件だと断定しない", () => {
  const { get, render } = dashboard();
  render(snapshot({}, [source("B", "stale"), source("X", "stale", { last_success: "12-02 10:58" })]));
  for (const [id, stamp] of [["waiting", "11:02"], ["warnings", "10:58"], ["faults", "10:58"]]) {
    const card = get(`kpi-${id}`);
    assert.equal(card.querySelector(".v").textContent, "0件");
    assert.ok(card.querySelector(".s").textContent.includes(`${stamp} 時点（古い値）`));
  }
  assert.match(get("kpi-active").querySelector(".s").textContent, /Codex 10:58 時点（古い値）/);
  assert.match(get("action-body").visibleText(), /現在の判断待ち・停滞は不明です/);
  assert.doesNotMatch(get("action-body").visibleText(), /対応が必要なものはありません/);
});

for (const [code, values, missingMetrics] of [
  ["S", ["Claude—", "Codex1件"], ["waiting", "faults"]],
  ["X", ["Claude1件", "Codex—"], ["warnings", "faults"]],
]) {
  test(`${code} だけ未取得でも稼働中の主表示にもう一方の件数が出る`, () => {
    const { get, render } = dashboard();
    render(snapshot({ running: [session("作業中"), job("FX1")] },
      [source(code, "unavailable", { note: "取得できない理由".repeat(50) })]));
    const card = get("kpi-active");
    assert.deepEqual(card.querySelector(".v").withClass("activity-value").map(node => node.textContent), values);
    assert.match(card.querySelector(".s").textContent, new RegExp(`未取得（${code}：`));
    for (const key of missingMetrics) assert.equal(get(`kpi-${key}`).querySelector(".v").textContent, "—");
    assert.doesNotMatch(get("action-body").visibleText(), /対応が必要なものはありません/);
  });
}

test("追加行を閉じたままの新着更新で全文と別の行のフォーカスが残る", () => {
  const { get, render } = dashboard();
  const rows = Array.from({ length: 5 }, (_, i) => job(`JOB${i}`));
  render(snapshot({ running: rows }));
  const body = get("codex-body");
  const [first, second, focused, opened] = body.withClass("strip");
  opened.click();
  focused.focus();
  rows.unshift(job("NEW"));
  render(snapshot({ running: rows }));
  assert.deepEqual(body.withClass("strip").slice(1), [first, focused, opened]);
  assert.match(body.withClass("strip")[0].textContent, /NEW/);
  assert.ok(!body.withClass("strip").includes(second));
  assert.equal(opened.getAttribute("aria-expanded"), "true");
  assert.equal(global.document.activeElement, focused);
  assert.equal(body.withClass("more")[0].getAttribute("aria-expanded"), "false");
  assert.match(body.withClass("more")[0].textContent, /ほか 2件/);

  rows.unshift(job("NEWER"));
  render(snapshot({ running: rows }));
  assert.deepEqual(body.withClass("strip").slice(2), [focused, opened]);
  assert.equal(opened.getAttribute("aria-expanded"), "true");
  assert.equal(global.document.activeElement, focused);
  assert.match(body.withClass("more")[0].textContent, /ほか 3件/);
});

test("警告500件の見本は20件ずつ描画し、取得上限の100件で止まる", t => {
  const { get, render } = dashboard("?tab=safety");
  let described = 0;
  const rows = Array.from({ length: 100 }, (_, i) => ({
    ...warning(i),
    get reasons() {
      described++;
      return ["宣言外の変更 1件"];
    },
  }));
  const payload = snapshot({ safety_warnings: { total: 500, rows } });
  const start = performance.now();
  render(payload);
  const initialMs = performance.now() - start;
  const panel = get("panel-safety");
  assert.equal(panel.withClass("strip").length, 20);
  assert.equal(described, 20);
  assert.match(get("tab-safety").textContent, /500/);
  assert.match(panel.visibleText(), /以前の警告は 400件/);

  const nextPage = performance.now();
  panel.withClass("more")[0].click();
  const nextMs = performance.now() - nextPage;
  assert.equal(panel.withClass("strip").length, 40);
  assert.equal(described, 60);
  for (const count of [60, 80, 100]) {
    const further = panel.withClass("more").find(node => node.textContent.startsWith("さらに表示"));
    further.click();
    assert.equal(panel.withClass("strip").length, count);
  }
  assert.equal(panel.withClass("more").length, 1);
  assert.match(panel.withClass("more")[0].textContent, /閉じる/);
  t.diagnostic(`偽DOMの描画時間 初回20行 ${initialMs.toFixed(2)} ms、40行への展開 ${nextMs.toFixed(2)} ms`);
});

test("Bot は一覧・取得状況・要対応に状態と件数を表示する", () => {
  const { get, render } = dashboard("?tab=bots");
  const data = snapshot({
    bots: {
      rows: [
        { id: "sample", name: "巡回確認", state: "stale", origin: "status.json",
          last_run: "12-02 08:00", observed_at: "12-02 09:00",
          last_job: { result: "timeout", exit_code: 0 },
          history: { succeeded: 4, failed: 2, skipped: 1, last_failure: "12-02 07:00" } },
        { id: "remote", state: "ledger_only", origin: "台帳のみ", location: "vps" },
        { id: "timer", state: "idle", origin: "systemd", next_run: "—（単調時計）" },
        { id: "removed", state: "not_installed", origin: "systemd" },
        { id: "broken", state: "unavailable", origin: "status.json" },
        { id: "scope", state: "out_of_scope", origin: "台帳のみ" },
        { id: "ID 不正", state: "ledger_only", origin: "台帳のみ" },
        { id: "ID 重複", state: "ledger_only", origin: "台帳のみ" },
      ],
      pm: [{ id: "DEMO-1", stopped: true, pending: 3, turns: 0, max_turns: 10 }],
      normal: 1,
      action_count: 5,
    },
    action: [
      { source: "BT", id: "sample", category: "stale", count: 1, certainty: "confirmed" },
      { source: "PM", id: "DEMO-1", key: "stop", category: "STOP", count: 1 },
      { source: "PM", id: "DEMO-1", key: "pending", category: "未回答の上申", count: 3 },
    ],
    freshness: [{ source: "BT", origin: "D0", status: "蓄積なし" }],
  });
  data.sources.push(source("BT"), source("PM"));
  render(data);
  const panel = get("panel-bots");
  assert.equal(get("tab-bots").getAttribute("aria-selected"), "true");
  assert.equal(get("tab-bots").querySelector(".n").textContent, "5");
  assert.equal(panel.hidden, false);
  assert.equal(panel.findAll(node => node.tag === "table").length, 2);
  assert.deepEqual(panel.withClass("bot-total").map(node => node.textContent),
    ["正常1", "要確認1", "失敗0", "不明など6"]);
  assert.match(panel.textContent, /◌鮮度切れ.*未導入.*取得不能.*照会対象外/);
  assert.match(panel.textContent, /最新結果.*timeout（終了コード 0）.*成功 4/s);
  assert.match(panel.textContent, /—（単調時計）/);
  assert.match(panel.textContent, /ID 不正.*ID 重複/s);
  assert.match(panel.textContent, /成功 4・失敗 2・スキップ 1.*最後の失敗 12-02 07:00/);
  assert.match(panel.textContent, /DEMO-1あり3件0 \/ 10不明 \/ 不明/);
  assert.match(get("action-body").textContent, /鮮度切れ.*STOP.*未回答の上申.*3件/);
  assert.match(get("action-summary").textContent, /異常など 5件/);
  assert.match(get("panel-freshness").textContent, /Bot D0.*蓄積なし/);

  const table = panel.withClass("bot-table")[0];
  table.parentNode.open = true;
  table.scrollLeft = 100;
  table.focus();
  data.sections.bots.rows[0].observed_at = "12-02 09:01";
  render(data);
  assert.equal(global.document.activeElement, panel.withClass("bot-table")[0]);
  assert.equal(global.document.activeElement.scrollLeft, 100);
});


test("Bot カードは異常順・台帳順で並び、印・履歴・次回予定を表示する", t => {
  const { get, render, tick, ticks } = dashboard("?tab=bots");
  let now = Date.parse("2026-12-09T12:00:00+09:00");
  t.mock.method(Date, "now", () => now);
  const rows = ["idle", "stale", "running", "unknown", "degraded", "failed", "paused"].map(
    state => ({ id: state, name: state, state }));
  Object.assign(rows[5], {
    last_run_at: "2026-12-09T11:33:00+09:00",
    next_run_at: "2026-12-09T12:27:00+09:00",
    runs: [
      { result: "failed", at: "2026-12-09T11:33:00+09:00", exit_code: 1 },
      { result: "succeeded", at: "2026-12-09T10:39:00+09:00", exit_code: 0 },
      { result: "skipped", at: "2026-12-09T09:45:00+09:00", exit_code: null },
    ],
  });
  Object.assign(rows[1], { next_run_at: "2026-12-09T12:05:00+09:00", interval: 600 });
  const data = snapshot({ bots: { rows } });
  data.sections.bots.generated_at_iso = "2026-12-09T12:00:00+09:00";
  render(data);
  const panel = get("panel-bots");
  assert.deepEqual(panel.withClass("bot-name").map(node => node.children[0].textContent),
    ["failed", "stale", "degraded", "unknown", "paused", "running", "idle"]);
  const badges = panel.withClass("bot-badge");
  assert.deepEqual(badges.map(node => node.textContent),
    ["✕失敗", "◌鮮度切れ", "▲一部失敗", "–不明", "–停止中", "◉実行中", "●待機"]);
  assert.equal(badges[0].getAttribute("aria-label"), "失敗");
  const runs = panel.withClass("bot-run");
  assert.deepEqual(runs.map(node => node.textContent), ["✕", "■", "□"]);
  assert.match(runs[0].title, /^2026-12-09T11:33:00\+09:00 ／ 失敗 ／ 終了コード 1$/);
  assert.equal(panel.withClass("bot-runs")[0].getAttribute("role"), "group");
  assert.equal(panel.withClass("bot-runs")[1].textContent, "履歴なし");
  const countdowns = panel.withClass("bot-countdown");
  const meters = panel.findAll(node => node.tag === "progress");
  assert.equal(countdowns[0].textContent, "次回まで 27分");
  assert.equal(countdowns[6].textContent, "—");
  assert.deepEqual(meters.map(node => node.value), [0.5, 0.5]);
  assert.match(meters[1].getAttribute("aria-label"), /期待間隔からの推定/);
  tick(now + 1000);
  assert.deepEqual(meters.map(node => node.value), [0.5, 0.5]);
  now += 30000;
  render(data);
  assert.ok(meters[0].value > 0.5);
  const previousValue = meters[0].value;
  now += 31.5 * 60000;
  tick();
  assert.equal(countdowns[0].textContent, "遅れ 5分");
  assert.ok(countdowns[0].classList.contains("bot-late"));
  assert.equal(meters[0].value, previousValue);
  render(data);
  assert.equal(meters[0].value, 1);
  assert.equal(ticks.length, 1);
});

test("Bot の状態変化だけを強調し、再描画で詳細とフォーカスを保持する", t => {
  const { get, render, tick, ticks } = dashboard("?tab=bots");
  let now = Date.parse("2026-12-09T12:00:00+09:00");
  t.mock.method(Date, "now", () => now);
  const rows = [
    { id: "…", card_key: "000000000001", name: "FX：毎時分析", state: "running" },
    { id: "…", card_key: "000000000002", state: "idle" },
  ];
  const data = snapshot({ bots: { rows, pm: [{ id: "DEMO-1" }] } });
  render(data);
  const panel = get("panel-bots");
  const details = () => panel.withClass("bot-details");
  assert.equal(panel.withClass("bot-changed").length, 0);
  assert.deepEqual(details().map(node => node.open), [false, false, false, false]);
  assert.deepEqual(details().slice(-2).map(node => node.children[1].children[0].tag), ["table", "table"]);
  assert.equal(details()[0].children[0].getAttribute("aria-label"), "FX：毎時分析 の詳細");
  assert.equal(details()[1].children[0].getAttribute("aria-label"), "… の詳細");
  details()[0].open = true;
  details()[0].children[0].focus();
  details()[2].open = true;
  rows[1].state = "failed";
  rows[0].observed_at = "12-09 12:01";
  now += 30000;
  render(data);
  assert.deepEqual(details().map(node => node.open), [false, true, true, false]);
  assert.equal(global.document.activeElement, details()[1].children[0]);
  assert.deepEqual(panel.withClass("bot-changed").map(node =>
    node.withClass("bot-name")[0].children[0].textContent), ["…"]);
  tick(now + 5000);
  assert.equal(panel.withClass("bot-changed").length, 0);
  rows[1].observed_at = "12-09 12:02";
  now += 30000;
  render(data);
  assert.equal(panel.withClass("bot-changed").length, 0);
  const [original] = rows.splice(0, 1);
  rows.unshift({ id: "…", card_key: "000000000003", state: "running" });
  render(data);
  assert.deepEqual(details().map(node => node.open), [false, false, true, false]);
  assert.equal(panel.withClass("bot-changed").length, 0);
  rows.push(original);
  render(data);
  assert.deepEqual(details().map(node => node.open), [false, false, true, true, false]);
  assert.equal(panel.withClass("bot-changed").length, 0);
  assert.equal(ticks.length, 1);
});

test("Bot の取得時刻が90秒を超えると警告し、同じ内容の新しい取得でも回復する", t => {
  const { get, render, tick } = dashboard("?tab=bots");
  let now = Date.parse("2026-12-09T12:00:10+09:00");
  t.mock.method(Date, "now", () => now);
  const data = snapshot({
    bots: { rows: [{ id: "a", state: "idle" }] },
    freshness: [{ source: "BT", origin: "D0", status: "取得済み" }],
  });
  const bots = data.sections.bots;
  const bt = source("BT");
  data.sources.push(bt, source("PM"));
  bots.generated_at_iso = "2026-12-09T12:00:10+09:00";
  render(data);
  const panel = get("panel-bots");
  const [warning] = panel.withClass("bot-stale-warning");
  const [card] = panel.withClass("bot-card");
  assert.equal(warning.hidden, false);
  assert.equal(warning.textContent, "表示が古い（最終更新 —）");

  bots.bt_updated_at = "2026-12-09T12:00:00+09:00";
  render(data);
  assert.match(panel.textContent, /最終更新 12:00:00 ／ D0 履歴 取得済み/);
  now = Date.parse("2026-12-09T12:01:30+09:00");
  tick();
  assert.equal(warning.hidden, true);
  now += 1000;
  tick();
  assert.equal(warning.hidden, false);
  assert.equal(warning.textContent, "表示が古い（最終更新 12:00:00）");
  assert.equal(panel.withClass("bot-display-stale").length, 1);
  bots.generated_at_iso = "2026-12-09T12:01:31+09:00";
  render(data);
  assert.equal(warning.hidden, false);
  bots.bt_updated_at = bots.generated_at_iso;
  render(data);
  assert.equal(warning.hidden, true);
  assert.equal(panel.withClass("bot-display-stale").length, 0);
  assert.equal(panel.withClass("bot-card")[0], card);
  bt.status = "stale";
  bots.generated_at_iso = "2026-12-09T12:02:11+09:00";
  now += 40000;
  render(data);
  assert.equal(warning.hidden, false);
  assert.equal(warning.textContent, "表示が古い（最終更新 12:01:31）");
  bt.status = "ok";
  bots.bt_updated_at = bots.generated_at_iso;
  render(data);
  assert.equal(warning.hidden, true);
  assert.match(panel.textContent, /最終更新 12:02:11 ／ D0 履歴 取得済み/);

  now += 1000;
  bots.bt_updated_at = "2026-12-09T12:02:12+09:00";
  render(data);
  tick(now + 90000);
  assert.equal(warning.hidden, false);
  assert.equal(warning.textContent, "表示が古い（最終更新 12:02:12）");
});

test("Bot の脈動と状態変化のアニメーションは reduced motion で止まる", () => {
  const css = readFileSync(require.resolve("../static/app.css"), "utf8");
  assert.match(css, /@media \(prefers-reduced-motion: reduce\)\s*\{[^}]*\.bot-changed\.bot-state-transition,[^}]*\.bot-running \.bot-symbol\{animation:none\}/);
});
