import "./plugin-ui.css";

// 值班面板：只认识“来源”“事件”“回合”，不认识任何一种具体的来源；多一个来源就多一行，画法都一样。
const ICON = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="8" cy="8" r="5.5"/><path d="M8 5v3l2 1.5"/></svg>';
const STATUS = { running: "运行中", interrupted: "中断，未见终态", uncertain: "待核对", skipped: "已跳过", pause: "暂停", quiet: "静默结束", abandoned: "已放弃", failure: "失败", complete: "做完了", timeout: "等待超时，执行结果未定", failed: "失败", error: "出错", cancelled: "被取消" };
const status = (round) => STATUS[round.status] ?? round.status;
const FILES = [["WATCH.md", "嘱托"], ["notes.md", "便签"], ["inbox.md", "待看"]];

function h(tag, className, text, children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  for (const child of children ?? []) if (child) node.append(child);
  return node;
}
const fmt = (value) => value >= 1e9 ? `${(value / 1e9).toFixed(2)}B` : value >= 1e6 ? `${(value / 1e6).toFixed(1)}M`
  : value >= 1e4 ? `${Math.round(value / 1e3)}k` : value >= 1e3 ? `${(value / 1e3).toFixed(1)}k` : String(value);
const hitRate = (item) => item.cache_reported_calls && item.hit_input_tokens
  ? `${Math.round(item.hit_tokens / item.hit_input_tokens * 100)}%` : "—";
const usageText = (item) => item.reported_calls
  ? `${item.calls} 次 · 输入 ${fmt(item.input_tokens)} · 命中 ${hitRate(item)} · 输出 ${fmt(item.output_tokens)}`
  : `${item.calls} 次 · 用量未知`;
const briefUsage = (label, total) => !total?.calls ? `${label} 无`
  : total.reported_calls ? `${label} ${fmt(total.input_tokens)}（命中 ${hitRate(total)}）`
  : `${label} ${total.calls} 次`;
const allRounds = (data) => data.ticks.flatMap((tick) => tick.rounds.map((round) => ({ ...round, at: tick.at, tick })));
const allVerdicts = (data) => data.ticks.flatMap((tick) => tick.verdicts.map((item) => ({ ...item, at: tick.at })));
const verdictCount = (item) => (item.to === "log_summary" ? Number(item.count || 0) : 1);
const totalVerdicts = (data) => allVerdicts(data).reduce((sum, item) => sum + verdictCount(item), 0);
const totalQuiet = (data) => allVerdicts(data).reduce((sum, item) => sum + (item.to === "log_summary" ? Number(item.count || 0) : item.to === "log" ? 1 : 0), 0);

function usageList(models) {
  if (!models?.length) return null;
  return h("ul", "watch-usage-list", null, models.map((item) =>
    h("li", null, null, [h("span", "watch-model", item.model), h("span", "watch-stat", usageText(item))])));
}

const PHASE = { delivered: "渠道已送达", prepared: "待发送", started: "发送中", rejected: "渠道拒绝", failed: "投递失败",
  missing: "未查到回执", mismatch: "回执不符", error: "回执查询失败", unconfirmed: "回执未确认" };
const phaseText = row => PHASE[row.phase] ?? "未确认送达";
const thoughts = data => allRounds(data).filter(r => r.thought);
const pushes = data => data.talk.filter(r => r.kind === "push");
const currentLine = data => {
  const live = data.live;
  if (data.date !== data.today || !live) return "当天记录";
  if (!live.configured) return "未配置主对话";
  if (live.degraded) return "分拣暂时受阻";
  if (live.running) return "正在处理 " + live.running + " 个后台回合";
  if (live.jobs) return "有 " + live.jobs + " 个后台任务";
  if (live.pending) return live.pending + " 条新事件待分拣";
  return "暂无排队的后台任务";
};
function summary(data) {
  const sent = data.talk_unavailable || "主动消息记录 " + pushes(data).length + " 条";
  return sent + " · 静默探索 " + thoughts(data).length + " 次";
}

// 不把只记录的事件或未拿到回执的推送算成静默探索。历史日期不倒填当前快照。
function dailyView(data, query, openConcerns, refresh) {
  const live = data.date === data.today ? data.live : null;
  const contacts = pushes(data), quiet = thoughts(data);
  const confirmed = contacts.filter(p => p.phase === "delivered").length;
  const done = quiet.filter(r => r.status === "complete").length;
  const list = h("div", "watch-daily-log");
  const cards = h("div", "watch-day-cards");
  const filters = new Map();
  const select = key => {
    for (const [id, el] of filters) el.setAttribute("aria-pressed", String(key === id));
    list.replaceChildren(ledgerView(data, query, key));
  };
  const card = (key, title, count, note, action) => {
    const el = button("watch-day-card", "", action || (() => select(key)));
    el.append(h("span", null, title), h("strong", null, String(count)), h("small", null, note));
    if (!action) filters.set(key, el);
    cards.append(el);
  };
  card("all", "全部流水", allRounds(data).length, "后台回合");
  card("push", "主动消息", data.talk_unavailable ? "—" : contacts.length, data.talk_unavailable ? "无法核对" : confirmed + " 条确认送达");
  card("thought", "静默探索", quiet.length, done + " 次完成");
  if (live) card("concerns", "正在关注", live.concerns ?? "—", live.concerns_error ? "读取失败" : live.concerns == null ? "未开启" : "查看关注 ›", openConcerns);
  const head = h("div", "watch-day-head", null, [h("b", live?.degraded ? "watch-soon" : "", currentLine(data)),
    button("watch-more", "刷新", refresh, "刷新当天记录")]);
  const hints = [live && "快照 " + data.now, totalVerdicts(data) + " 次判断", totalQuiet(data) + " 次只记录", data.talk_unavailable];
  select("all");
  return [h("section", "watch-day", null, [head, h("p", "watch-sub", hints.filter(Boolean).join(" · ")), cards,
    h("p", "watch-sub", "主动消息按主对话可查记录统计，送达不代表已读。静默探索只计没有推送权限的日常思考。")]), list];
}

function button(className, text, onClick, label) {
  const node = h("button", className, text);
  node.type = "button";
  if (label) node.setAttribute("aria-label", label);
  node.addEventListener("click", onClick);
  return node;
}

function section(title, hint, children) {
  return h("section", "watch-sec", null, [h("h3", null, title, [hint ? h("small", null, hint) : null]), ...children]);
}

// 日常思考不是发言。回合终态、检索回执、关注修订分别展示；不把模型的计划当成已执行。
function roundSummary(round) {
  if (!round.thought) return round.said || status(round);
  const checks = round.checks ?? [];
  const search = checks.find(s => s.tool === "web_search" && s.kind === "call");
  const item = round.left.find(v => v.kind === "concern");
  const writes = checks.filter(s => s.tool === "watch_concern");
  const parts = [];
  if (round.status !== "complete") parts.push(status(round));
  if (search) parts.push(search.outcome === "success" ? (search.empty === "yes" ? "检索无命中" : "收到检索回执")
    : search.outcome === "denied" ? "检索未获准" : search.outcome === "error" ? "检索失败" : "检索结果未定");
  else if (checks.some(s => s.tool === "web_search")) parts.push("检索请求被拒绝");
  if (item) parts.push(({ ready: "有发现，待核对交付", waiting: "继续等待", blocked: "已登记受阻", saved: "已留存", resolved: "已结清" })[item.phase] || "已更新关注");
  else if (writes.length) parts.push(writes.every(s => s.kind === "rejected" || ["denied", "error"].includes(s.outcome))
    ? "更新未通过" : "更新结果待核对");
  else parts.push("未见更新回执");
  return parts.join(" · ");
}

function compactView(data, panel) {
  const rounds = allRounds(data).map((round) => ({ at: round.at, text: `${round.label}：${roundSummary(round)}` }));
  const said = data.talk.filter((row) => row.kind === "push").map((row) => ({ at: row.at, text: `主动消息记录：${row.text}` }));
  const recent = [...rounds, ...said].sort((a, b) => b.at.localeCompare(a.at)).slice(0, 4);
  const hasUsage = data.usage?.watcher?.total?.calls || data.usage?.agent?.total?.calls;
  return h("div", "watch-compact", null, [
    h("p", "watch-line", summary(data)),
    h("p", "watch-sub", (data.date === data.today ? "快照 " + data.now : data.date) + " · " + currentLine(data)),
    hasUsage ? h("p", "watch-sub watch-stat", `${briefUsage("值班", data.usage.watcher.total)} · ${briefUsage("唤醒", data.usage.agent.total)}`) : null,
    recent.length ? h("ul", "watch-mini", null, recent.map((row) => h("li", null, null, [h("time", null, row.at), h("span", null, row.text)]))) : null,
    button("watch-more", "看全部", () => panel.setSize("expanded")),
  ]);
}

// 一个回合展开后的内容：它收尾时的交代、改了记忆的哪几行、当时各来源报的状态、一步一步做了什么。
function roundBody(data, round, query) {
  const steps = h("ol", "watch-steps", null, [h("li", "watch-why", "正在读取…")]);
  query("round", { session: round.session }, { cache: "none" }).then((result) => {
    steps.replaceChildren(...result.steps.map((step) => step.kind === "text"
      ? h("li", "watch-said", (round.thought ? "模型原话 · " : "") + step.text)
      : h("li", null, null, [h("code", null, step.tool), document.createTextNode(step.text),
        step.result ? h("small", null, step.result) : null,
        delivery(step)])));
    if (!result.steps.length) steps.replaceChildren(h("li", "watch-why", "这一轮没有留下记录"));
  }).catch((error) => steps.replaceChildren(h("li", "watch-why", `读取失败：${error instanceof Error ? error.message : error}`)));
  const memory = round.tick.memory.map((item) => h("li", null, null, [h("span", "watch-key", item.mark === "+" ? "新增" : "删去"), h("span", null, item.text)]));
  const env = data.lanes.map((item) => {
    const segment = [...item.segments].reverse().find((row) => row.at <= round.at);
    return segment ? h("li", null, null, [h("span", "watch-key", item.source), h("span", null, segment.text)]) : null;
  }).filter(Boolean);
  const fold = (title, body) => h("details", "watch-fold", null, [h("summary", null, title), body]);
  return h("div", "watch-round-body", null, [
    round.said ? h("p", "watch-said", (round.thought ? "模型原话（不代表已保存） · " : "") + round.said) : h("p", "watch-why", "它这一轮没有留下交代"),
    memory.length ? h("div", null, null, [h("h4", null, "它改了记忆"), h("ul", "watch-env", null, memory)]) : null,
    env.length ? fold(`当时各来源报告的状态（${env.length}）`, h("ul", "watch-env", null, env)) : null,
    fold(round.steps ? `一步一步做了什么（${round.steps} 步）` : "一步一步做了什么", steps),
    usageList(round.usage?.models),
  ]);
}

