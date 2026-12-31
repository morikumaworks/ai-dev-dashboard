"use strict";

const SAFETY_WARNING = "安全上の警告";
const SAFETY_NOTE = "対処済みかは記録がないため不明";
const CERTAINTY = {
  confirmed: "確認済", estimated: "推定", not_recorded: "未記載", unavailable: "取得不能",
};
const REASONS = {
  NOT_RECORDED: "記録なし", NOT_FETCHED: "初回取得を待っています",
  STALE_AGE: "更新間隔を超過", READ_FAILED: "読み取り失敗",
  PARSE_FAILED: "解析失敗", IMPORT_FAILED: "取得処理の読み込み失敗",
  COMMAND_TIMEOUT: "取得処理が時間切れ", COMMAND_FAILED: "取得処理が異常終了",
  FETCH_FAILED: "取得失敗", INPUT_TOO_LARGE: "入力上限を超過",
};
const SOURCE_STATES = {
  ok: ["取得済み", "✓", "done"],
  stale: ["古い値", "△", "attention"],
  error: ["取得失敗", "!", "fault"],
  unavailable: ["取得不能", "—", "pending"],
};

function validMode(value) {
  return value === "action" ? "action" : "summary";
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function clockTime(value) {
  return value?.slice(-5) ?? "—";
}

function age(seconds) {
  if (seconds == null) return "—";
  if (seconds < 60) return `${seconds} 秒`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 時間`;
  return `${Math.floor(seconds / 86400)} 日`;
}

function sourceStatus(source) {
  if (source?.status === "stale" && source.last_success) {
    let event = "取得失敗";
    if (source.reason === "STALE_AGE") event = "更新間隔を超過";
    if (source.reason === "NOT_RECORDED") event = "今回は記録が見つかりません";
    return `${clockTime(source.last_success)} 時点の値（${event}）`;
  }
  if (source?.reason === "NOT_RECORDED") return source.note ?? "記録なし";
  return SOURCE_STATES[source?.status]?.[0] ?? "取得不能";
}

function sourceCodes(row) {
  return Array.isArray(row.source) ? row.source : [row.source];
}

function staleValues(row, sources) {
  return sourceCodes(row).filter(code => sources.get(code)?.status === "stale")
    .map(code => `${code} ${sourceStatus(sources.get(code))}`);
}

function claudeTitle(row) {
  return ["Claude", row.cwd_name, row.key].filter(Boolean).join(" ");
}

function claudeTone(category) {
  if (["エラー", "異常終了の疑い"].includes(category)) return "fault";
  if (["承認待ち", "入力待ち"].includes(category)) return "attention";
  return category === "作業中" ? "running" : "pending";
}

function rowDetails(row, sources) {
  if (row.source === "S" && row.key) {
    const liveness = { alive: "生存確認済み", dead: "プロセス終了を確認", unknown: "生存未確認" };
    return [row.task_hint ?? "対応なし", `最終イベント ${row.last_event_at}`,
      `経過 ${age(row.elapsed_seconds)}`, liveness[row.liveness], ...staleValues(row, sources)];
  }
  return [
    sourceCodes(row).join("・"),
    `[${CERTAINTY[row.certainty] ?? "未記載"}]`,
    row.frame && `枠 ${row.frame}`,
    row.start && `開始 ${row.start}`,
    row.end && `終了 ${row.end}`,
    row.log_age_seconds != null && `ログ更新から ${age(row.log_age_seconds)}`,
    row.updated_at && `更新 ${row.updated_at}`,
    ...(row.reasons ?? []),
    ...staleValues(row, sources),
  ];
}

function refreshMessage(results, sources) {
  return Object.entries(results).map(([code, result]) => {
    let text = "取得不能";
    if (result.status === "skipped") {
      text = `間隔内のため省略・あと ${result.retry_after_seconds} 秒`;
    } else if (result.status === "in_progress") {
      text = "取得中";
    } else if (result.status === "executed") {
      const status = sources.get(code)?.status;
      text = status === "ok" ? "取得した" : "取得を試行・失敗";
    }
    return `${code} ${text}`;
  }).join(" ／ ");
}

const TABS = ["next", "today", "projects", "stalls", "safety", "deps", "freshness", "bots"];
const ACTIVE_CLAUDE = ["作業中", "承認待ち", "入力待ち"];
const WAITING = ["判断待ち", "判断待ち（開始）", "承認待ち", "入力待ち"];
const HISTORICAL_CLAUDE = ["セッション終了", "再起動前の記録"];
const TONES = {
  attention: "s-act", fault: "s-err", running: "s-run", safety: "s-safe", done: "s-done",
};

function unavailable(source, fallback, code) {
  return `未取得（${code ? `${code}：` : ""}${source?.note ?? REASONS[source?.reason] ?? fallback ?? "値の記載なし"}）`;
}

function claudeNotIntroduced(source) {
  return source?.status === "unavailable" && source.reason === "NOT_RECORDED" && !source.last_success;
}

function countLabel(count, source, label) {
  if (count == null) return `—・${unavailable(source)}`;
  return `${label} ${count}件`;
}

function splitAction(rows) {
  const waiting = rows.filter(row => WAITING.includes(row.category));
  const warnings = rows.filter(row => row.category === SAFETY_WARNING);
  const faults = rows.filter(row => !WAITING.includes(row.category) && row.category !== SAFETY_WARNING);
  return { waiting, warnings, faults };
}

function runningCounts(rows, sources) {
  const s = sources.get("S");
  const x = sources.get("X");
  return {
    claude: s?.status === "ok" ? rows.filter(row => row.source === "S" &&
      ACTIVE_CLAUDE.includes(row.category) && row.liveness !== "dead").length : null,
    codex: ["ok", "stale"].includes(x?.status) ?
      rows.filter(row => row.source === "X" && row.state === "running").length : null,
  };
}

function quotaView(source, window, code) {
  const percent = code === "C" ? window?.remaining :
    Number.isFinite(window?.usedPercent) ? 100 - window.usedPercent : null;
  const recorded = Number.isFinite(percent) ? Number(percent.toFixed(2)) : null;
  const reset = window?.resets_at ?? window?.resetsAt;
  const resetPassed = code === "C" && window?.reset_passed === true;
  const known = recorded != null && !resetPassed;
  const stamp = (code === "C" ? window?.captured_at : null) ?? source?.last_success;
  const old = known && (source?.status === "stale" || (code === "C" && window?.old === true));
  const time = stamp ? `${clockTime(stamp)} 時点` : "";
  const getUsage = code === "C" && window?.source === "get_usage" && time;
  const missingUsage = code === "C" && claudeNotIntroduced(source) ? source.note : null;
  let detail = (getUsage ? `get_usage（${time}）` : time || (old ? "時刻不明" : "")) +
    (old ? "（古い値）" : "");
  if (resetPassed) {
    const previous = recorded == null ? "残量不明" : `残り ${recorded}%`;
    const captured = window.captured_at ? `${clockTime(window.captured_at)} 取得` : "取得時刻不明";
    const scheduled = reset ? `リセット予定 ${clockTime(reset)} ` : "リセット予定時刻";
    detail = `前回 ${previous}（${captured}）・${scheduled}を過ぎています`;
  }
  return {
    remaining: known ? recorded : null,
    reset,
    time: detail,
    resetPassed,
    old,
    failure: ["stale", "error"].includes(source?.status),
    tone: known && percent <= 20 ? (percent <= 10 ? "critical" : "low") : "",
    reason: resetPassed ? "残量不明（再取得待ち）" :
      known ? "" : missingUsage ?? unavailable(source, window ? "使用率の記載なし" : undefined),
  };
}

function quotaWindows(rows, sources) {
  const data = new Map(rows.map(row => [row.source, row.data]));
  const claude = data.get("C");
  const codex = data.get("Q1");
  const windows = [codex?.primary, codex?.secondary].filter(Boolean);
  // 期間が記載されていない従来の主枠・副枠は位置で補う。
  function named(minutes, index) {
    const exact = windows.find(window => window.windowDurationMins === minutes);
    const fallback = [codex?.primary, codex?.secondary][index];
    return exact ?? (fallback?.windowDurationMins == null ? fallback : undefined);
  }
  return {
    claude: [claude?.five_hour, claude?.seven_day].map(window => quotaView(sources.get("C"), window, "C")),
    codex: [named(300, 0), named(10080, 1)].map(window => quotaView(sources.get("Q1"), window, "Q1")),
    frames: data.get("Q2")?.frames?.filter(frame => frame.expired === 0).sort((a, b) =>
      (a.remaining_runs ?? Infinity) - (b.remaining_runs ?? Infinity)),
  };
}

function rowKey(row) {
  return JSON.stringify([row.source, row.key, row.id ?? row.task, row.frame, row.start, row.start ? null : row.end,
    row.id || row.task || row.key ? null : row.title]);
}

function describe(key, row, sources) {
  let title = [row.id ?? row.task, row.title ?? row.text ?? (key === "action" ? row.status : null)]
    .filter(Boolean).join("  ");
  let state = row.category ?? row.status ?? CERTAINTY[row.certainty];
  let tone = "pending";
  const details = rowDetails(row, sources);
  if (row.source === "S") {
    title = claudeTitle(row);
    tone = claudeTone(row.category);
  } else if (row.category === SAFETY_WARNING) {
    tone = "safety";
    details.push(SAFETY_NOTE);
  } else if (key === "action") {
    tone = WAITING.includes(row.category) ? "attention" : "fault";
    if (row.source === "BT" || row.source === "PM") {
      state = BOT_STATES[row.category] ?? row.category;
      title = `${title}（${row.count}件）`;
    }
    if (row.category?.startsWith("判断待ち")) details.push("待ち時間 未記載");
  } else if (key === "running") {
    tone = row.state === "running" && row.category !== "停滞の疑い" ? "running" : "fault";
    if (row.elapsed_seconds != null) details.unshift(`経過 ${age(row.elapsed_seconds)}`);
  } else if (key === "next") {
    state = row.treatment ?? "次の候補";
    details.unshift(row.next_step && `次の一手 ${row.next_step}`, row.status);
    details.push(row.note);
  } else if (key === "stalls") {
    tone = row.category ? "fault" : "pending";
    details.unshift(row.note);
  } else if (key === "today") {
    tone = "done";
    if (row.source === "Q2") {
      title = "Codex の本日の実行回数（終了した枠を含む）";
      state = row.total_runs == null ? unavailable(sources.get("Q2")) : `${row.total_runs} 回`;
      tone = row.total_runs == null ? "pending" : "done";
      details.unshift(...row.frames.map(frame => `${frame.frame} ${frame.runs} 回`));
    }
  } else if (key === "deps") {
    title = row.note;
  }
  details.push(row.warning);
  return {
    key: rowKey(row),
    title: title || state || "記載なし", state: state ?? "未記載", tone,
    detail: details.filter(Boolean).join(" ・ "),
  };
}

function item(key, title, state, detail, tone = "pending") {
  return { key, title, state, detail, tone };
}

function projects(rows, sources) {
  const groups = new Map();
  for (const row of rows) {
    if (row.category === "補足") continue;
    if (!groups.has(row.group)) groups.set(row.group, new Map());
    groups.get(row.group).set(row.id, row.category);
  }
  return [...groups].map(([group, tasks]) => {
    const counts = new Map();
    for (const category of tasks.values()) counts.set(category, (counts.get(category) ?? 0) + 1);
    return item(group, group, `${tasks.size}件`, [...counts].map(([state, count]) =>
      `${state} ${count}件`).concat(staleValues({ source: ["B", "U"] }, sources)).join(" ・ "));
  });
}

function freshness(rows, sources) {
  const result = [...sources.values()].map(source => item(source.code, `${source.code} ${source.name}`,
    source.status === "stale" ? "古い値・取得失敗" : sourceStatus(source),
    [sourceStatus(source), REASONS[source.reason], `最終試行 ${source.last_attempt ?? "—"}`,
      `最終成功 ${source.last_success ?? "—"}`, `経過 ${age(source.age_seconds)}`,
      `次の取得 ${source.next_at ?? "—"}`].filter(Boolean).join(" ・ "),
    SOURCE_STATES[source.status]?.[2]));
  for (const row of rows) {
    if (row.source === "BT" && row.origin) {
      const detail = row.origin === "D0" ? row.status :
        `対象 ${row.count}件 ・ 取得不能 ${row.unavailable}件 ・ 鮮度切れ ${row.stale}件 ・ 未導入 ${row.not_installed}件`;
      result.push(item(`bot-${row.origin}`, `Bot ${row.origin}`, row.status ?? "内訳", detail,
        row.unavailable || row.stale || row.status === "一部または全部が取得不能" ? "fault" : "pending"));
    } else if (row.error_count != null) {
      result.push(item("board", "管理ボード", row.error_count ? `解析失敗 ${row.error_count}件` : "記載時刻",
        `最終更新の記載 ${row.last_updated ?? "—"} ・ ファイル更新 ${row.mtime}`,
        row.error_count ? "fault" : "pending"));
    } else if (row.source === "U" && row.id) {
      result.push(item(row.id, row.id, "タスク更新記録", `ファイル更新 ${row.mtime}`));
    } else if (row.source === "S") {
      result.push(item("session-counts", "Claude セッション記録", "集計",
        `破損 ${row.corrupt} 件 ・ スキップ ${row.skipped} 件 ・ 24時間経過で非表示 ${row.hidden} 件`,
        row.corrupt ? "fault" : "pending"));
    } else if (row.parse_failures) {
      result.push(item("parse-failures", "Codex 実行記録", "解析失敗", `${row.parse_failures}件`, "fault"));
    }
  }
  return result;
}

function setText(node, value) {
  if (node.textContent !== value) node.textContent = value;
}

function setClass(node, value) {
  if (node.className !== value) node.className = value;
}

function titled(node, value) {
  setText(node, value);
  if (node.title !== value) node.title = value;
}

function mount(parent, nodes) {
  const focused = document.activeElement;
  nodes.forEach((node, index) => {
    const current = parent.children[index] ?? null;
    if (current !== node) {
      // moveBefore preserves focus during a reorder on browsers that support it.
      if (parent.moveBefore && node.parentNode === parent) parent.moveBefore(node, current);
      else parent.insertBefore(node, current);
    }
  });
  while (parent.children.length > nodes.length) parent.lastElementChild.remove();
  if (focused && focused !== document.activeElement && nodes.includes(focused)) {
    focused.focus({ preventScroll: true });
  }
}

function createStrip() {
  const button = element("button", null, "strip");
  const state = element("span", null, "k");
  const content = element("span", null, "b");
  const title = element("span", null, "m");
  const detail = element("span", null, "d");
  content.append(title, detail);
  button.append(state, content);
  button.type = "button";
  button.setAttribute("aria-expanded", "false");
  button.addEventListener("click", () => {
    button.setAttribute("aria-expanded", String(button.getAttribute("aria-expanded") !== "true"));
  });
  return { button, state, title, detail };
}

function breakdown(rows) {
  const counts = new Map();
  for (const row of rows) {
    const label = row.kind ?? row.state;
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return [...counts].map(([label, count]) => `${label} ${count}件`).join("・");
}

function createList(parent, limit, grid = false, paged = false) {
  const list = element("div", null, grid ? "grid2" : "");
  const message = element("p", null, "empty");
  const group = element("h3", "確認を推奨（本日の安全上の警告）", "group-label");
  const more = element("button", null, "more");
  const further = paged ? element("button", null, "more") : null;
  const remainder = paged ? element("p", null, "hint history-remainder") : null;
  const strips = new Map();
  const notices = [];
  let pages = 1;
  let data;
  parent.append(message, list);
  more.type = "button";
  more.addEventListener("click", () => {
    pages = pages > 1 ? 1 : 2;
    render(...data);
  });
  if (further) {
    further.type = "button";
    further.addEventListener("click", () => {
      pages++;
      render(...data);
    });
  }

  function render(rows, empty = "0件・なし", notice = false, history) {
    data = [rows, empty, notice, history];
    message.hidden = Array.isArray(notice) || rows.length > 0 && !notice;
    setClass(message, notice === true ? "empty na" : "empty");
    setText(message, empty);
    const visible = Array.isArray(notice) ? notice.map(({ text, informational }, index) => {
      const node = notices[index] ??= element("p");
      setClass(node, informational ? "hint source-note" : "empty na");
      titled(node, text);
      return node;
    }) : [];
    const occurrences = new Map();
    const entries = rows.map(row => {
      const id = paged ? rowKey(row) : row.key;
      const occurrence = (occurrences.get(id) ?? 0) + 1;
      occurrences.set(id, occurrence);
      const key = JSON.stringify([id, occurrence]);
      const existing = strips.get(key);
      const pinned = existing && (existing.button === document.activeElement ||
        existing.button.getAttribute("aria-expanded") === "true");
      return { row, key, existing, pinned };
    });
    // Reserve the base slots before filling them in source order.
    let slots = Math.max(0, limit - entries.filter(entry => entry.pinned).length);
    const selected = [];
    const overflow = [];
    for (const entry of entries) {
      if (entry.pinned || (slots > 0 && !entry.row.archived)) {
        selected.push(entry);
        if (!entry.pinned) slots--;
      } else {
        overflow.push(entry);
      }
    }
    const additional = pages === 1 ? [] : paged ? overflow.slice(0, limit * (pages - 1)) : overflow;
    if (overflow.length) {
      const label = pages > 1 ? `追加の ${additional.length}件を閉じる` :
        `ほか ${overflow.length}件を表示（${paged ? `${SAFETY_WARNING} ${overflow.length}件` :
          breakdown(overflow.map(entry => entry.row))}）`;
      titled(more, label);
      more.setAttribute("aria-expanded", String(pages > 1));
    }
    let warned = false;
    const displayed = new Set([...selected, ...additional]);
    for (const entry of entries) {
      if (!displayed.has(entry)) continue;
      const { row, key, existing } = entry;
      if (row.group && !warned) {
        visible.push(group);
        warned = true;
      }
      const view = paged ? describe("safety", row, history.sources) : row;
      const strip = existing ?? createStrip();
      strips.set(key, strip);
      setClass(strip.button, `strip ${TONES[view.tone] ?? "s-idle"}`);
      titled(strip.state, view.state);
      titled(strip.title, view.title);
      titled(strip.detail, view.detail);
      const full = [view.state, view.title, view.detail].filter(Boolean).join(" ／ ");
      if (strip.button.title !== full) strip.button.title = full;
      strip.detail.hidden = !view.detail;
      visible.push(strip.button);
    }
    if (overflow.length) visible.push(more);
    if (paged) {
      const remaining = overflow.length - additional.length;
      if (pages > 1 && remaining > 0) {
        titled(further, `さらに表示（残り ${remaining}件）`);
        visible.push(further);
      }
      const omitted = history.total - rows.length;
      if (omitted > 0) {
        setText(remainder, `最新 ${rows.length}件を表示対象としています。以前の警告は ${omitted}件です。`);
        visible.push(remainder);
      }
    }
    for (const key of strips.keys()) {
      const [id, occurrence] = JSON.parse(key);
      if ((occurrences.get(id) ?? 0) < occurrence) strips.delete(key);
    }
    const moveFocus = further && document.activeElement === further && !visible.includes(further);
    mount(list, visible);
    if (moveFocus && visible.includes(more)) more.focus({ preventScroll: true });
  }
  return render;
}

function createMeter(parent, label) {
  const meter = element("div", null, "meter");
  const heading = element("div", null, "row");
  const value = element("b");
  const low = element("em");
  const track = element("div", null, "track");
  const fill = element("div", null, "fill");
  const note = element("div", null, "n");
  const prefix = element("small", "残り ");
  const amount = element("span");
  const suffix = element("small", "%");
  value.append(prefix, amount, suffix);
  track.setAttribute("aria-hidden", "true");
  heading.append(element("span", label), value, low);
  track.append(fill);
  meter.append(heading, track, note);
  parent.append(meter);
  let previousWidth;
  return quota => {
    const known = quota.remaining != null;
    setText(amount, known ? String(quota.remaining) : "—");
    prefix.hidden = suffix.hidden = !known;
    setText(low, quota.tone ? "残り少" : "");
    low.hidden = !quota.tone;
    setClass(low, quota.old || quota.resetPassed ? "" : quota.tone === "critical" ? "critical-note" : "low-note");
    setClass(meter, `meter${quota.old ? " old" : known ? "" : " na"}`);
    setClass(track, `track${quota.old ? " old" : ""}${!known ? " na" : quota.remaining === 0 ? " zero" : ""}`);
    setClass(fill, `fill${quota.tone === "critical" ? " crit" : quota.tone ? " low" : ""}`);
    const width = `${Math.max(0, Math.min(100, quota.remaining ?? 0))}%`;
    if (previousWidth !== width) fill.style.setProperty("--w", width);
    previousWidth = width;
    setText(note, [quota.reason, known && `リセット予定 ${quota.reset ?? "未記載"}`, quota.time]
      .filter(Boolean).join(" ／ "));
  };
}

function createUsage(parent) {
  const columns = element("div", null, "ucols");
  const groups = new Map();
  for (const [key, label] of [["claude", "Claude"], ["codex", "Codex"]]) {
    const column = element("div", null, "uc");
    const heading = element("h3", `${label}（公式）`);
    const failure = element("span", "取得失敗", "failure");
    heading.append(failure);
    column.append(heading);
    groups.set(key, { failure, meters: [createMeter(column, "5時間枠"), createMeter(column, "週枠")] });
    columns.append(column);
  }
  const heading = element("h3", "独自の委譲枠（残りの少ない順）", "hint");
  const frameNotice = element("p", null, "hint");
  const frames = element("div", null, "delegated");
  parent.append(columns, heading, frameNotice, frames);
  const renderFrames = createList(frames, 4, true);
  return (quotas, source) => {
    for (const [key, { failure, meters }] of groups) {
      failure.hidden = !quotas[key].some(quota => quota.failure);
      meters.forEach((render, index) => render(quotas[key][index]));
    }
    setText(frameNotice, ["error", "stale"].includes(source?.status) ?
      `取得失敗 ・ ${sourceStatus(source)}` : "");
    frameNotice.hidden = !frameNotice.textContent;
    const rows = quotas.frames?.map(frame => item(frame.frame, frame.frame,
      frame.remaining_runs == null ? "残り — 回" : `残り ${frame.remaining_runs} 回`,
      `残り ${age(frame.remaining_seconds)} ・ 期限 ${frame.expires ?? "—"} ・ 連続失敗 ${frame.consecutive_failures ?? "—"} 回`,
      frame.remaining_runs === 0 ? "attention" : "pending"));
    renderFrames(rows ?? [], rows ? "0件・なし" : `—・${unavailable(source)}`, !rows);
  };
}

function createKpi(card) {
  const value = card.querySelector(".v");
  const number = element("span", "—");
  const unit = element("small");
  const badge = element("em");
  const note = card.querySelector(".s");
  value.textContent = "";
  value.append(number, unit, badge);
  let previous;
  card.addEventListener("animationend", () => card.classList.remove("changed"));
  return (amount, suffix, tone, detail, mark = "") => {
    const text = String(amount ?? "—");
    const changed = previous !== undefined && previous !== text;
    const appearance = `kpi ${amount == null ? "na" : tone}`;
    const animating = card.classList.contains("changed");
    if (changed && animating) {
      card.classList.remove("changed");
      void card.offsetWidth;
    }
    setClass(card, appearance + (changed || animating ? " changed" : ""));
    previous = text;
    setText(number, text);
    setText(unit, amount == null ? "" : suffix);
    setText(badge, mark);
    titled(note, detail);
  };
}

function oldCount(source) {
  return source.last_success ? `${clockTime(source.last_success)} 時点（古い値）` : "時点不明（古い値）";
}

function createActivityKpi(card) {
  const value = card.querySelector(".v");
  const note = card.querySelector(".s");
  value.textContent = "";
  setClass(value, "v activity-values");
  const entries = ["Claude", "Codex"].map(label => {
    const entry = element("span", null, "activity-value");
    const name = element("small", label);
    const count = element("span");
    entry.append(name, count);
    value.append(entry);
    return { entry, count, label };
  });
  let previous;
  card.addEventListener("animationend", () => card.classList.remove("changed"));
  return (counts, s, x) => {
    const notes = [];
    entries.forEach(({ entry, count, label }, index) => {
      const amount = index === 0 ? counts.claude : counts.codex;
      const source = index === 0 ? s : x;
      const old = source?.status === "stale";
      setClass(entry, `activity-value${amount == null ? " na" : old ? " old" : amount ? " running" : ""}`);
      setText(count, amount == null ? "—" : `${amount}件`);
      if (index === 0 && claudeNotIntroduced(source)) notes.push("Claude 分は未導入");
      else if (amount == null) notes.push(`${label} ${unavailable(source, old ? "古い値" : undefined, index === 0 ? "S" : "X")}`);
      if (old) notes.push(`${label} ${oldCount(source)}`);
    });
    const text = value.textContent;
    const changed = previous !== undefined && previous !== text;
    const animating = card.classList.contains("changed");
    if (changed && animating) {
      card.classList.remove("changed");
      void card.offsetWidth;
    }
    const running = entries.some(({ entry }) => entry.classList.contains("running"));
    setClass(card, `kpi activity${running ? " run" : ""}${changed || animating ? " changed" : ""}`);
    previous = text;
    titled(note, notes.join(" ／ "));
  };
}

const BOT_STATES = {
  running: "実行中", idle: "待機", paused: "停止中", degraded: "一部失敗",
  failed: "失敗", disabled: "無効", stale: "鮮度切れ", unavailable: "取得不能",
  not_installed: "未導入", out_of_scope: "照会対象外", ledger_only: "台帳のみ", unknown: "不明",
};

function botTable(label, columns, rows) {
  const wrapper = element("div", null, "bot-table");
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-label", label);
  wrapper.tabIndex = 0;
  const table = element("table");
  const head = element("thead");
  const heading = element("tr");
  for (const column of columns) {
    const cell = element("th", column);
    cell.setAttribute("scope", "col");
    heading.append(cell);
  }
  head.append(heading);
  const body = element("tbody");
  for (const [id, ...values] of rows) {
    const row = element("tr");
    const name = element("th", id);
    name.setAttribute("scope", "row");
    row.append(name);
    for (const value of values) row.append(element("td", value ?? "不明"));
    body.append(row);
  }
  table.append(element("caption", label), head, body);
  wrapper.append(table);
  return wrapper;
}

function botHistory(history) {
  if (!history) return "—";
  return `成功 ${history.succeeded}・失敗 ${history.failed}・スキップ ${history.skipped} ／ 最後の失敗 ${history.last_failure ?? "—"}`;
}

function botLatestResult(job) {
  if (!job) return "—";
  return job.exit_code == null ? job.result : `${job.result}（終了コード ${job.exit_code}）`;
}

const BOT_GROUPS = { failed: 0, degraded: 1, stale: 1, running: 3, idle: 4 };
const BOT_SYMBOLS = { failed: "✕", degraded: "▲", stale: "◌", running: "◉", idle: "●" };
const BOT_RUNS = {
  succeeded: ["■", "成功"], failed: ["✕", "失敗"], skipped: ["□", "スキップ"],
};

function botRunStrip(runs) {
  const strip = element("div", runs.length ? null : "履歴なし", "bot-runs");
  strip.setAttribute("role", "group");
  strip.setAttribute("aria-label", "直近10回（新しい順）");
  for (const run of runs) {
    const [symbol, label] = BOT_RUNS[run.result];
    const mark = element("span", symbol, `bot-run bot-${run.result}`);
    mark.title = `${run.at} ／ ${label} ／ 終了コード ${run.exit_code ?? "—"}`;
    mark.setAttribute("role", "img");
    mark.setAttribute("aria-label", mark.title);
    strip.append(mark);
  }
  return strip;
}

function updateBotCountdown({ next, label }, now) {
  if (!Number.isFinite(next)) return;
  const remaining = next - now;
  const minutes = Math.ceil(Math.abs(remaining) / 60000);
  const late = remaining < 0;
  setText(label, `${late ? "遅れ" : "次回まで"} ${minutes}分`);
  setClass(label, late ? "bot-countdown bot-late" : "bot-countdown");
}

function createBotPanel(panel, scheduleTick) {
  let previous;
  let generatedAt;
  let botUpdatedAt;
  let botSourceStale = false;
  let updateTime = "—";
  let cards = new Map();
  let disclosures = new Map();
  const openCards = new Set();
  const warning = element("p", null, "bot-stale-warning");
  warning.setAttribute("role", "status");
  const meta = element("p", null, "bot-meta");
  const content = element("div", null, "bot-content");
  panel.append(warning, content);

  function tick(now = Date.now()) {
    const stale = !Number.isFinite(botUpdatedAt) || now - botUpdatedAt > 90000 ||
      botSourceStale || now - generatedAt > 90000;
    warning.hidden = !stale;
    setText(warning, stale ? `表示が古い（最終更新 ${updateTime}）` : "");
    setClass(content, stale ? "bot-content bot-display-stale" : "bot-content");
    for (const card of cards.values()) {
      updateBotCountdown(card.schedule, now);
      if (now >= card.changedUntil) card.node.classList.remove("bot-changed");
    }
  }
  warning.hidden = true;
  scheduleTick?.(tick);

  function redrawSchedules(now = Date.now()) {
    for (const { schedule: { next, start, progress } } of cards.values()) {
      if (Number.isFinite(start)) {
        progress.value = Math.min(1, Math.max(0, (now - start) / (next - start)));
      }
    }
    tick(now);
  }

  function appendDetails(key, label, parent, body, open, ariaLabel) {
    const details = element("details", null, "bot-details");
    const summary = element("summary", label);
    if (ariaLabel) summary.setAttribute("aria-label", ariaLabel);
    details.open = open ?? false;
    details.append(summary, body);
    parent.append(details);
    disclosures.set(key, { details, summary, body });
  }

  return (data, sources, d0) => {
    generatedAt = Date.parse(data?.generated_at_iso);
    botUpdatedAt = Date.parse(data?.bt_updated_at);
    updateTime = data?.bt_updated_at?.slice(11, 19) ?? "—";
    setText(meta, `最終更新 ${updateTime} ／ D0 履歴 ${d0 ?? "不明"}`);
    const botSource = sources.get("BT");
    botSourceStale = botSource?.status !== "ok";
    const pmSource = sources.get("PM");
    const version = JSON.stringify([data?.rows, data?.pm, botSource?.status, pmSource?.status]);
    if (previous === version) {
      redrawSchedules();
      return;
    }
    previous = version;

    const priorDetails = disclosures;
    const priorCards = cards;
    const active = document.activeElement;
    const focused = [...priorDetails].find(([, nodes]) => nodes.summary === active || nodes.body === active);
    disclosures = new Map();
    cards = new Map();
    content.textContent = "";
    const now = Date.now();
    const rows = data?.rows ?? [];
    const counts = [0, 0, 0, 0, 0];
    for (const key of priorCards.keys()) {
      if (typeof key !== "string") continue;
      if (priorDetails.get(key).details.open) openCards.add(key);
      else openCards.delete(key);
    }
    const ranked = rows.map(row => {
      const rank = BOT_GROUPS[row.state] ?? 2;
      counts[rank]++;
      const key = row.card_key ?? Symbol();
      return { row, rank, key };
    }).sort((a, b) => a.rank - b.rank);

    const totals = element("div", null, "bot-totals");
    for (const [label, count, tone] of [
      ["正常", counts[3] + counts[4], "idle"], ["要確認", counts[1], "stale"],
      ["失敗", counts[0], "failed"], ["不明など", counts[2], "unknown"],
    ]) {
      const total = element("div", null, `bot-total bot-${tone}`);
      total.append(element("span", label), element("strong", String(count)));
      totals.append(total);
    }
    content.append(totals, meta);
    if (botSource?.status !== "ok") {
      content.append(element("p", botSource?.status === "stale" ?
        "Bot 台帳は前回取得時点の値です" : "Bot 台帳の取得状況は不明です"));
    }

    for (const { row, key } of ranked) {
      const prior = priorCards.get(key);
      const stateChanged = prior && prior.state !== row.state;
      const changedUntil = stateChanged ? now + 5000 : prior?.changedUntil ?? 0;
      const card = element("article", null, "bot-card" +
        (changedUntil > now ? " bot-changed" : "") + (stateChanged ? " bot-state-transition" : ""));
      const line = element("div", null, "bot-card-line");
      const state = BOT_STATES[row.state] ?? "不明";
      const badge = element("span", null, `bot-badge bot-${row.state}`);
      const symbol = element("span", BOT_SYMBOLS[row.state] ?? "–", "bot-symbol");
      symbol.setAttribute("aria-hidden", "true");
      badge.setAttribute("aria-label", state);
      badge.setAttribute("role", "img");
      badge.append(symbol, element("span", state));

      const runs = row.runs ?? [];
      const name = element("div", null, "bot-name");
      name.append(element("strong", row.name || row.id),
        element("span", `最終実行 ${row.last_run ?? "—"} ／ ${botLatestResult(row.last_job ?? runs[0])}`));

      const timer = element("div", null, "bot-schedule");
      const label = element("span", "—", "bot-countdown");
      const progress = element("progress");
      progress.max = 1;
      const next = Date.parse(row.next_run_at);
      const last = Date.parse(row.last_run_at);
      const start = last < next ? last : row.interval > 0 ? next - row.interval * 1000 : NaN;
      progress.setAttribute("aria-label", last < next ? "前回から次回までの経過割合" :
        "次回までの経過割合（期待間隔からの推定）");
      timer.append(label);
      if (Number.isFinite(start)) timer.append(progress);
      line.append(badge, name, botRunStrip(runs), timer);
      card.append(line);

      const fields = element("dl", null, "bot-fields");
      for (const [field, value] of [
        ["段階", row.stage], ["場所", row.location], ["理由", row.reason],
        ["観測時刻", row.observed_at], ["取得元", row.origin], ["持ち主", row.owner],
        ["通知先", row.notification], ["直近10回（D0）", botHistory(row.history)],
      ]) {
        fields.append(element("dt", field), element("dd", value ?? "—"));
      }
      appendDetails(key, "詳細", card, fields, openCards.has(key), `${row.name || row.id} の詳細`);
      cards.set(key, { node: card, state: row.state, changedUntil,
        schedule: { next, start, label, progress } });
      content.append(card);
    }

    function appendTable(label, columns, rows) {
      const table = botTable(label, columns, rows);
      const prior = priorDetails.get(label);
      appendDetails(label, label, content, table, prior?.details.open);
      if (prior) table.scrollLeft = prior.body.scrollLeft;
    }
    if (rows.length) {
      appendTable("定期 Bot", ["ID", "名前", "段階", "場所", "状態", "理由", "最終実行",
        "次回予定", "観測時刻", "取得元", "持ち主", "通知先", "最新結果", "直近10回（D0）"], rows.map(row => [
        row.id, row.name, row.stage, row.location, BOT_STATES[row.state], row.reason ?? "—",
        row.last_run ?? "—", row.next_run ?? "—", row.observed_at ?? "—", row.origin,
        row.owner, row.notification, botLatestResult(row.last_job), botHistory(row.history),
      ]));
    }
    const pm = data?.pm ?? [];
    if (pmSource?.status !== "ok") {
      content.append(element("p", pmSource?.status === "stale" ?
        "agent-hub PM 台帳は前回取得時点の値です" : "agent-hub PM 台帳の取得状況は不明です"));
    }
    if (pm.length) {
      appendTable("agent-hub PM 台帳", ["タスク ID", "STOP", "未回答の上申",
        "本日の turns / 上限", "本日の requests / 上限", "OWNER 有効期限", "観測時刻"],
      pm.map(row => [row.id, row.stopped == null ? "不明" : row.stopped ? "あり" : "なし",
        row.pending == null ? "不明" : `${row.pending}件`,
        `${row.turns ?? "不明"} / ${row.max_turns ?? "不明"}`,
        `${row.requests ?? "不明"} / ${row.max_requests ?? "不明"}`,
        row.expires_at, row.observed_at]));
    }
    if (focused) {
      const [key, old] = focused;
      const current = disclosures.get(key);
      const target = active === old.summary ? current?.summary : current?.body;
      (target ?? panel).focus({ preventScroll: true });
    }
    redrawSchedules(now);
  };
}

function createDashboard(get, locator = location, browserHistory = history, scheduleTick) {
  const root = get("dashboard");
  const details = get("details");
  const tabButtons = TABS.map(key => get(`tab-${key}`));
  const panels = TABS.map(key => get(`panel-${key}`));
  const tabCounts = tabButtons.map(button => button.querySelector(".n"));
  const lists = panels.map((panel, index) => TABS[index] === "bots" ?
    createBotPanel(panel, scheduleTick) : createList(panel, 20, true, TABS[index] === "safety"));
  const renderAction = createList(get("action-body"), 6);
  const renderClaude = createList(get("claude-body"), 4, true);
  const renderCodex = createList(get("codex-body"), 4, true);
  const renderUsage = createUsage(get("usage-body"));
  const marks = new Map();
  for (const code of ["B", "U", "X", "Q1", "Q2", "G", "S", "C"]) {
    const mark = element("span", `${code} —`, "pending");
    mark.title = `${code}・取得待ち`;
    mark.setAttribute("role", "img");
    mark.setAttribute("aria-label", mark.title);
    get("source-marks").append(mark);
    marks.set(code, mark);
  }
  const cards = [
    ["waiting", "action"], ["warnings", "safety"], ["faults", "stalls"], ["active", "claude"],
    ["claude-quota", "usage"], ["codex-quota", "usage"],
  ];
  const kpis = cards.map(([name, target]) => {
    const card = get(`kpi-${name}`);
    card.addEventListener("click", () => {
      if (TABS.includes(target)) {
        select("summary", target);
        get(`tab-${target}`).focus();
        details.scrollIntoView({ block: "nearest" });
      } else {
        if (target !== "action") select("summary", tab);
        get(target).focus({ preventScroll: true });
        get(target).scrollIntoView({ block: "nearest" });
      }
    });
    return name === "active" ? createActivityKpi(card) : createKpi(card);
  });
  const query = new URL(locator.href).searchParams;
  let mode;
  let tab;

  function select(nextMode, nextTab) {
    mode = validMode(nextMode);
    tab = TABS.includes(nextTab) ? nextTab : "next";
    setClass(root, mode === "action" ? "action-mode" : "");
    for (const key of ["usage", "claude", "codex", "details"]) get(key).hidden = mode === "action";
    for (const key of ["summary", "action"]) {
      get(`${key}-mode`).setAttribute("aria-pressed", String(key === mode));
    }
    tabButtons.forEach((button, index) => {
      const active = TABS[index] === tab;
      button.setAttribute("aria-selected", String(active));
      button.tabIndex = active ? 0 : -1;
      panels[index].hidden = !active;
    });
    const url = new URL(locator.href);
    url.searchParams.set("mode", mode);
    url.searchParams.set("tab", tab);
    if (url.href !== locator.href) browserHistory.replaceState(null, "", url);
  }

  for (const key of ["summary", "action"]) {
    get(`${key}-mode`).addEventListener("click", () => select(key, tab));
  }
  tabButtons.forEach((button, index) => {
    button.addEventListener("click", () => select(mode, TABS[index]));
    button.addEventListener("keydown", event => {
      const destinations = {
        ArrowLeft: (index + TABS.length - 1) % TABS.length,
        ArrowRight: (index + 1) % TABS.length,
        Home: 0,
        End: TABS.length - 1,
      };
      const next = destinations[event.key];
      if (!Number.isInteger(next)) return;
      event.preventDefault();
      select(mode, TABS[next]);
      tabButtons[next].focus();
    });
  });
  select(query.get("mode"), query.get("tab"));

  return status => {
    const sections = status.sections;
    const sources = new Map(status.sources.map(source => [source.code, source]));
    const s = sources.get("S");
    const x = sources.get("X");
    setText(get("fetched"), `取得 ${status.generated_at}（30秒ごとに更新）`);
    for (const [code, mark] of marks) {
      const source = sources.get(code);
      const [label, symbol, tone] = SOURCE_STATES[source?.status] ?? SOURCE_STATES.unavailable;
      setClass(mark, tone === "done" ? "ok" : tone);
      setText(mark, `${code} ${symbol}`);
      const title = [`${code} ${source?.name ?? ""}`, label, sourceStatus(source), REASONS[source?.reason]]
        .filter((part, index, parts) => part && parts.indexOf(part) === index).join(" ・ ");
      if (mark.title !== title) {
        mark.title = title;
        mark.setAttribute("aria-label", title);
      }
    }

    const actions = splitAction(sections.action);
    const stalls = sections.stalls;
    const warnings = sections.safety_warnings;
    const counts = runningCounts(sections.running, sources);
    const quotas = quotaWindows(sections.usage, sources);
    const sessionsNotIntroduced = claudeNotIntroduced(s);
    const hasData = codes => codes.some(code => ["ok", "stale"].includes(sources.get(code)?.status));
    const xKnown = hasData(["X"]);
    const approval = actions.waiting.filter(row => row.category === "承認待ち").length;
    const faults = stalls.filter(row => row.category);
    const metrics = [
      { codes: ["B", "U", "S"], rows: actions.waiting, tone: "act",
        detail: approval ? `承認待ちのセッション ${approval}件を含む` :
          actions.waiting.length ? "判断・承認・入力" : "なし" },
      { codes: ["X"], rows: actions.warnings, tone: "safe",
        detail: `${actions.warnings.length ? "" : "なし・"}累計 ${warnings.total}件・対処済みかは不明` },
      { codes: ["B", "U", "X", "S"], rows: faults, tone: "err",
        detail: faults.length ? breakdown(faults.map(row => ({ state: row.category }))) : "なし" },
    ];
    metrics.forEach(({ codes, rows, tone, detail }, index) => {
      const notIntroduced = codes.includes("S") && sessionsNotIntroduced;
      const missing = codes.filter(code => !hasData([code]) && !(code === "S" && notIntroduced));
      const stale = codes.filter(code => sources.get(code)?.status === "stale");
      const failed = missing.filter(code => {
        const source = sources.get(code);
        return source?.status === "error" || (source?.status === "unavailable" && source.last_success);
      });
      const confirmed = failed.length ? rows.filter(row =>
        (row.certainty === "confirmed" || (row.source === "S" && row.key && row.category !== "異常終了の疑い")) &&
        sourceCodes(row).every(code => sources.get(code)?.status === "ok")).length : 0;
      const lowerBound = confirmed > 0;
      const amount = lowerBound ? confirmed : missing.length ? null : rows.length;
      const notes = missing.map(code => lowerBound && failed.includes(code) ? `${code}：取得失敗` :
        unavailable(sources.get(code), undefined, code))
        .concat(stale.map(code => `${code}：${oldCount(sources.get(code))}`));
      if (notIntroduced) notes.push("Claude 分は未導入");
      if (!missing.length) notes.push(detail);
      kpis[index](amount, "件", stale.length ? "stale" : amount ? tone : "", notes.join(" ／ "),
        lowerBound ? "以上" : "");
    });
    kpis[3](counts, s, x);
    [quotas.claude[0], quotas.codex[0]].forEach((quota, index) => {
      if (quota.resetPassed) {
        kpis[4 + index](null, "%", "", quota.time, "再取得待ち");
        return;
      }
      kpis[4 + index](quota.remaining, "%", quota.old ? "" : "available",
        [quota.reason,
          quota.reset && `リセット ${clockTime(quota.reset)}`, quota.time]
          .filter(Boolean).join(" ／ "), quota.old ? "古い" : quota.tone ? "残り少" : "");
    });

    const actionRows = [...actions.waiting, ...actions.faults, ...actions.warnings].map(row => ({
      ...describe("action", row, sources), group: row.category === SAFETY_WARNING,
      kind: row.category,
    }));
    const actionSources = [
      ["B", "board", "判断待ち・停滞"], ["U", "更新記録", "判断待ち・停滞"],
      ["X", "Codex 実行記録", "異常・停滞・安全上の警告"], ["S", "Claude セッション", "承認待ち・入力待ち・異常"],
    ];
    if (sources.has("BT")) actionSources.push(["BT", "Bot 台帳", "Bot の失敗・鮮度切れ"]);
    if (sources.has("PM")) actionSources.push(["PM", "agent-hub PM 台帳", "STOP・未回答の上申"]);
    const notices = actionSources.flatMap(([code, name, affected]) => {
      const source = sources.get(code);
      if (code === "S" && sessionsNotIntroduced) return [];
      if (!hasData([code])) return [{
        text: `${name}を取得できないため、${affected}は不明です。 ${unavailable(source, undefined, code)}`,
      }];
      if (source.status === "stale") return [{ text: `${name}：${oldCount(source)}。現在の${affected}は不明です。` }];
      return [];
    });
    if (sessionsNotIntroduced) notices.push({
      text: "Claude のセッションは未導入（P1・P2 で導入予定）", informational: true,
    });
    setClass(get("action"), `panel need${actionRows.length ? " has-actions" : ""}`);
    const actionCount = [...actions.waiting, ...actions.faults].reduce((sum, row) => sum + (row.count ?? 1), 0);
    titled(get("action-summary"), actionRows.length ?
      `判断・承認・異常など ${actionCount}件 ・ 本日の警告 ${actions.warnings.length}件` : "");
    renderAction(actionRows, "対応が必要なものはありません", notices.length ? notices : false);
    setText(get("usage-summary"), "バーの長さ＝残り");
    renderUsage(quotas, sources.get("Q2"));

    const sessions = sections.running.filter(row => row.source === "S" && row.key);
    const archived = sessions.filter(row => HISTORICAL_CLAUDE.includes(row.category));
    titled(get("claude-summary"), [countLabel(counts.claude, s, "稼働中"), archived.length &&
      `終了・再起動前の記録 ${archived.length}件`].filter(Boolean).join(" ・ "));
    renderClaude(sessions.map(row => ({
      ...describe("running", row, sources), archived: HISTORICAL_CLAUDE.includes(row.category),
    })), counts.claude == null ? `—・${unavailable(s)}` : "0件・なし", counts.claude == null);

    const jobs = sections.running.filter(row => row.source === "X");
    const done = sections.today.filter(row => row.source !== "X" ||
      (row.state === "completed" && row.category === "終了"));
    const todayRuns = done.find(row => row.source === "Q2")?.total_runs;
    titled(get("codex-summary"), [countLabel(counts.codex, x, "実行中"), todayRuns != null && `本日 ${todayRuns}回`,
      x?.status === "stale" && sourceStatus(x)].filter(Boolean).join(" ・ "));
    renderCodex([...jobs.map(row => describe("running", row, sources)),
      ...done.filter(row => row.source === "X").map(row => describe("today", row, sources))],
      counts.codex == null ? `—・${unavailable(x)}` : "0件・なし", counts.codex == null);

    const rowsByTab = {
      next: sections.next.map(row => ({ ...describe("next", row, sources), kind: "候補" })),
      today: done.map(row => describe("today", row, sources)),
      projects: projects(sections.projects, sources),
      stalls: stalls.map(row => describe("stalls", row, sources)),
      safety: warnings.rows,
      deps: sections.deps.map(row => describe("deps", row, sources)),
      freshness: freshness(sections.freshness, sources),
    };
    const missingByTab = {
      next: !hasData(["B", "U"]) && (sources.get("B") ?? {}),
      projects: !hasData(["B", "U"]) && (sources.get("B") ?? {}),
      safety: !xKnown && (x ?? {}),
      stalls: !hasData(["B", "U", "X", "S"]) && (x ?? {}),
      today: !hasData(["B", "U", "X", "Q2"]) && (x ?? {}),
    };
    TABS.forEach((key, index) => {
      if (key === "bots") {
        const count = sections.bots?.action_count ?? 0;
        setText(tabCounts[index], String(count));
        tabCounts[index].hidden = !count;
        const d0 = sections.freshness.find(row => row.source === "BT" && row.origin === "D0");
        lists[index](sections.bots, sources, d0?.status);
        return;
      }
      const rows = rowsByTab[key];
      const missing = missingByTab[key];
      const count = key === "today" ? done.filter(row => row.source !== "Q2").length :
        key === "safety" ? warnings.total : rows.length;
      setText(tabCounts[index], String(count));
      tabCounts[index].hidden = !count || ["deps", "freshness", "projects"].includes(key);
      const history = key === "safety" ? { total: warnings.total, sources } : undefined;
      lists[index](rows, missing ? `—・${unavailable(missing)}` : "0件・なし", Boolean(missing), history);
    });
  };
}

function startDashboard() {
  const get = id => document.getElementById(id);
  const render = createDashboard(get, location, history, tick => setInterval(tick, 1000));
  const button = get("refresh");
  let lastSuccess;
  let timer;
  let noticeTimer;
  let automaticRequest;
  let manualRunning = false;
  let cooldown = false;

  function notice(id, message) {
    const node = get(id);
    setText(node, message);
    node.hidden = !message;
    if (id.startsWith("refresh-")) get("refresh-notice").hidden =
      get("refresh-lock").hidden && get("refresh-result").hidden;
  }

  function syncRefreshButton() {
    button.disabled = cooldown || manualRunning;
    notice("refresh-lock", manualRunning ? "情報源を取得中です。" :
      cooldown ? "更新は5秒間隔で実行できます。" : "");
  }

  async function update(manual = false) {
    if (manual ? (manualRunning || cooldown) : document.hidden) return;
    const controller = new AbortController();
    const query = new URLSearchParams({ mode: "detail" });
    if (manual) {
      query.set("refresh", "1");
      automaticRequest?.abort();
      manualRunning = true;
      cooldown = true;
      syncRefreshButton();
      clearTimeout(noticeTimer);
      notice("refresh-result", "");
      setTimeout(() => { cooldown = false; syncRefreshButton(); }, 5000);
    } else {
      clearTimeout(timer);
      timer = setTimeout(update, 30000);
      if (manualRunning) return;
      automaticRequest?.abort();
      automaticRequest = controller;
    }
    try {
      const response = await fetch(`/api/status?${query}`, { signal: controller.signal, cache: "no-store" });
      if (!response.ok) throw new Error();
      const status = await response.json();
      if (controller.signal.aborted) return;
      render(status);
      lastSuccess = status.generated_at;
      notice("connection", "");
      if (manual && status.refresh_result) {
        const sources = new Map(status.sources.map(source => [source.code, source]));
        notice("refresh-result", refreshMessage(status.refresh_result, sources));
        noticeTimer = setTimeout(() => notice("refresh-result", ""), 8000);
      }
    } catch {
      if (!controller.signal.aborted) {
        notice("connection", lastSuccess ?
          `サーバーに接続できません（最終更新 ${clockTime(lastSuccess)}）` :
          "サーバーに接続できません（まだ取得できていません）");
      }
    } finally {
      if (manual) {
        manualRunning = false;
        syncRefreshButton();
      } else if (automaticRequest === controller) {
        automaticRequest = null;
      }
    }
  }

  button.addEventListener("click", () => void update(true));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      clearTimeout(timer);
      automaticRequest?.abort();
    } else {
      void update();
    }
  });
  void update();
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { createDashboard, quotaView, quotaWindows, runningCounts, sourceStatus, splitAction, validMode };
} else {
  startDashboard();
}