// 行内只认两种记号：`代码` 和 **强调**；其余按原文显示。
function rich(text) {
  return String(text).split(/(`[^`]+`)/).filter(Boolean).map((part) => part.startsWith("`") && part.length > 2
    ? h("code", null, part.slice(1, -1)) : document.createTextNode(part.replaceAll("**", "")));
}
const LEFT = { concern: "更新关注", rule: "改了嘱托", note: "记了便签", memory: "改了记忆", file: "改了文件" };

// 消息正文只在它入账的时间展示；回合与消息通过实际回执编号关联。
function roundRow(data, round, query, links) {
  const did = round.left.filter(item => item.kind !== "said");
  const to = round.thought ? ["静默探索", "did"] : round.push_calls ? ["推送调用", "said"] : did.length ? ["有改动", "did"] : ["后台回合", ""];
  const phases = { ready: "有发现", blocked: "受阻", saved: "已留存", waiting: "继续等待", resolved: "已结清" };
  const meta = [round.steps ? `${round.steps} 步` : "", round.status === "complete" ? "" : status(round)].filter(Boolean).join(" · ");
  const row = h("details", "watch-r", null, [h("summary", null, null, [h("time", null, round.at), h("div", null, null, [
    h("p", null, null, [h("span", "watch-who", round.label), document.createTextNode(did.length || round.push_calls ? "" : roundSummary(round).split("\n")[0])]),
    ...links.map(msg => h("p", "watch-sub", "关联消息 " + msg.at + " · " + phaseText(msg))),
    round.push_calls && !links.length ? h("p", "watch-sub", data.talk_unavailable || "未匹配到当天主对话消息，展开核对调用") : null,
    did.length ? h("ul", "watch-left", null, did.map(item => h("li", null, null, [h("span", null, phases[item.phase] || LEFT[item.kind]),
      h("div", null, null, [h("span", null, null, item.text ? rich(item.text) : [document.createTextNode(item.path)]),
        item.evidence && h("p", "watch-sub", item.evidence)])]))) : null,
    meta ? h("p", "watch-sub", meta) : null,
  ]), h("span", `watch-to watch-to--${to[1]}`, to[0])])]);
  row.addEventListener("toggle", () => { if (row.open && row.childElementCount === 1) row.append(roundBody(data, round, query)); });
  return row;
}

function quietLine(item) {
  const line = h("div", null, null, [h("time", null, item.at), h("span", null, item.source), h("span", null, item.title)]);
  line.title = item.why || "值班员没有写理由";
  return line;
}

// 只记了一笔的事不逐条占行：两件要紧事之间的折成一行，点开才按需拉取明细。
function quietRow(group, date, query) {
  const names = [...group.counts].sort((a, b) => b[1] - a[1]).map(([source, total]) => `${source} ${total}`).join("、");
  const body = h("div", "watch-more", null, group.items.length
    ? group.items.map(quietLine)
    : [h("p", "watch-why", "点开后读取明细…")]);
  const details = h("details", "watch-r watch-r--quiet", null, [
    h("summary", null, null, [h("time"), h("p", "watch-fold", `${group.total} 件只记了一笔：${names}`)]),
    body,
  ]);
  if (!group.items.length && group.fromSeq != null) {
    let loaded = false;
    const loadPage = async (offset, replace) => {
      try {
        const res = await query("log_verdicts", { date, start: group.fromSeq, end: group.toSeq, offset, limit: 200 }, { cache: "memory" });
        const lines = (res?.items ?? []).map(quietLine);
        const more = res?.next_offset != null
          ? button("watch-more", `继续加载（剩余 ${(res.total ?? group.total) - res.next_offset} 条）`, () => {
              more.disabled = true;
              more.textContent = "正在读取…";
              void loadPage(res.next_offset, false).finally(() => more.remove());
            })
          : null;
        if (replace) body.replaceChildren(...lines, ...(more ? [more] : []));
        else {
          body.append(...lines);
          if (more) body.append(more);
        }
        if (replace && !lines.length) body.replaceChildren(h("p", "watch-why", "这一段没有可展示的记录"));
      } catch (error) {
        body.replaceChildren(h("p", "watch-why", `读取失败：${error instanceof Error ? error.message : error}`));
      }
    };
    details.addEventListener("toggle", () => {
      if (details.open && !loaded) {
        loaded = true;
        body.replaceChildren(h("p", "watch-why", "正在读取…"));
        void loadPage(0, true);
      }
    });
  }
  return details;
}

// 这一天的流水，新的在上：接下来要回来的时刻、你们的对话、后台回合、要紧的事件、各来源报告的状态变化。
function ledgerView(data, query, filter = "all") {
  const rows = [];
  const messages = new Map(pushes(data).filter(m => m.message).map(m => [m.message, m]));
  const owners = new Map();
  for (const round of allRounds(data)) {
    const linked = [...new Set(round.push_refs)].map(id => messages.get(id)).filter(Boolean);
    for (const msg of linked) owners.set(msg.message, round);
    if (filter === "all" || (filter === "thought" && round.thought))
      rows.push({ at: round.at, rank: 2, node: roundRow(data, round, query, linked) });
  }
  for (const row of data.talk) {
    if (filter !== "all" && !(filter === "push" && row.kind === "push")) continue;
    const owner = owners.get(row.message);
    const detail = row.kind === "push" ? h("details", "watch-fold watch-origin", null, [
      h("summary", null, owner ? "查看关联回合 · " + owner.label : "核对消息编号"),
      h("p", "watch-sub", "消息 · " + row.message),
      owner ? h("p", "watch-sub", "回合 · " + status(owner)) : h("p", "watch-sub", "未匹配到当天的值班回合"),
    ]) : null;
    if (owner) detail.addEventListener("toggle", () => {
      if (detail.open && !detail.querySelector(".watch-round-body")) detail.append(roundBody(data, owner, query));
    });
    rows.push({ at: row.at, rank: 3, node: h("div", "watch-r", null, [h("time", null, row.at),
      row.kind === "push" ? h("div", null, null, [h("p", "watch-push", null, rich(row.text)), detail]) : h("p", "watch-you", null, [h("span", "watch-who", "你"), document.createTextNode(row.text)]),
      row.kind === "push" ? h("span", "watch-to watch-to--said", phaseText(row)) : null]) });
  }
  if (filter !== "all") {
    if (!rows.length) return h("p", "watch-why", filter === "push" ? data.talk_unavailable || "当天未读到主动消息记录" : "当天没有静默探索记录");
    return h("div", "watch-ledger", null, rows.sort((a, b) => b.at.localeCompare(a.at)).map(row => row.node));
  }
  for (const lane of data.lanes) for (const segment of lane.segments) {
    if (segment.at !== "00:00") rows.push({ at: segment.at, rank: 0, node: h("div", "watch-mark", null, [h("time", null, segment.at),
      h("span", null, segment.text, [h("small", null, lane.source)])]) });
  }
  const makeQuiet = () => ({ total: 0, counts: new Map(), fromSeq: null, toSeq: null, items: [], lastAt: null });
  let quiet = makeQuiet();
  const flush = () => {
    if (quiet.total) rows.push({ at: quiet.lastAt, rank: 1, node: quietRow({ ...quiet, items: quiet.items.slice().reverse() }, data.date, query) });
    quiet = makeQuiet();
  };
  for (const item of allVerdicts(data)) {
    if (item.to === "log_summary") {
      quiet.total += Number(item.count || 0);
      for (const [src, cnt] of Object.entries(item.sources ?? {})) {
        quiet.counts.set(src, (quiet.counts.get(src) ?? 0) + Number(cnt || 0));
      }
      if (quiet.fromSeq == null && item.from_seq != null) quiet.fromSeq = item.from_seq;
      if (item.to_seq != null) quiet.toSeq = item.to_seq;
      quiet.lastAt = item.at;
      continue;
    }
    if (item.to === "log") {
      quiet.total += 1;
      quiet.counts.set(item.source, (quiet.counts.get(item.source) ?? 0) + 1);
      quiet.items.push(item);
      quiet.lastAt = item.at;
      continue;
    }
    flush();
    const row = h("details", "watch-r", null, [h("summary", null, null, [h("time", null, item.at),
      h("p", null, null, [h("span", "watch-who", item.source), document.createTextNode(item.title)]),
      h("span", `watch-to watch-to--${item.to}`, item.to === "wake" ? "判为叫醒" : "判为待看")]), h("p", "watch-sub watch-why", item.why || "值班员没有写理由")]);
    rows.push({ at: item.at, rank: 1, node: row });
  }
  flush();
  rows.sort((a, b) => b.at.localeCompare(a.at) || b.rank - a.rank);
  const today = data.date === data.today;
  const next = today ? orders(data.files["WATCH.md"]).wake.filter((item) => item.at?.startsWith(data.date) && item.at.slice(11) > data.now)
    .sort((a, b) => b.at.localeCompare(a.at)).map((item) => h("div", "watch-r watch-r--next", null, [h("time", null, item.at.slice(11)),
      h("p", null, null, [h("span", "watch-who", "它会自己回来"), ...rich(item.title)]), h("span", "watch-to", "今天")])) : [];
  if (!rows.length && !next.length) return h("p", "watch-why", "这一天还没有记录");
  return h("div", "watch-ledger", null, [...next, today ? h("div", "watch-now", `现在 ${data.now}`) : null, ...rows.map((row) => row.node)]);
}

// 嘱托文件按它自己的格式读成条目：行首的方括号是到期日、长期和回来的时刻，其余是原话。
function orders(text) {
  const groups = { wake: [], care: [] };
  let current = null;
  for (const line of String(text ?? "").split("\n")) {
    if (line.startsWith("## ")) { current = line.includes("叫醒") ? groups.wake : groups.care; continue; }
    if (!current || !line.startsWith("- ")) continue;
    let rest = line.slice(2);
    const tags = [];
    for (let match; (match = rest.match(/^\[([^\]]+)\]\s*/));) { tags.push(match[1]); rest = rest.slice(match[0].length); }
    rest = rest.replace(/^到点(叫我|查看|提醒)[：:]\s*/, "");
    const cut = rest.search(/[：:]/);
    const short = cut > 0 && cut <= 18;
    current.push({ title: short ? rest.slice(0, cut) : rest.split(/[，。；（]/)[0], body: short ? rest.slice(cut + 1).trim() : rest,
      until: tags.find((tag) => tag.startsWith("到 "))?.slice(2), at: tags.find((tag) => /^\d{4}-\d\d-\d\d \d\d:\d\d$/.test(tag)),
      when: tags.find((tag) => /^(每天|工作日|周末|周.) \d\d:\d\d$/.test(tag)), long: tags.includes("长期") });
  }
  return groups;
}

function ordersView(data, state) {
  const { wake, care } = orders(data.files["WATCH.md"]);
  const days = (value) => Math.round((new Date(value.slice(0, 10)) - new Date(data.today)) / 864e5);
  const ahead = (value) => { const left = days(value); return left < 0 ? "已过" : left === 0 ? "今天" : left === 1 ? "明天" : `${left} 天后`; };
  const timed = wake.filter((item) => item.at || item.when).sort((a, b) => (a.at ?? "9").localeCompare(b.at ?? "9"));
  const item = (row) => h("details", "watch-item", null, [h("summary", null, null, [h("span", null, null, rich(row.title)),
    h("span", `watch-stat${!row.long && row.until && days(row.until) <= 7 ? " watch-soon" : ""}`, row.long ? "一直有效" : row.until ? `${ahead(row.until)}到期` : "")]),
    h("p", null, null, rich(row.body))]);
  const list = (rows, empty) => rows.length ? h("div", "watch-list", null, rows.map(item)) : h("p", "watch-why", empty);
  const raw = button("watch-more", state.raw ? "收起原文" : "查看原文", () => { state.raw = !state.raw; state.redraw(); });
  raw.setAttribute("aria-expanded", String(Boolean(state.raw)));
  return [
    section("到点它会自己回来", `${timed.length} 条`, [timed.length ? h("div", "watch-ledger watch-agenda", null, timed.map((row) =>
      h("div", "watch-r", null, [h("time", null, row.at ? `${row.at.slice(5, 10)} ${row.at.slice(11)}` : row.when), h("p", null, null, rich(row.body)),
        h("span", "watch-to", row.at ? ahead(row.at) : "")]))) : h("p", "watch-why", "没有定下回来的时刻")]),
    section("出了这些事，它会被叫醒", `${wake.length - timed.length} 条`, [list(wake.filter((row) => !row.at && !row.when), "没有叫醒的条件")]),
    section("这些事不打扰你", `${care.length} 条`, [list(care, "没有留意的条目")]),
    raw, state.raw ? h("pre", "watch-file", data.files["WATCH.md"] || "（空）") : null,
  ];
}

// 便签是它自己写的 Markdown：顶层加粗的一行当小标题，下面的条目各占一行，日期单独一列。
function notesView(text) {
  const out = [];
  let rows = null;
  const open = (title) => { rows = h("div", "watch-ledger watch-notes"); out.push(section(title, "", [rows])); };
  for (const line of String(text ?? "").split("\n")) {
    const item = line.match(/^(\s*)- (.+)/);
    if (!item) continue;
    const head = !item[1] && item[2].match(/^\*\*(.+?)\*\*[：:]?\s*(.*)$/);
    if (head) { open(head[1]); if (!head[2]) continue; }
    if (!rows) open("便签");
    const body = head ? head[2] : item[2];
    const dated = body.match(/^\[?(?:\d{4}-)?(\d\d-\d\d)[^\s\]]*(?: \d\d:\d\d)?\]?\s+(.*)$/);
    rows.append(h("div", "watch-r", null, [h("time", null, dated ? dated[1] : ""), h("p", null, null, rich(dated ? dated[2] : body))]));
  }
  return out.length ? out : [h("p", "watch-why", "便签是空的")];
}

function usageView(data) {
  const card = (label, group, empty) => h("div", "watch-usage-card", null, [h("b", null, label),
    group?.total?.calls ? usageList(group.models) : h("p", "watch-why", empty)]);
  return h("div", "watch-usage-bar", null, [card("值班员", data.usage?.watcher, "还没有调用记录"), card("主 Agent（被叫醒时）", data.usage?.agent, "这一天没有叫醒")]);
}

function duration(n) {
  if (n == null) return "未知";
  if (n > 0 && n < .001) return "不足 1 毫秒";
  if (n < 1) return Math.round(n * 1000) + " 毫秒";
  return n < 60 ? n.toFixed(1) + " 秒" : Math.floor(n / 60) + " 分 " + Math.floor(n % 60) + " 秒";
}
const stamp = (s) => s ? s.slice(5, s[19] === "." ? 23 : 19).replace("T", " ") : "未知";
const labels = { deliberation: "日常思考", wake: "叫醒", log: "仅记录", inbox: "待看", review: "复盘", dream: "整理记忆" };

function delivery(step) {
  if (!step.delivery_ref) return null;
  const phase = { ...PHASE, started: "发送中，结果未定", delivered: "渠道确认送达，不代表已读" };
  return h("small", null, (phase[step.delivery_phase] || step.delivery_error || "未查到渠道回执") + " · 投递引用 " + step.delivery_ref);
}

function revisionLabel(change) {
  const phases = { waiting: "等待中", ready: "有发现，未确认送达", saved: "静默留存", blocked: "受阻", cancelled: "已取消", handled: "已处理", resolved: "已结清" };
  return change.title + " · 第 " + (change.version + 1) + " 版 · " + (phases[change.status] ?? change.status);
}

// 只提交修订引用。展开时从原账本重读，关闭即清空；过期的异步回包不能恢复旧原文。
function evidence(item, query) {
  if (!item.search && !item.proof) return null;
  const search = !!item.search;
  const body = h("div", null);
  const fold = h("details", "watch-fold watch-evidence", null, [
    h("summary", null, search ? "核对检索原文" : "核对送达原文"), body,
  ]);
  let ticket = 0;
  const read = async () => {
    const current = ++ticket;
    body.textContent = "正在核对原账本…";
    try {
      const result = await query("evidence", { id: item.id, version: item.version }, { cache: "none" });
      if (!fold.open || current !== ticket) return;
      if (result.missing || !result.quote || result.kind !== (search ? "search" : "delivery")) {
        body.replaceChildren(h("p", "watch-why", "无法核对：" + (result.missing || "原文引用不匹配")), button("watch-more", "重新核对", read));
        return;
      }
      body.replaceChildren(
        h("p", "watch-sub", result.at.slice(0, 19).replace("T", " ") + (search ? " · 搜索词：" + result.query : " · 渠道确认送达，不代表已读")),
        h("blockquote", null, result.quote),
        ...(search ? [h("p", "watch-sub", "引文与当时的搜索结果一致，不代表结论已证实。")] : []),
        h("p", "watch-sub", (search ? "工具回执" : "消息") + " · " + result.message),
      );
    } catch (error) {
      if (fold.open && current === ticket) body.replaceChildren(h("p", "watch-why", "读取失败：" + error), button("watch-more", "重新核对", read));
    }
  };
  fold.addEventListener("toggle", () => {
    if (fold.open) void read();
    else { ticket++; body.replaceChildren(); }
  });
  return fold;
}

function execution(run, query) {
  const details = h("details", "watch-fold", null, [
    h("summary", null, (run.urgent ? "实时文字" : labels[run.kind] ?? run.kind) + " · " + (status(run) || "结果未知")),
    h("p", "watch-sub", [run.queued && "入队 " + stamp(run.queued), run.dispatch && "交接 " + stamp(run.dispatch),
      run.started && "发起调用 " + stamp(run.started), run.accepted && "输入接纳 " + stamp(run.accepted),
      run.observed && "查询结果 " + stamp(run.observed), run.checked && "核对 " + stamp(run.checked), run.issue].filter(Boolean).join(" · ")),
    h("p", "watch-sub", run.session),
  ]);
  if (!run.started) return details;
  details.addEventListener("toggle", () => {
    if (!details.open || details.childElementCount > 3) return;
    const body = h("ol", "watch-steps", null, [h("li", null, "正在读账本…")]);
    details.append(body);
    query("round", { session: run.session }, { cache: "none" }).then(({ steps, changes }) => {
      const calls = steps.filter(s => s.kind === "call" || s.kind === "rejected");
      body.replaceChildren(...calls.map(s => h("li", null, null, [
        h("code", null, s.tool), document.createTextNode(s.kind === "rejected" ? s.text : s.outcome ?? "无结果记录"),
        h("small", null, stamp(s.at) + (s.kind === "rejected" ? "" : " → " + stamp(s.result_at))),
        s.outcome && s.outcome !== "success" && s.result ? h("small", null, s.result) : null,
        delivery(s),
      ])));
      if (!calls.length) body.append(h("li", null, "未读到工具调用"));
      for (const c of changes ?? []) body.append(h("li", null, null, [
        h("b", null, "本回合更新 · " + revisionLabel(c)), h("small", null, c.id + " · 调用 " + c.call)]));
    }).catch(error => { body.textContent = "账本读取失败：" + error; });
  });
  return details;
}

function traceItem(item, query, date) {
  const last = item.attempts.at(-1);
  const route = item.pending ? "待分拣" : last?.deferred ? "转待看" : labels[last?.route] ?? "未知";
  const node = h("details", "watch-trace", null, [h("summary", null, null, [
    h("span", null, "#" + item.id + " · " + item.source + " · " + item.title),
    h("span", "watch-stat", route + " · " + duration(item.seconds)),
  ])]);
  node.addEventListener("toggle", () => {
    if (!node.open || node.childElementCount > 1) return;
    node.append(h("p", "watch-sub", "事件时间 " + stamp(item.source_at) + " · 落盘 " + stamp(item.received)));
    const raw = button("watch-more", "查看原始事件和判决理由", async () => {
      raw.disabled = true;
      try {
        const event = await query("event", { date, id: item.id }, { cache: "none" });
        raw.replaceWith(h("pre", "watch-file", [event.title, event.text, event.url].filter(Boolean).join("\n") || "（空）"),
          ...item.attempts.flatMap((a,i) => a.route ? [h("p", "watch-why", "第 " + (i + 1) + " 次理由 · " +
            (event.reasons?.[a.batch] || "未找到唯一且吻合的原始理由"))] : []));
      } catch (e) { raw.disabled = false; raw.textContent = "读取失败，点击重试：" + e; }
    });
    node.append(raw);
    if (!item.attempts.length) node.append(h("p", "watch-why", "无分段记录"));
    for (const [i, a] of item.attempts.entries()) {
      const result = a.failed ? "整条模型链失败" : a.committed ? labels[a.route] : "未见提交记录";
      node.append(h("p", null, "第 " + (i + 1) + " 次 · " + stamp(a.began) + " → " + stamp(a.ended) + " · " + result));
      node.append(h("p", "watch-sub", [a.model, a.failures ? "模型失败 " + a.failures + " 次" : "", "批次 " + a.batch].filter(Boolean).join(" · ")));
      if (a.capture && a.capture !== "off") node.append(h("p", "watch-sub", /^[0-9a-f]{64}$/.test(a.capture)
        ? "初始材料已封存过 · 仅保留七天，对话须回查原消息" : "未封存 · " + ({timed: "含到点嘱托", oversize: "超出上限", failed: "写入失败"}[a.capture] ?? "未知原因")));
      if (a.lookups && Object.keys(a.lookups).length) node.append(h("p", "watch-sub", "本批查询请求 · " + Object.entries(a.lookups).map(([k,v]) => k + " × " + v).join(" · ")));
      if (a.deferred) node.append(h("p", "watch-soon", a.deferred === "wake_limit" ? "叫醒额度用完，留在待看" : a.deferred === "paused" ? "队列已暂停，留在待看" : "同批超出容量，留在待看"));
      if (a.run) node.append(execution(a.run, query));
    }
  });
  return node;
}

function observationsView(data, query) {
  const body = h("div", "watch-health", "正在整理当天记录…");
  const date = data.date;
  const discoveries = h("div", null, "正在读取主动探索…");
  const loadChanges = async () => {
    try {
      const data = await query("discoveries", { date }, { cache: "none" });
      const rows = data.changes.map(c => h("article", "watch-usage-card watch-concern", null, [
        h("b", null, stamp(c.at) + " · " + revisionLabel(c)),
        c.facts && h("p", null, (["waiting", "blocked"].includes(c.status) ? "当时已知 · " : "") + c.facts),
        h("p", "watch-sub", "依据 · " + c.evidence), evidence(c, query), h("p", "watch-sub", "关注编号 · " + c.id),
        data.runs[c.session] ? execution(data.runs[c.session], query) : h("p", "watch-sub", "回合追踪未找到 · " + c.session)]));
      discoveries.replaceChildren(section("主动探索", "按当时的修订展示，当前状态看「关注」", rows.length ? rows : [
        h("p", "watch-why", data.enabled ? "没有读到当天日常思考提交的修订。" : "未开启持续关注，已有修订保留。") ]));
    } catch (e) {
      discoveries.replaceChildren(h("p", "watch-why", "探索记录读取失败：" + e), button("watch-more", "重试", loadChanges));
    }
  };
  query("health", { date }, { cache: "none" }).then(d => {
    const { count, units, media, segments } = d.observation;
    const { batches, full, actual } = d.comparison;
    const index = new Map(d.items.map(e => [e.id, e]));
    const segment = group => {
      const members = group.members.map(id => index.get(id));
      const title = group.app + " · " + stamp(group.start).slice(6) + " — " + stamp(group.end).slice(6);
      const row = h("details", "watch-trace", null, [h("summary", null, null, [
        h("span", null, title), h("span", "watch-stat", group.members.length + " 条")]),
        h("p", "watch-sub", group.source === "phone.media" ? "末次上报：" + group.last_state + " · 不代表当前仍在播放"
          : group.source === "phone.location" ? "相邻定位上报，不代表连续停留，也不能据此确认移动路线。"
          : "只按时间归段，仍保留每条的判断。")]);
      row.addEventListener("toggle", () => {
        if (row.open && row.childElementCount === 2) row.append(...members.map(e => traceItem(e, query, date)));
      });
      return row;
    };
    body.replaceChildren(h("p", "watch-lede", count + " 条原始事件 · 当天可分为 " + units + " 个片段或单条"),
      h("p", "watch-sub", "其中媒体 " + media + " 条。相邻同应用媒体、位置和工作区各按十分钟间隔分段，普通同文通知按 90 秒。整日视图跨批展示，分拣只在批内合段。"),
      discoveries,
      section("当班输入对照", "仅统计有记录的精简批次", [
        h("p", null, batches ? batches + " 批 · 原材料 " + full + " 字符 → 实际材料 " + actual + " 字符" : "这一天没有精简输入对照记录"),
        h("p", "watch-sub", "字符数不含系统提示、工具和后续查询，不是 Token 节省率。以下是当日全部值班模型上报的实际用量。"),
        usageList(data.usage.watcher?.models)]),
      section("连续片段", "展开查看每条原始依据和处理过程", segments.length ? segments.map(segment) : [h("p", "watch-why", "没有可合并的连续状态")]));
    void loadChanges();
  }).catch(error => { body.textContent = "读取失败：" + error; });
  return [body];
}

function concernView(query) {
  const body = h("div", "watch-health", "正在读取关注记录…");
  const phases = { waiting: "等待中", ready: "有发现，待核对交付", saved: "静默留存", blocked: "受阻", cancelled: "已取消", handled: "你已处理", resolved: "已结清", expired: "已到期" };
  const names = { requested: "你交代我的", commitment: "我答应你的", inferred: "我在留意的", curiosity: "我想弄明白的" };
  const field = (title, value) => value && h("p", "watch-sub", title + " · " + value);
  const time = iso => iso && iso.slice(0, 16).replace("T", " ");
  const load = async () => {
    try {
      const d = await query("concerns", {}, { cache: "none" });
      if (!d.enabled) return body.replaceChildren(h("p", "watch-why", "持续关注未开启。已有记录保留，当前不参与判断和复查。"));
      function card(r) {
        const history = h("details", null, null, [h("summary", "watch-more", "处理历史 · " + r.history.length)]);
        for (const item of r.history) {
          const session = d.attempts[r.id + ":" + item.version];
          const run = d.runs?.[session];
          history.append(h("div", "watch-history", null, [
            h("b", null, time(item.at) + " · " + phases[item.status]), field("依据", item.evidence), field("当时已知", item.facts),
            field("当时的条件", item.trigger), field("原定复查", time(item.check_at)), field("来自", item.session),
            field("调用", item.call), item.version !== r.version && evidence(item, query), run ? execution(run, query) : field("日常思考回合 · 追踪未找到", session),
          ]));
        }
        const previous = r.previous_check;
        return h("article", "watch-usage-card watch-concern", null, [
          h("b", null, r.title), h("p", "watch-stat", phases[r.status] + " · " + time(r.status === "expired" ? r.expires : r.at)),
          field("为什么", r.reason), field("已知", r.facts), field("问题", r.question), field("依据", r.evidence),
          field("继续条件", r.trigger),
          field("上次复查", previous && previous.round + " · 原定 " + time(previous.scheduled)),
          field("定时复查已关闭", r.suspended_check && "原定 " + time(r.suspended_check)),
          field("复查", r.status !== "expired" && r.check_at && time(r.check_at) +
            (Date.parse(r.check_at) <= Date.parse(d.now) ? " · 已到时间，尚未交接" : "")),
          field("待跟进", r.followup_gap),
          field("有效期至", time(r.expires)), field("公开检索词", r.public_query),
          field("结清时渠道确认送达，不代表已读 · 消息", r.proof?.message),
          evidence(r, query), field("编号", r.id), history,
        ]);
      }
      const open = d.items.filter(i => ["waiting", "ready", "blocked"].includes(i.status));
      const saved = d.items.filter(i => i.status === "saved");
      const ended = d.items.filter(i => !open.includes(i) && i.status !== "saved");
      const gaps = open.filter(row => row.followup_gap).length;
      body.replaceChildren(h("p", "watch-lede", open.length + " 件还在关注，" + saved.length + " 件静默留存，" + ended.length + " 件已结束"),
        h("p", "watch-sub", "跨天保留。后台结束不等于交付。" + (d.limit ? "空闲时每 24 小时最多思考 " + d.limit + " 次。" : "日常思考未开启。")));
      if (gaps) body.append(h("p", "watch-stat", gaps + " 件委托或承诺待补后续条件"));
      if (d.thought) {
        const t = d.thought;
        body.append(h("p", "watch-sub", "近 24 小时已用 " + t.used + " / " + d.limit + " 次 · " + (t.reason || "空闲时核对到期事项") +
          (t.available_at ? " · 最早释放 " + time(t.available_at) : "")), button("watch-more", "刷新关注状态", load));
      }
      for (const [kind, label] of Object.entries(names)) {
        const rows = open.filter(i => i.kind === kind);
        if (rows.length) body.append(section(label, String(rows.length), rows.map(card)));
      }
      if (saved.length) body.append(section("留作谈资", "只在相关话题作背景，不主动提醒", saved.map(card)));
      if (ended.length) body.append(h("details", null, null, [h("summary", "watch-more", "已结束 · " + ended.length), ...ended.map(card)]));
    } catch (error) {
      body.replaceChildren(h("p", "watch-why", "读取关注失败：" + String(error)), button("watch-more", "重新读取", load));
    }
  };
  void load();
  return [body];
}

// 本地报告只在当前视图解读，不上传、不写历史，也不从面板触发模型或执行器。
// 横条只比较整组已对齐的本机推理结果。事件按标注计，耗时与用量按批计，不能拆摊成单条实测。
function replayChart(rows, size, names, costsKnown) {
  const sides = ["full", "compact"];
  const tabs = [];
  const number = n => n.toLocaleString("zh-CN", { maximumFractionDigits: 3 });
  const metric = (title, values, format, note, records, render, scale) => {
    const groups = sides.map((side, i) => ({ label: i ? "B" : "A", rows: records(side), value: values[i], text: format(values[i]) }));
    tabs.push([title, () => h("div", null, null, [h("p", "watch-sub", note),
      auditBars(groups, scale ?? Math.max(...values), render)])]);
  };
  const batch = r => `第 ${r.batch_index + 1} 批 · 场景 ${r.scene_hash.slice(0, 10)}`;
  for (const [key, title] of [["critical", "关键召回"], ["quiet", "误叫醒"]]) {
    const cases = rows.flatMap(r => r[key].map(id => ({ r, id })));
    if (!cases.length) continue;
    const wake = side => cases.filter(({ r, id }) => r[side].routes[id] === "wake").length;
    const values = sides.map(wake);
    const critical = key === "critical";
    const diff = values[1] - values[0];
    const delta = diff === 0 ? "无变化" : (diff > 0 ? "+" : "") + (critical ? number(diff * 100 / cases.length) + " 个百分点" : diff + " 条");
    const changed = ({ r, id }) => r.full.routes[id] !== r.compact.routes[id];
    cases.sort((a, b) => Number(changed(b)) - Number(changed(a)));
    metric(title, values, n => `${n}/${cases.length}` + (critical ? ` · ${number(n * 100 / cases.length)}%` : ""),
      (critical ? "应叫醒中判为叫醒" : "不应叫醒却判为叫醒") + " · B 相对 A " + delta + "。点横条查看全部标注，变化在前。",
      () => cases, ({ r, id }) => h("div", "watch-meter-row", null, [h("b", null, "#" + id),
        h("span", null, `A ${labels[r.full.routes[id]]} → B ${labels[r.compact.routes[id]]}`),
        h("p", "watch-sub", batch(r) + (r.batch ? " · " + r.batch : ""))]), cases.length);
  }
  const byTime = side => [...rows].sort((a, b) => b[side].request_ms - a[side].request_ms);
  const rank = Math.ceil(rows.length * .95);
  const renderBatch = format => r => h("div", "watch-meter-row", null, [h("b", null, batch(r)),
    h("p", "watch-sub", "A " + format(r.full) + " → B " + format(r.compact)),
    h("p", "watch-sub", r.ids.map(id => "#" + id).join("、"))]);
  const ms = n => number(n) + " ms";
  metric("请求 P95", sides.map(side => byTime(side)[rows.length - rank][side].request_ms), ms,
    `每批模型请求累计时间，从小到大取第 ${rank}/${rows.length} 批。明细按所选侧从慢到快，不是线上分拣延迟。`,
    byTime, renderBatch(a => `${ms(a.request_ms)}（${a.calls} 次）`));
  if (rows.every(r => sides.every(s => r[s].total != null))) {
    const totals = sides.map(side => rows.reduce((n, r) => n + r[side].total, 0));
    metric("每百条 Token", totals.map(n => Math.round(n * 100 / size)), number,
      `整组输入与输出合计 ÷ ${size} 条 × 100。明细按所选侧的批次总量降序，不是单条用量。` + (costsKnown ? "不是费用。" : "仅展示记录，不计算成本收益。"),
      side => [...rows].sort((a, b) => b[side].total - a[side].total),
      renderBatch(a => `输入 ${number(a.input)} + 输出 ${number(a.output)} = ${number(a.total)}`));
  }
  return section("分拣判决", "A " + names[0] + " → B " + names[1], [choices(tabs, draw => draw()),
    h("p", "watch-sub", "只回放判决，不执行联系。实际打扰、重复联系与渠道耗时均未测。")]);
}

function replayView(feedback) {
  const input = h("textarea", "watch-search");
  input.placeholder = "粘贴 watch_replay.py 输出的 JSONL，不要粘贴原始对话";
  input.setAttribute("aria-label", "回放报告");
  input.maxLength = 2000000;
  input.spellcheck = false;
  input.autocomplete = "off";
  const second = input.cloneNode();
  second.setAttribute("aria-label", "另一版本报告");
  const result = h("div");
  const select = name => {
    const node = h("select", "watch-search");
    node.setAttribute("aria-label", name);
    for (const [key, label] of [["compact", "精简判决器"], ["full", "完整判决器"]]) {
      const option = h("option", null, label);
      option.value = key;
      node.append(option);
    }
    return node;
  };
  const left = select("版本 A"), right = select("版本 B");
  const mode = { offline: "仅输入编码", mock: "模拟上游", inference: "本机推理（报告自述）" };
  const hash = s => typeof s === "string" && /^[0-9a-f]{64}$/.test(s);
  const invalid = () => { throw new Error("格式不符、事件重复或混入不同实验"); };
  const count = n => Number.isSafeInteger(n) && n >= 0;
  const sumCounts = values => {
    if (!values.length || values.some(v => v == null)) return null;
    const n = values.reduce((a, b) => a + b, 0);
    if (!count(n)) invalid();
    return n;
  };
  // 汇总与逐次记录是同一次实验的两种表述。旧报告只有汇总，可读，但不能据此算收益。
  const audit = a => {
    const fields = ["input", "output", "cached"];
    if (!Array.isArray(a.steps) || a.steps.length !== a.calls || !count(a.calls)) invalid();
    const models = new Set();
    for (const step of a.steps) {
      if (!hash(step.request) || !hash(step.tools) || !Number.isFinite(step.request_ms) || step.request_ms < 0 ||
          !fields.every(k => step[k] === null || count(step[k])) ||
          (step.cached != null && (step.input == null || step.cached > step.input))) invalid();
      if (step.status === "returned" && typeof step.model === "string") models.add(step.model);
      else if (step.status !== "failed" || a.status === "judged" || fields.some(k => step[k] !== null) || step.model != null) invalid();
    }
    if (!Array.isArray(a.models) || models.size !== a.models.length || ![...models].every(m => a.models.includes(m)) ||
        fields.some(k => sumCounts(a.steps.map(step => step[k])) !== a[k]) ||
        a.total !== sumCounts([a.input, a.output]) || a.uncached !== (a.cached == null ? null : a.input - a.cached)) invalid();
    // 单步和合计分别四舍五入到微秒。
    const elapsed = a.steps.reduce((ms, step) => ms + step.request_ms, 0);
    if (a.calls ? !Number.isFinite(a.request_ms) || a.request_ms < 0 || Math.abs(elapsed - a.request_ms) > .001 * a.calls : a.request_ms != null) invalid();
  };
  const metered = r => [r.full, r.compact].every(a => Array.isArray(a.steps) && a.calls > 0 &&
    a.status === "judged" && count(a.total) && count(a.uncached) && a.steps.every(s => s.model === r.requested_model));
  const toolSet = r => hash(r.full.refs.tools) && r.full.refs.tools === r.compact.refs.tools &&
    [r.full, r.compact].every(a => !a.steps || a.steps.every(step => step.tools === a.refs.tools));
  const eligible = r => r.cost_comparable === true && r.usage_comparable === true && r.tools_match === true &&
    r.comparable === true && r.kind === "inference" && r.material === "captured" && r.input_match === true &&
    r.protocol && hash(r.artifact) && hash(r.scene_hash) && hash(r.candidate) && /^[a-f0-9]{40}$/.test(r.baseline) &&
    r.batch_count && r.experiment && metered(r) && toolSet(r);
  const revision = (r, side) => side === "full" ? r.baseline || r.candidate : r.candidate;
  const version = (r, side) => (side === "full" ? "完整 " : "精简 ") + revision(r, side).slice(0, 10);
  const mismatch = reason => { throw new RangeError("不能跨报告比较：" + reason); };
  const align = (a, b) => {
    if (a.length !== b.length) mismatch("批次数不同");
    return a.map((r, i) => {
      const s = b[i];
      if (![r, s].every(v => v.kind === "inference" && v.requested_model && v.protocol && hash(v.artifact)) ||
          ["artifact", "protocol", "requested_model"].some(k => r[k] !== s[k])) mismatch("模型名称、制品或推理参数不同或缺失");
      if (![r, s].every(v => hash(v.scene_hash) && hash(v.candidate) && v.batch_count && v.experiment &&
          [v.full, v.compact].every(arm => ["standing", "live", "details", "body", "tools", "system"].every(k => hash(arm.refs[k]))))) mismatch("缺少版本、工具或材料指纹");
      if (r.full.refs.events !== s.full.refs.events || r.full.refs.policy !== s.full.refs.policy ||
          ["material", "date", "batch", "ids", "scene_hash", "encoding", "historical", "input_match", "original_refs"].some(k => JSON.stringify(r[k]) !== JSON.stringify(s[k]))) mismatch("样本、原始材料或批次顺序不一致");
      if (["critical", "quiet"].some(k => JSON.stringify(r[k]) !== JSON.stringify(s[k]))) mismatch("应叫醒或不应叫醒的标注不同");
      if (left.value === right.value && revision(r, left.value) === revision(s, right.value)) mismatch("两侧选中了同一版本和策略");
      const full = r[left.value], compact = s[right.value];
      if (!toolSet({ full, compact })) mismatch("可用工具不同或与逐次请求不符");
      return { ...r, full, compact, comparable: r.comparable === true && s.comparable === true,
        cost_comparable: Boolean(eligible(r) && eligible(s)) };
    });
  };
  for (const field of [input, second, left, right]) field.addEventListener("input", () => result.replaceChildren());
  const parse = node => {
    const rows = node.value.trim().split(/\r?\n/).map(s => JSON.parse(s));
    const first = rows[0];
    const fingerprint = r => JSON.stringify([r.experiment, r.baseline, r.candidate, r.kind, r.material, r.encoding, r.requested_model, r.full.refs.policy, r.full.refs.system, r.compact.refs.system, r.protocol, r.artifact, r.batch_count]);
    for (const [index, r] of rows.entries()) {
      if (r.batch_count != null && (r.batch_count !== rows.length || r.batch_index !== index)) invalid();
      if (r.baseline != null && (typeof r.baseline !== "string" || !/^[a-f0-9]{40}$/.test(r.baseline))) invalid();
      if (r.schema !== 1 || !Object.hasOwn(mode, r.kind) || fingerprint(r) !== fingerprint(first) ||
          !Array.isArray(r.ids) || !r.ids.length || r.ids.length > 40 || !r.full.refs.events ||
          r.full.refs.events !== r.compact.refs.events || r.full.refs.policy !== r.compact.refs.policy) invalid();
      if (!Array.isArray(r.critical) || r.critical.some(id => !r.ids.includes(id)) ||
          ![r.full, r.compact].every(a => a.refs && /^[0-9a-f]{64}$/.test(a.refs.policy) &&
            /^[0-9a-f]{64}$/.test(a.refs.events) && Object.keys(a.routes).every(id => r.ids.includes(id))) ||
          !Object.entries(r.historical).every(([id, route]) => r.ids.includes(id) && ["log", "inbox", "wake"].includes(route))) invalid();
      r.quiet ??= [];
      const marked = [...r.critical, ...r.quiet];
      if (!Array.isArray(r.quiet) || marked.length !== new Set(marked).size || marked.some(id => !r.ids.includes(id)) ||
          (r.material === "captured" && (!r.batch || r.input_match !== true || !r.original_refs))) invalid();
      const detailed = "steps" in r.full || "steps" in r.compact || "cost_comparable" in r || "usage_comparable" in r;
      if (detailed && r.batch && (r.original_refs?.events !== r.full.refs.events || r.original_refs.policy !== r.full.refs.policy)) invalid();
      for (const a of [r.full, r.compact]) {
        if (detailed) audit(a);
        if ((a.status === "judged" && (!r.ids.every(id => ["log", "inbox", "wake"].includes(a.routes[id])) || !Number.isSafeInteger(a.calls) || a.calls < 1)) ||
            (a.cached != null && a.input != null && a.cached > a.input)) invalid();
      }
      if ((r.usage_comparable === true && !metered(r)) || (r.cost_comparable === true && !eligible(r))) invalid();
    }
    return rows;
  };
  const show = () => {
    try {
      const aRows = parse(input), bRows = second.value.trim() ? parse(second) : null;
      const rows = bRows ? align(aRows, bRows) : aRows;
      const first = rows[0];
      const from = bRows ? version(aRows[0], left.value) : "完整", to = bRows ? version(bRows[0], right.value) : "精简";
      const ids = new Set(), changes = [];
      let matched = 0, paired = 0, lost = 0, added = 0, known = 0, critical = 0, missed = 0, oldMiss = 0, newMiss = 0;
      let quiet = 0, oldNoise = 0, newNoise = 0;
      for (const r of rows) {
        if (r.input_match === true && r.batch) matched++;
        const ok = r.kind !== "offline" && r.comparable === true && (!r.batch || r.input_match === true) && [r.full, r.compact].every(a => a.status === "judged" && a.unavailable === 0 &&
          a.models.length === 1 && a.models[0] && a.models[0] === r.requested_model);
        for (const id of r.ids) {
          if (!/^e\d+$/.test(id) || ids.has(id)) invalid();
          ids.add(id);
          const old = r.historical[id], a = r.full.routes[id], b = r.compact.routes[id];
          if (old) known++;
          if (!ok) continue;
          if (![a, b].every(v => ["log", "inbox", "wake"].includes(v))) invalid();
          paired++;
          if (r.critical.includes(id)) {
            critical++;
            if (a !== "wake") oldMiss++;
            if (b !== "wake") newMiss++;
          }
          if (r.quiet.includes(id)) {
            quiet++;
            if (a === "wake") oldNoise++;
            if (b === "wake") newNoise++;
          }
          if (a !== "wake" && b === "wake") added++;
          if (a === "wake" && b !== "wake") { lost++; if (r.critical.includes(id)) missed++; }
          for (const card of feedback) {
            if (r.batch && r.input_match && card.event === id && card.batch === r.batch && card.quote && card.attempt &&
                [r.compact, r.full, { refs: r.original_refs ?? {} }].some(arm => Object.entries(card.attempt.refs ?? {}).length >= 6 &&
                  Object.entries(card.attempt.refs).every(([k,v]) => arm.refs[k] === v))) {
              changes.push("已核对反馈出处 #" + id + " · 「" + card.quote + "」 · " + labels[a] + " → " + labels[b]);
            }
          }
          const tag = r.critical.includes(id) ? "应叫醒" : r.quiet.includes(id) ? "不应叫醒" : "";
          if (a !== b || tag) changes.push(`#${id} ${tag} · 历史 ${labels[old] ?? "未知"} · ${labels[a]} → ${labels[b]}`);
        }
      }
      const sum = (arm, key) => sumCounts(rows.map(r => count(r[arm][key]) ? r[arm][key] : null));
      const pair = key => [sum("full", key), sum("compact", key)].map(n => n == null ? "未知" : n.toLocaleString()).join(" → ");
      const total = arm => sumCounts([sum(arm, "input"), sum(arm, "output")]);
      const p95 = side => {
        const times = rows.map(r => r[side].request_ms).sort((a, b) => a - b);
        return times.every(v => Number.isFinite(v) && v >= 0) ? (times[Math.ceil(times.length * .95) - 1] / 1000).toFixed(2) + " 秒" : "未知";
      };
      const per100 = side => total(side) == null ? "未知" : Math.round(total(side) * 100 / ids.size).toLocaleString();
      const equalTools = rows.every(toolSet);
      const recorded = rows.filter(r => [r.full, r.compact].every(a => a.steps?.length)).length;
      const complete = rows.filter(metered).length;
      const chart = h("div");
      result.replaceChildren(h("p", "watch-lede", `${mode[first.kind]} · ${rows.length} 批 / ${ids.size} 条`),
        h("p", "watch-sub", `历史去向 ${known} 条 · 初始材料指纹吻合 ${matched}/${rows.length} 批。${first.material === "events_only" ? "仅按事件重新切批，没有当时的上下文。" : first.material === "captured" ? "报告标为当班封存；本页未读取原账本。" : "人工材料，未核验外部工具响应。"}`),
        h("p", "watch-sub", bRows ? from + " → " + to + " · 两份报告，非全系统对照" : first.baseline ? "固定旧判决器 " + first.baseline.slice(0, 10) + " → 精简 " + (first.candidate?.slice(0, 10) || "版本未知") + "（非完整系统）" : "同一判决器 · 完整输入 → 精简输入"),
        h("p", "watch-sub", (first.full.refs.system && first.full.refs.system !== first.compact.refs.system ? "分拣说明不同。" : "") +
          (first.artifact ? "模型制品 " + first.artifact.slice(0, 12) + " · " + first.protocol : "")),
        chart, h("p", null, "首轮 JSON 编码量（非账单） " + pair("first_encoded")),
        h("p", null, `请求 ${pair("calls")} · 输入 ${pair("input")} · 缓存命中 ${pair("cached")} · 输出 ${pair("output")}`),
        h("p", null, `输入与输出合计 ${total("full") ?? "未知"} → ${total("compact") ?? "未知"}`),
        h("p", "watch-sub", `判决可比较 ${paired}/${ids.size} 条 · 不再叫醒 ${paired ? lost : "未知"} · 新增叫醒 ${paired ? added : "未知"} · 标注关键样本新增漏判 ${critical ? missed + "/" + critical : "未评估"}`),
        h("p", "watch-sub", "每百条输入与输出合计 " + per100("full") + " → " + per100("compact")),
        h("p", "watch-sub", "每批模型请求累计 P95：" + p95("full") + " → " + p95("compact") + "（含冷启动等，不是线上分拣延迟）"),
        h("p", "watch-sub", "标为不应叫醒却判为叫醒：" + (quiet ? oldNoise + " → " + newNoise + "（共 " + quiet + " 条）" : "未评估") + "。不代表实际发出或重复联系。"));
      const chartable = first.kind === "inference" && paired === ids.size && equalTools && recorded === rows.length &&
        hash(first.artifact) && hash(first.candidate) && first.protocol && first.experiment && first.batch_count &&
        ["provided", "captured"].includes(first.material) && rows.every(r => hash(r.scene_hash) &&
          [r.full, r.compact].every(a => ["standing", "live", "details", "body", "system"].every(k => hash(a.refs[k]))));
      if (chartable) {
        const names = bRows ? [from, to] : [version(first, "full"), version(first, "compact")];
        chart.append(replayChart(rows, ids.size, names, rows.every(eligible)));
      } else if (first.kind === "inference") {
        result.append(h("p", "watch-sub", "未取得整组同条件推理记录，不绘制版本对照图。"));
      }
      if (!equalTools) result.append(h("p", "watch-soon", "两侧可用工具不同或未知，只展示原始数据，不计算收益。"));
      if (critical) result.append(h("p", "watch-sub", "可比关键样本未叫醒 " + oldMiss + " → " + newMiss + "（共 " + critical + " 条）"));
      if (paired < ids.size && first.kind !== "offline") result.append(h("p", "watch-soon", "部分批次指纹、工具响应或模型结果无法核对。请求数包含失败尝试。"));
      const before = sum("full", "input"), after = sum("compact", "input");
      if (first.kind === "offline") {
        result.append(h("p", "watch-sub", "仅编码，未调用模型，不计算收益。"));
      } else {
        result.append(h("p", "watch-sub", `双侧有逐次记录 ${recorded}/${rows.length} 批 · 同模型判决且用量完整 ${complete}/${rows.length} 批`));
      }
      if (first.kind !== "offline" && (paired !== ids.size || !rows.every(eligible))) {
        const reason = recorded < rows.length ? "缺少逐次请求记录，旧汇总仅供参考" :
          ["full", "compact"].some(side => total(side) == null) ? "请求失败或用量不全" :
          ["full", "compact"].some(side => sum(side, "cached") == null) ? "缺少缓存命中数据，未知不按零算" :
          first.kind === "mock" ? "模拟结果不能证明真实消耗" : "模型、基线、材料或判决未满足对照条件";
        result.append(h("p", "watch-soon", reason + "。不计算成本收益。"));
      } else if (paired === ids.size && before > 0 && after > 0) {
        result.append(h("p", null, "全轮输入变化 " + ((after / before - 1) * 100).toFixed(2) + "%（仅此样本，非费用）"));
      }
      for (let i = 0; i < changes.length; i += 50) {
        const details = h("details", null, null, [h("summary", "watch-more", "差异与标注 · " + (i + 1) + "–" + Math.min(i + 50, changes.length) + " / " + changes.length),
          ...changes.slice(i, i + 50).map(s => h("p", null, s))]);
        details.open = i === 0;
        result.append(details);
      }
      if (!bRows) input.value = "";
    } catch (e) { result.textContent = e instanceof RangeError && e.message.startsWith("不能跨报告比较") ? e.message : "报告无法核对，每份须为同一次实验中不重复的完整 JSONL。"; }
  };
  return h("details", null, null, [h("summary", "watch-more", "历史对照 · 读取本地报告"),
    h("p", "watch-sub", "只在此页对照两种分拣输入，不上传、不保存、不发送消息。未验证模型和材料真实性，模拟数据不能证明收益。"),
    input, h("details", null, null, [h("summary", "watch-more", "另选一个版本 · 可选"),
      h("p", "watch-sub", "第二份留空时看单次实验。跨报告需同模型、同工具和同一组原始材料；仅使用本地推理报告。"),
      h("label", null, "版本 A · 上方报告", [left]), h("label", null, "版本 B · 下方报告", [right]), second]),
    h("div", "watch-replay-actions", null, [button("watch-more", "查看对照", show), button("watch-more", "清空报告", () => {
      input.value = second.value = "";
      result.replaceChildren();
    })]), result]);
}

function growthView(date, query) {
  const body = h("div", "watch-health", "正在核对原话和当时的判断…");
  const load = async () => {
    try {
      const d = await query("growth", { date }, { cache: "none" });
      const cards = d.feedback.map(r => {
        const a = r.attempt;
        return h("article", "watch-usage-card watch-concern", null, [
          h("b", null, r.quote ? "「" + r.quote + "」" : "原话暂不可核对"),
          h("p", "watch-sub", stamp(r.at) + " · 我的解读：" + r.label),
          h("p", null, "#" + r.event + " · " + (a ? labels[a.route] : "未找到当时的追踪记录")),
          h("p", "watch-why", r.verdict ? r.verdict.title + " · " + (r.verdict.why || "未说明理由") : "当时的判断依据无法核对"),
          a?.deferred && h("p", "watch-why", "未直接交接，转入待看"),
          a?.run && execution(a.run, query),
          h("details", null, null, [h("summary", "watch-more", "核对出处"),
            h("p", "watch-why", "用户消息 · " + r.message), h("p", "watch-why", "批次 · " + r.batch),
            ...Object.entries(a?.refs ?? {}).map(([k, v]) => h("p", "watch-sub", k + " · " + v))]),
        ]);
      });
      const changes = d.memory.map(m => h("p", null, m.at + "  " + m.mark + " " + m.text));
      body.replaceChildren(h("p", "watch-lede", "你明确说过的，才算反馈"),
        h("p", "watch-sub", d.enabled ? "直接在主对话说出编号和感受，比如“#e12 那次提醒太晚了”。按反馈日展示，更正保留原记录。" : "未开启登记或追踪。关闭反馈时保留记录、暂停展示。"),
        section("你的反馈", String(cards.length), cards.length ? cards : [h("p", "watch-why", "这一天没有登记反馈。没回复不代表不喜欢。")]),
        section("记忆变化", String(changes.length), changes.length ? changes : [h("p", "watch-why", "这一天没有读到记忆变更记录。")]),
        replayView(d.feedback));
      if (d.gaps) body.prepend(h("p", "watch-soon", "部分追踪记录不可读，关联可能不全"));
    } catch (error) {
      body.replaceChildren(h("p", "watch-why", "核对失败：" + error), button("watch-more", "重新读取", load));
    }
  };
  void load();
  return [body];
}

function auditBars(groups, scale, render) {
  const detail = h("div");
  const bars = h("div", "watch-bars");
  for (const { label, rows, value, text } of groups) {
    const bar = button("watch-bar", null, () => {
      const open = bar.getAttribute("aria-pressed") !== "true";
      for (const node of bars.children) node.setAttribute("aria-pressed", String(open && node === bar));
      detail.replaceChildren();
      if (!open) return;
      detail.append(h("b", null, label + " · " + rows.length + " 条记录"));
      function page(from) {
        detail.append(...rows.slice(from, from + 20).map(render));
        if (rows.length > from + 20) {
          const more = button("watch-more", "继续查看", () => { more.remove(); page(from + 20); });
          detail.append(more);
        }
      }
      page(0);
    }, label + " · " + text);
    bar.setAttribute("aria-pressed", "false");
    const meter = h("progress");
    meter.max = scale || 1;
    meter.value = value;
    meter.setAttribute("aria-hidden", "true");
    bar.append(h("span", null, label), meter, h("b", null, text));
    bars.append(bar);
  }
  return h("div", null, null, [bars, detail]);
}

// 事件数、观察段数、回合数不能混成一条漏斗。所有横条都按事件计，合批回合单独去重。
function eventPath(d, day, query) {
  if (!d.items.length) return h("p", "watch-why", "所选日没有落盘事件");
  const grouped = new Set(d.observation.segments.flatMap(segment => segment.members));
  const confirmed = new Set(pushes(day).filter(m => m.message && m.phase === "delivered").map(m => m.message));
  const linked = new Set(allRounds(day).filter(r => r.push_refs.some(ref => confirmed.has(ref))).map(r => r.session));
  const judged = d.items.filter(e => e.attempts.some(a => a.committed && ["wake", "log", "inbox"].includes(a.route)));
  const wakes = e => e.attempts.filter(a => a.committed && a.route === "wake");
  const called = judged.filter(e => wakes(e).length);
  const handed = called.filter(e => wakes(e).some(a => a.run?.dispatch));
  const delivered = handed.filter(e => wakes(e).some(a => a.run?.dispatch && linked.has(a.run.session)));
  const groups = [["原始事件", d.items], ["已提交判决", judged], ["判为叫醒", called], ["已交接", handed]];
  if (!day.talk_unavailable) groups.push(["关联已送达", delivered]);
  const chart = auditBars(groups.map(([label, rows]) => ({ label, rows, value: rows.length, text: rows.length + " 条" })),
    d.items.length, e => traceItem(e, query, day.date));
  return section("事件路径", "点横条核对原记录", [
    h("p", "watch-sub", `按当日原文重建 ${d.observation.units} 段观察 · ${grouped.size} 条事件参与合并，判决仍按事件计。`),
    chart, day.talk_unavailable ? h("p", "watch-soon", "关联送达未知 · " + day.talk_unavailable) :
      h("p", "watch-sub", "只关联当天回合与当天入账且已送达的主对话消息。合批可关联多条事件，不代表逐条提及或已读；跨日或缺记录可能漏计。"),
  ]);
}

// 投递按唯一主对话消息算，不按事件数或调用次数算。只关联当日回合的真实工具回执。
function deliveryMetric(day) {
  const refs = new Set(allRounds(day).flatMap(round => round.push_refs));
  const rows = [...new Map(pushes(day).filter(m => m.message && refs.has(m.message)).map(m => [m.message, m])).values()];
  const detail = m => h("div", null, null, [
    h("p", null, phaseText(m) + " · " + m.text),
    h("p", "watch-sub", "消息入账 · " + (m.recorded_at || "时间未知")),
    h("p", "watch-sub", "渠道确认 · " + (m.confirmed_at || "时间未知")),
    h("p", "watch-sub", "投递引用 · " + m.message),
  ]);
  const value = m => m.phase === "delivered" && m.confirmed_at ? m.confirmation_seconds : null;
  const note = () => {
    if (day.talk_unavailable) return h("p", "watch-soon", "全天投递计时未知 · " + day.talk_unavailable);
    if (!rows.length) return h("p", "watch-why", "未关联到当天入账且有当日回合引用的主动消息。跨日或缺记录可能漏计。");
    const missing = rows.filter(m => !Number.isFinite(value(m)));
    if (!missing.length) return null;
    return h("details", null, null, [h("summary", "watch-more", "未计时 · " + missing.length + " 条"),
      ...missing.map(m => h("div", null, null, [h("b", null, m.phase !== "delivered" ? phaseText(m) :
        m.confirmed_at ? "确认早于入账，未计入" : "已送达，缺少渠道确认时刻"), detail(m)]))]);
  };
  return ["投递确认", "主动消息入账 → 对应渠道在本地确认送达", day.talk_unavailable ? [] : rows,
    m => m.recorded_at, value, detail, note];
}

function timingView(d, query, day) {
  const date = day.date;
  const span = (a, b) => {
    const ms = Date.parse(b) - Date.parse(a);
    return Number.isFinite(ms) && ms >= 0 ? ms / 1000 : null;
  };
  const runs = [...new Map(d.runs.map(r => [r.session, r])).values()];
  const metrics = [
    ["分拣", "落盘 → 首次有效判决", d.items, e => e.received, e => e.seconds, e => traceItem(e, query, date)],
    ["排队", "入队 → 交接", runs.filter(r => r.queued), r => r.dispatch || r.queued, r => span(r.queued, r.dispatch), r => execution(r, query)],
    ["执行观察", "发起 → 观测到结果", runs, r => r.dispatch, r => span(r.started, r.observed), r => execution(r, query)],
    deliveryMetric(day),
  ];
  const tabs = h("div", "watch-day-cards");
  const plot = h("div");
  for (const [label, range, rows, start, value, detail, note] of metrics) {
    const samples = rows.map(row => ({ row, at: start(row), n: value(row) }))
      .filter(s => s.at && Number.isFinite(s.n) && s.n >= 0).sort((a, b) => a.n - b.n);
    const p95 = sorted => sorted[Math.ceil(sorted.length * .95) - 1]?.n;
    const select = () => {
      for (const node of tabs.children) node.setAttribute("aria-pressed", String(node === tab));
      const coverage = note && day.talk_unavailable ? "样本数未知" : "完整计时 " + samples.length + " / " + rows.length;
      plot.replaceChildren(h("p", "watch-sub", range + " · " + coverage));
      const gap = note?.();
      if (gap) plot.append(gap);
      if (!samples.length) return;
      const hours = new Map();
      for (const s of samples) {
        const hour = s.at.slice(5, 13).replace("T", " ") + " 时";
        if (!hours.has(hour)) hours.set(hour, []);
        hours.get(hour).push(s);
      }
      const groups = [...hours].sort(([a], [b]) => a.localeCompare(b)).map(([hour, batch]) => ({
        label: hour + " · " + batch.length, rows: batch.slice().reverse(), value: p95(batch), text: duration(p95(batch)),
      }));
      plot.append(auditBars(groups, Math.max(...groups.map(g => g.value)), s => h("div", null, null, [
        h("p", "watch-sub", label + " · " + duration(s.n)), detail(s.row),
      ])));
    };
    const tab = button("watch-day-card", null, select);
    tab.append(h("b", null, label), h("span", null, duration(p95(samples))));
    tab.setAttribute("aria-pressed", "false");
    tabs.append(tab);
    if (tabs.children.length === 1) select();
  }
  return section("分段耗时", "每小时 P95 · 点开看样本", [tabs, plot,
    h("p", "watch-sub", "分拣按落盘，回合按交接，投递按消息入账时刻分组。执行观察含结果查询等待。投递仅统计当日回合关联的当日主对话消息，含本地处理，不代表网络耗时或已读。缺计时不算零。")]);
}

function choices(options, draw, cards = false) {
  const tabs = h("div", cards ? "watch-day-cards" : "watch-filters");
  const content = h("div");
  for (const [name, value, count] of options) {
    const select = () => {
      for (const node of tabs.children) node.setAttribute("aria-pressed", String(node === tab));
      content.replaceChildren(draw(value));
    };
    const tab = button(cards ? "watch-day-card" : "watch-tab", null, select);
    tab.append(h("span", null, name), h("b", null, count == null ? "" : " " + count));
    tabs.append(tab);
    if (tabs.children.length === 1) select();
    else tab.setAttribute("aria-pressed", "false");
  }
  return h("div", null, null, [tabs, content]);
}

// 旧批次没有链时只说失败后提交。不用现配置或相邻退避记录推断调用顺序。
function modelTimeline(d, query, date) {
  const items = new Map(d.items.map(e => [e.id, e]));
  const events = d.model_events.map(e => ({ at: e.at, name: e.model || "默认模型",
    label: e.stage === "cooldown" ? "退避" : "调用恢复", note: e.reason ? e.reason + " · 冷却至 " + stamp(e.until) : "调用已返回，不代表分拣已提交" }));
  for (const b of d.model_batches) {
    const n = b.failures;
    const chain = b.chain?.map(id => id || "默认模型");
    const valid = !b.ambiguous && Number.isInteger(n) && n >= 0;
    let label = "待核对";
    if (valid && b.stage === "failed" && n && !b.model && !b.committed && (!chain || n === chain.length)) label = "全链失败";
    if (valid && b.stage === "judged" && b.model && (!chain || n < chain.length)) {
      label = !b.committed ? "未见提交" : !n ? "判决已提交" : chain && !chain.slice(0, n).includes(chain[n]) ? "备用接手" : "失败后提交";
    }
    const path = chain && label !== "待核对" ? chain.slice(0, n + (b.stage === "judged" ? 1 : 0)).join(" → ") : "";
    events.push({ at: b.ended || b.began, label, name: b.ambiguous ? "批次记录冲突" : path || b.model || "未记录链路",
      note: [b.model && !b.ambiguous ? "判决模型 " + b.model : "", valid ? "失败 " + n + " 次" : "", "批次 " + b.batch].filter(Boolean).join(" · "), batch: b });
  }
  events.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  const render = rows => {
    const detail = h("div", "watch-model-log");
    if (!rows.length) return h("p", "watch-why", "没有对应追踪记录");
    function page(from) {
      for (const e of rows.slice(from, from + 24)) {
        const entry = h("details", "watch-transition", null, [h("summary", null, null, [h("time", null, e.at.slice(11, 19)),
          h("b", ["退避", "全链失败", "待核对", "未见提交"].includes(e.label) ? "watch-soon" : null, e.label), h("span", null, e.name)]),
          h("p", "watch-sub", e.note)]);
        if (e.batch) entry.addEventListener("toggle", () => {
          if (!entry.open || entry.childElementCount > 2) return;
          for (const id of e.batch.events) {
            const item = items.get(id);
            entry.append(item && !e.batch.ambiguous && item.attempts.some(a => a.batch === e.batch.batch)
              ? traceItem(item, query, date) : h("p", "watch-why", "#" + id + " · 未匹配到当日唯一记录"));
          }
        });
        detail.append(entry);
      }
      if (rows.length > from + 24) {
        const more = button("watch-more", "更多时间记录", () => { more.remove(); page(from + 24); });
        detail.append(more);
      }
    }
    page(0);
    return detail;
  };
  const options = [["全部", events], ["备用接手", events.filter(e => e.label === "备用接手")],
    ["全链失败", events.filter(e => e.label === "全链失败")], ["退避与恢复", events.filter(e => !e.batch)]];
  return section("模型时间线", "按批次和状态变化，不按事件数", [
    ...d.models.map(m => h("p", m.cooling ? "watch-soon" : "watch-sub", "当前 · " + m.model + " · " + (m.cooling ? m.pause.reason + "，冷却至 " + stamp(m.pause.until) : m.pause ? "等待下批探测" : "未退避"))),
    h("p", "watch-sub", "以下按所选日判决时间排列，未见结果按开始时间。展开看批次和原始事件。"),
    choices(options.map(([name, rows]) => [name, rows, rows.length]), render)]);
}

// 值班按日志所在分钟，后台按回合记录分钟；重复出现的会话只取一次，不按事件复制整批用量。
function resourceTrend(day) {
  const entries = [];
  const seen = new Set();
  for (const tick of day.ticks) {
    for (const stat of tick.watcher) entries.push({ at: tick.at, kind: "值班员", stat });
    for (const r of tick.rounds) {
      if (seen.has(r.session)) continue;
      seen.add(r.session);
      const kind = r.thought ? "日常思考" : "其他后台";
      for (const stat of r.usage.models) entries.push({ at: tick.at, kind, stat, session: r.session, label: r.label });
    }
  }
  const show = source => {
    const hours = new Map();
    for (const row of entries) {
      if (source !== "合计" && source !== row.kind) continue;
      const hour = row.at.slice(0, 2) + " 时";
      if (!hours.has(hour)) hours.set(hour, []);
      hours.get(hour).push(row);
    }
    if (!hours.size) return h("p", "watch-why", "没有可查的模型用量记录");
    const metrics = [];
    for (const [name, field] of [["输入", "input_tokens"], ["输出", "output_tokens"], ["缓存命中", "hit_tokens"]]) {
      // 老格式合计没有逐项上报数。缺少对应凭据的 0 不能证明实际为 0。
      const known = s => Number.isSafeInteger(s[field]) && (field === "hit_tokens" ? s.cache_reported_calls > 0 && s[field] >= 0 : s.reported_calls > 0 && s[field] > 0);
      const groups = [];
      const missing = [];
      for (const [hour, rows] of hours) {
        const measured = rows.filter(r => known(r.stat));
        const value = measured.reduce((sum, r) => sum + r.stat[field], 0);
        if (measured.length) groups.push({ label: hour, value, rows, text: fmt(value) + (measured.length < rows.length ? " · 部分" : "") });
        else missing.push(hour);
      }
      const total = groups.reduce((sum, g) => sum + g.value, 0);
      const render = () => h("div", null, null, [
        missing.length ? h("p", "watch-why", name + "未知：" + missing.join("、")) : null,
        groups.length ? auditBars(groups, Math.max(...groups.map(g => g.value)), r => h("div", "watch-meter-row", null, [
          h("p", null, r.at + " · " + (r.label || r.kind) + " · " + r.stat.model + " · " + r.stat.calls + " 次"),
          h("b", null, name + " " + (known(r.stat) ? r.stat[field] : "未知")),
          r.session && h("p", "watch-sub", r.session),
        ])) : null,
      ]);
      metrics.push([name, render, groups.length ? fmt(total) : "未知"]);
    }
    return choices(metrics, render => render(), true);
  };
  return section("用量趋势", "按日志小时 · 已记录的 Token", [choices(["合计", "值班员", "日常思考", "其他后台"].map(k => [k, k]), show),
    h("p", "watch-sub", "只合计有记录的用量，不是账单。缓存命中已包含在输入中；缺报、旧日志或缺失回合可能低估总量。")]);
}

function healthView(day, query, refresh) {
  const date = day.date;
  const body = h("div", "watch-health", "正在读取分段记录…");
  const load = async () => {
    try {
      const d = await query("health", { date }, { cache: "none" });
      const metric = (name, x) => h("div", "watch-usage-card", null, [h("b", null, name + " · P95 " + duration(x.p95)),
        h("p", "watch-sub", "有完整计时 " + x.samples + " / " + x.total)]);
      const list = h("div");
      const input = h("input", "watch-search");
      input.type = "search";
      input.placeholder = "按事件编号、来源或标题查找";
      input.setAttribute("aria-label", input.placeholder);
      const draw = () => {
        const key = input.value.trim().toLowerCase();
        const rows = d.items.filter(e => ("#" + e.id + " " + e.source + " " + e.title).toLowerCase().includes(key));
        list.replaceChildren();
        if (!rows.length) list.append(h("p", "watch-why", "没有匹配的事件"));
        function page(from) {
          list.append(...rows.slice(from, from + 40).map(e => traceItem(e, query, date)));
          if (rows.length > from + 40) {
            const more = button("watch-more", "继续加载", () => { more.remove(); page(from + 40); });
            list.append(more);
          }
        }
        page(0);
      };
      input.addEventListener("input", draw);
      draw();
      const active = Object.values(d.active).map(k => labels[k] ?? k);
      const live = "当前待分拣 " + d.backlog + (d.oldest ? " · 最早 #" + d.oldest + " 已等 " + duration(d.waiting) : "") +
        (active.length ? " · 运行中：" + active.join("、") : "");
      body.replaceChildren(h("p", "watch-lede", live), h("div", "watch-usage-bar", null, [metric("全部", d.all), metric("快车道", d.fast)]),
        h("p", "watch-sub", "按所选日落盘的事件统计，到首次成功分拣为止，含重试等待。快车道按当前来源设置。"),
        eventPath(d, day, query), timingView(d, query, day),
        section("当前执行队列", d.queue_enabled ? "异步 · " + d.jobs.length + " 条未结" : d.jobs.length ? "已暂停，保留未结任务" : "串行模式",
          d.jobs.map(j => h("p", j.issue ? "watch-soon" : "watch-sub", [j.urgent ? "实时文字" : labels[j.kind], stamp(j.queued),
            Object.keys(j.origins).map(id => "#" + id).join("、"), j.issue || (j.submitting ? "只查原回合结果" : "待执行"), j.session].filter(Boolean).join(" · ")))),
        modelTimeline(d, query, date), resourceTrend(day),
        section("版本对照", "本机回放 · 不使用上方的日统计", [replayView([])]),
        section("后台回合", "按交接日，未交接按入队日 · 回合完成不代表消息送达", d.runs.length ? d.runs.map(r => execution(r, query)) : [h("p", "watch-why", "无回合追踪记录")]),
        section("事件追踪", "最近 14 天及今天", [input, list]));
      if (d.capture_errors) body.prepend(h("p", "watch-soon", "本次运行封存或清理失败 " + d.capture_errors + " 次，核对私有目录权限与到期资料"));
      if (d.degraded) body.prepend(h("p", "watch-soon", "分拣降级 · " + stamp(d.degraded) + " 起模型链全部失败，未判事件留在队列"));
      if (!d.enabled) body.prepend(h("p", "watch-soon", "追踪已关闭，只显示已有记录"));
      if (d.gaps || d.write_errors) body.prepend(h("p", "watch-soon", "记录不全 · 读取缺口 " + d.gaps + " · 本次运行写入异常 " + d.write_errors));
    } catch (error) { body.replaceChildren(h("p", "watch-why", "读取失败：" + error), button("watch-more", "重试", load)); }
  };
  void load();
  return [button("watch-more", "刷新追踪", refresh), body];
}

function mount(host, context) {
  const state = { data: null, tab: "today", raw: false, redraw: () => {}, error: "" };
  const shift = (days) => { const day = new Date(`${state.data.date}T00:00:00Z`); day.setUTCDate(day.getUTCDate() + days); load(day.toISOString().slice(0, 10)); };
  function draw() {
    if (state.error) return host.replaceChildren(h("p", "watch-why", state.error), button("watch-more", "重新读取", () => load(state.data?.date)));
    if (!state.data) return host.replaceChildren(h("p", "watch-why", "正在读取…"));
    const data = state.data;
    if (context.panel.size() === "compact") return host.replaceChildren(compactView(data, context.panel));
    const next = button("watch-nav", "›", () => shift(1), "后一天");
    next.disabled = data.date >= data.today;
    const tabs = [["today", "这一天"], ["health", "追踪"], ["observations", "观察"], ["concerns", "关注"], ["growth", "成长"], ...FILES].map(([key, label]) => {
      const node = button("watch-tab", label, () => {
        state.tab = key;
        if (key === "concerns") { revision++; draw(); }
        else void load(data.date === data.today ? undefined : data.date);
      });
      node.setAttribute("aria-selected", String(state.tab === key));
      return node;
    });
    state.redraw = draw;
    const body = state.tab === "today" ? [...dailyView(data, context.query,
      () => { state.tab = "concerns"; revision++; draw(); }, () => load(data.date === data.today ? undefined : data.date)),
      section("用量", "", [usageView(data)])]
      : state.tab === "concerns" ? concernView(context.query)
      : state.tab === "growth" ? growthView(data.date, context.query)
      : state.tab === "health" ? healthView(data, context.query, () => load(data.date))
      : state.tab === "observations" ? observationsView(data, context.query)
      : state.tab === "WATCH.md" ? ordersView(data, state)
      : state.tab === "notes.md" ? notesView(data.files["notes.md"])
      : [h("pre", "watch-file", data.files[state.tab] || "（空）")];
    host.replaceChildren(h("div", "watch-page", null, [
      state.tab === "concerns" ? h("header", "watch-head", "持续关注 · 当前") : h("header", "watch-head", null, [button("watch-nav", "‹", () => shift(-1), "前一天"), h("b", null, data.date), next]),
      h("div", "watch-tabs", null, tabs), ...body]));
  }
  let revision = 0;
  async function load(date) {
    const request = ++revision;
    try {
      const data = await context.query("day", date ? { date } : {}, { cache: "none" });
      if (request !== revision) return;
      state.data = data;
      state.error = "";
    } catch (error) {
      if (request !== revision) return;
      state.error = `读取失败：${error instanceof Error ? error.message : error}`;
    }
    draw();
  }
  const stops = [context.onInvalidate(draw), context.onShown(() => load(state.data?.date === state.data?.today ? undefined : state.data?.date))];
  draw();
  void load();
  return () => { revision++; for (const stop of stops) stop(); host.replaceChildren(); };
}

const panel = {
  label: "值班",
  iconSvg: ICON,
  async status({ query }) {
    const data = await query("status", {}, { cache: "none" });
    if (!data?.has_ticks) return null;
    return { text: data.talk_unavailable || `今天有 ${data.said} 条主动消息记录` };
  },
  mount,
};

export default { slots: { "sidebar.panels": panel } };
