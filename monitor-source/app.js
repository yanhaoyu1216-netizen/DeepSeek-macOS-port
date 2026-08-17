/* DeepSeek Worker Monitor - 前端
 *
 * 统一监管渐进增强：
 *   - 优先轮询 /api/v1/status、/api/v1/tasks、/api/v1/accounts、
 *     /api/v1/sources；旧 API（/api/tasks、/api/balance）只在对应 v1
 *     接口失败时回退。
 *   - 各服务独立加载、独立降级：一个区域失败不影响其他区域。
 *   - 展示最近活跃任务 + 另有 N 个、来源/账户筛选、当前/历史、
 *     模型/状态/用量 token、费用方法（上游准确/本地估算/余额差估算/
 *     不可用）、账户余额/币种/stale/低余额告警、数据保留状态；共享余额池
 *     只渲染一张“DeepSeek 共享余额”卡（包含 Codex/Hermes），绝不重复。
 *   - 任务历史按本机日期浏览：默认今天，单日严格由服务端过滤；超过 10 条
 *     时历史框只显示前 10 条高度，其余同日记录在框内滚动，绝不混入其他日期。
 *   - 不显示 Keychain service/account；绝不使用不可信 innerHTML。
 */
(function () {
  "use strict";

  var POLL_MS = 3000;
  var BALANCE_ERROR_TEXT = "余额读取失败，请稍后点击刷新重试";
  var HISTORY_MAX_VISIBLE = 10;
  var HISTORY_PAGE_SIZE = 200;
  var HISTORY_MAX_PAGES = 50;
  var HISTORY_MAX_ROWS = 5000;
  var HISTORY_SCROLL_BOTTOM_TOLERANCE = 4;

  // Node 下做纯前端自检时不触碰 DOM。
  var el = typeof document === "undefined" ? null : {
    refreshBtn: document.getElementById("refresh-balance"),
    balanceValue: document.getElementById("balance-value"),
    balanceDetail: document.getElementById("balance-detail"),
    balanceTime: document.getElementById("balance-time"),
    balanceError: document.getElementById("balance-error"),
    accountList: document.getElementById("account-list"),
    statusDot: document.querySelector(".status-dot"),
    workerPet: document.getElementById("worker-pet"),
    workerPetStage: document.getElementById("worker-pet-stage"),
    statusGrid: document.querySelector(".status-grid"),
    summaryDock: document.getElementById("summary-dock"),
    dockWorkerDot: document.getElementById("dock-worker-dot"),
    dockWorkerText: document.getElementById("dock-worker-text"),
    dockBalanceValue: document.getElementById("dock-balance-value"),
    dockBalanceChip: document.getElementById("dock-balance-chip"),
    dockWorkerChip: document.getElementById("dock-worker-chip"),
    dockTasks: document.getElementById("dock-tasks"),
    dockTaskCount: document.getElementById("dock-task-count"),
    dockTaskLinks: document.getElementById("dock-task-links"),
    retentionCard: document.getElementById("retention-card"),
    retentionLine: document.getElementById("retention-line"),
    retentionNote: document.getElementById("retention-note"),
    retentionChip: document.getElementById("retention-chip"),
    retentionChipValue: document.getElementById("retention-chip-value"),
    filterBar: document.getElementById("filter-bar"),
    filterSource: document.getElementById("filter-source"),
    filterAccount: document.getElementById("filter-account"),
    filterNote: document.getElementById("filter-note"),
    activeSummary: document.getElementById("active-summary"),
    workerStatusTitle: document.getElementById("worker-status-title"),
    workerStatusSub: document.getElementById("worker-status-sub"),
    currentEmpty: document.getElementById("current-empty"),
    currentEmptyTitle: document.getElementById("current-empty-title"),
    currentEmptyHint: document.getElementById("current-empty-hint"),
    currentTasks: document.getElementById("current-tasks"),
    historyEmpty: document.getElementById("history-empty"),
    historyTasks: document.getElementById("history-tasks"),
    historyPrev: document.getElementById("history-prev"),
    historyNext: document.getElementById("history-next"),
    historyDate: document.getElementById("history-date"),
    historyToday: document.getElementById("history-today"),
    historyYesterday: document.getElementById("history-yesterday"),
    historyCount: document.getElementById("history-count"),
    historyScroll: document.getElementById("history-scroll"),
    historyEnd: document.getElementById("history-end"),
    historyEndText: document.getElementById("history-end-text"),
    historyPrevShortcut: document.getElementById("history-prev-shortcut")
  };

  var QUEUE_REASON_TEXT = {
    waiting_same_project: "等待同项目任务完成",
    waiting_slot: "等待可用 Worker 槽位"
  };

  var COST_REASON_TEXT = {
    balance_start_unavailable: "开始余额快照缺失",
    balance_end_unavailable: "结束余额快照失败",
    balance_incomplete: "余额数据不完整",
    balance_increased: "余额增加（可能中途充值）",
    zero_duration: "运行时长为零",
    missing_snapshot: "余额快照缺失",
    snapshot_failure: "余额快照读取失败",
    stale_snapshot: "余额快照已过期",
    account_mismatch: "前后余额账户不一致",
    no_balance_entry: "缺少可用余额记录",
    currency_mismatch: "前后余额币种不一致",
    recharge_or_negative_delta: "余额差异常，可能中途充值或存在并发变化",
    no_cost_source: "缺少上游费用与 Token/余额依据",
    credential: "凭据不可用",
    upstream: "余额读取失败"
  };

  var FEE_METHOD_TEXT = {
    upstream_exact: "上游准确费用",
    token_local_estimate: "本地 Token 估算",
    balance_delta_estimate: "余额差估算",
    unavailable: "暂不可核算"
  };

  var UNIFIED_COST_REASON_TEXT = {
    balance_start_unavailable: "开始余额快照缺失",
    balance_end_unavailable: "结束余额快照失败",
    balance_incomplete: "余额数据不完整",
    balance_increased: "余额增加（可能中途充值）",
    zero_duration: "运行时长为零",
    no_pricing: "缺少本地定价",
    no_tokens: "无 token 用量",
    unknown_account: "未知账户",
    missing_snapshot: "余额快照缺失",
    snapshot_failure: "余额快照读取失败",
    stale_snapshot: "余额快照已过期",
    account_mismatch: "前后余额账户不一致",
    no_balance_entry: "缺少可用余额记录",
    currency_mismatch: "前后余额币种不一致",
    recharge_or_negative_delta:
      "余额差异常，可能中途充值或存在并发变化，无法可靠核算金额",
    no_cost_source: "缺少上游费用与 Token/余额依据",
    credential: "凭据不可用",
    upstream: "余额读取失败"
  };

  // 未知 reason 的安全回退：不把内部标识/异常细节直接展示给用户。
  var UNIFIED_COST_UNKNOWN_REASON = "核算信息暂不完整";

  var scrollProgressTarget = 0;
  var scrollProgressShown = 0;
  var scrollMotionFrame = null;
  var scrollTargetRunId = null;
  var scrollTargetClearTimer = null;
  var workerWasActive = false;
  var workerFinishTimer = null;
  var historyState = {
    dateKey: null,
    todayKey: null,
    total: 0,
    count: 0,
    requestSeq: 0,
    resetScroll: false,
    historyOk: false
  };

  var v1 = {
    statusOk: false,
    tasksOk: false,
    accountsOk: false,
    sourcesOk: false,
    sourceFilter: "",
    accountFilter: "",
    sources: [],
    accounts: [],
    pools: [],
    alerts: []
  };

  function scrollMotionAllowed() {
    return el.statusGrid && el.summaryDock &&
      !window.matchMedia("(prefers-reduced-motion: reduce)").matches &&
      !window.matchMedia("(max-width: 860px)").matches;
  }

  function applyScrollMotion(progress) {
    if (!el.statusGrid || !el.summaryDock) return;
    var value = Math.max(0, Math.min(1, progress));
    var stageOpacity = 1 - Math.max(0, (value - 0.48) / 0.52);
    var dockOpacity = Math.max(0, (value - 0.24) / 0.66);
    el.statusGrid.style.opacity = String(stageOpacity);
    el.statusGrid.style.transform =
      "translate3d(0, " + (-value * 14) + "px, 0) scale(" + (1 - value * 0.18) + ")";
    el.summaryDock.style.opacity = String(dockOpacity);
    el.summaryDock.style.pointerEvents = dockOpacity > 0.72 ? "auto" : "none";
    el.summaryDock.style.transform =
      "translate3d(" + ((1 - dockOpacity) * 12) + "px, " + ((1 - dockOpacity) * -6) + "px, 0) scale(" + (0.94 + dockOpacity * 0.06) + ")";
  }

  function animateScrollMotion() {
    scrollProgressShown += (scrollProgressTarget - scrollProgressShown) * 0.18;
    if (Math.abs(scrollProgressTarget - scrollProgressShown) < 0.003) {
      scrollProgressShown = scrollProgressTarget;
    }
    applyScrollMotion(scrollProgressShown);
    if (scrollProgressShown !== scrollProgressTarget) {
      scrollMotionFrame = window.requestAnimationFrame(animateScrollMotion);
    } else {
      scrollMotionFrame = null;
    }
  }

  function updateScrollMotion() {
    if (!scrollMotionAllowed()) {
      scrollProgressTarget = 0;
      scrollProgressShown = 0;
      applyScrollMotion(0);
      return;
    }
    scrollProgressTarget = Math.max(0, Math.min(1, window.scrollY / 220));
    if (scrollMotionFrame === null) {
      scrollMotionFrame = window.requestAnimationFrame(animateScrollMotion);
    }
  }

  function formatAmount(raw, currency) {
    var number = Number(raw);
    var amount;
    if (Number.isFinite(number)) {
      amount = number.toLocaleString("zh-CN", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2
      });
    } else {
      amount = String(raw || "");
    }
    if (!amount) return "—";
    if (currency === "CNY") return "¥ " + amount;
    if (currency) return amount + " " + currency;
    return amount;
  }

  function formatTime(value) {
    var date = new Date(value);
    if (isNaN(date.getTime())) return "—";
    return date.toLocaleString("zh-CN", {
      hour12: false,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit"
    });
  }

  function formatDuration(seconds) {
    var value = Number(seconds);
    if (!Number.isFinite(value) || value < 0) return "—";
    var rounded = Math.round(value);
    var hours = Math.floor(rounded / 3600);
    var minutes = Math.floor((rounded % 3600) / 60);
    var secs = rounded % 60;
    if (hours > 0) {
      return hours + " 小时 " + minutes + " 分";
    }
    return (
      String(minutes).padStart(2, "0") + ":" + String(secs).padStart(2, "0")
    );
  }

  function durationFromIso(start, end) {
    var startMs = Date.parse(start);
    if (isNaN(startMs)) return null;
    var endMs = end ? Date.parse(end) : Date.now();
    if (isNaN(endMs) || endMs < startMs) return null;
    return Math.round((endMs - startMs) / 1000);
  }

  function formatMB(bytes) {
    var value = Number(bytes);
    if (!Number.isFinite(value) || value < 0) return "—";
    return (value / (1024 * 1024)).toFixed(1) + " MB";
  }

  /* ----------------------- 历史日期纯函数（可自检） ----------------------- */

  function pad2(value) {
    return String(value).padStart(2, "0");
  }

  function localDateKey(date) {
    return (
      date.getFullYear() +
      "-" +
      pad2(date.getMonth() + 1) +
      "-" +
      pad2(date.getDate())
    );
  }

  function parseDateKey(key) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(String(key || ""))) return null;
    var parts = String(key).split("-").map(Number);
    var date = new Date(parts[0], parts[1] - 1, parts[2]);
    if (localDateKey(date) !== String(key)) return null;
    return date;
  }

  function isValidDateKey(key) {
    return parseDateKey(key) !== null;
  }

  function addDaysKey(key, delta) {
    var date = parseDateKey(key);
    if (!date) return String(key || "");
    date.setDate(date.getDate() + Number(delta) || 0);
    return localDateKey(date);
  }

  function canGoNext(dateKey, todayKey) {
    return (
      isValidDateKey(dateKey) &&
      isValidDateKey(todayKey) &&
      dateKey < todayKey
    );
  }

  function historyNavigate(dateKey, delta, todayKey) {
    var next = addDaysKey(dateKey, delta);
    if (next === dateKey) {
      return { dateKey: dateKey, resetScroll: false };
    }
    if (delta > 0 && !canGoNext(dateKey, todayKey)) {
      return { dateKey: dateKey, resetScroll: false };
    }
    return { dateKey: next, resetScroll: true };
  }

  function historyShortDateLabel(dateKey) {
    var date = parseDateKey(dateKey);
    if (!date) return String(dateKey || "");
    return (date.getMonth() + 1) + "月" + date.getDate() + "日";
  }

  function historyDateLabel(dateKey, todayKey) {
    var date = parseDateKey(dateKey);
    if (!date) return String(dateKey || "");
    if (todayKey && dateKey === todayKey) return "今天";
    if (todayKey && dateKey === addDaysKey(todayKey, -1)) return "昨天";
    var label = historyShortDateLabel(dateKey);
    if (todayKey && date.getFullYear() !== Number(String(todayKey).slice(0, 4))) {
      label = date.getFullYear() + "年" + label;
    }
    return label;
  }

  function historyTitleText(dateKey, todayKey, total) {
    return historyDateLabel(dateKey, todayKey) + " · 共 " + total + " 条";
  }

  function historyEndText(dateKey, todayKey, total) {
    return (
      historyDateLabel(dateKey, todayKey) + "的 " + total + " 条任务已全部显示"
    );
  }

  function historyPrevShortcutText(dateKey, todayKey) {
    return "查看前一天：" + historyShortDateLabel(addDaysKey(dateKey, -1));
  }

  function historyNeedsScroll(count) {
    return count > HISTORY_MAX_VISIBLE;
  }

  function localDayRangeFromKey(dateKey, tzOffsetMinutes) {
    var date = parseDateKey(dateKey);
    if (!date) return null;
    var offset = Number(tzOffsetMinutes) || 0;
    var start = Date.UTC(date.getFullYear(), date.getMonth(), date.getDate());
    start += offset * 60000;
    return [start, start + 86400000];
  }

  function taskDayTimestampMs(task) {
    var raw =
      task.ended_at || task.started_at || task.updated_at || task.created_at;
    var ms = Date.parse(raw);
    return Number.isFinite(ms) ? ms : null;
  }

  function filterHistoryByLocalDay(tasks, dateKey, tzOffsetMinutes) {
    var range = localDayRangeFromKey(dateKey, tzOffsetMinutes);
    if (!range) return [];
    return (Array.isArray(tasks) ? tasks : []).filter(function (task) {
      if (task.status !== "ended" && task.status !== "cancelled") return false;
      var ms = taskDayTimestampMs(task);
      return ms !== null && ms >= range[0] && ms < range[1];
    });
  }

  function textNode(value, fallback) {
    return document.createTextNode(
      value === null || value === undefined || value === ""
        ? fallback || ""
        : String(value)
    );
  }

  function showBalanceError() {
    el.balanceError.textContent = BALANCE_ERROR_TEXT;
    el.balanceError.hidden = false;
  }

  function hideBalanceError() {
    el.balanceError.hidden = true;
  }

  function setBalanceLoading(loading) {
    el.refreshBtn.disabled = loading;
    el.refreshBtn.textContent = loading ? "读取中…" : "刷新";
  }

  function setDockWorkerStatus(text, state) {
    if (el.dockWorkerText) el.dockWorkerText.textContent = text;
    if (!el.dockWorkerDot) return;
    el.dockWorkerDot.classList.remove("ready", "working");
    if (state) el.dockWorkerDot.classList.add(state);
  }

  function setWorkerPet(state) {
    if (!el.workerPet) return;
    var assets = {
      working: { src: "pet-working.png", alt: "Worker 工作中：桌宠正在电脑前执行任务" },
      finishing: { src: "pet-working.png", alt: "Worker 收尾中：桌宠正在完成最后处理" },
      ready: { src: "pet-resting.png", alt: "Worker 空闲：桌宠正在休息" },
      unavailable: { src: "pet-disconnected.png", alt: "Worker 状态暂不可读取" }
    };
    var next = assets[state] || assets.unavailable;
    if (el.workerPetStage) {
      el.workerPetStage.setAttribute("data-state", state === "ready" ? "resting" : state);
    }
    if (el.workerPet.getAttribute("src") === next.src) {
      el.workerPet.setAttribute("alt", next.alt);
      return;
    }
    el.workerPet.classList.add("is-switching");
    el.workerPet.setAttribute("alt", next.alt);
    el.workerPet.setAttribute("src", next.src);
    window.setTimeout(function () {
      el.workerPet.classList.remove("is-switching");
    }, 220);
  }

  function setWorkerStatus(status) {
    var available = status && status.is_available === true;
    var active = available && status.active === true;
    el.statusDot.classList.remove("ready", "working");

    if (!available) {
      workerWasActive = false;
      if (workerFinishTimer !== null) {
        window.clearTimeout(workerFinishTimer);
        workerFinishTimer = null;
      }
      setWorkerPet("unavailable");
      setDockWorkerStatus("状态暂不可读取", null);
      el.workerStatusTitle.textContent = "Worker 状态暂不可读取";
      el.workerStatusSub.textContent = "请稍后重试；不会把未知状态误报为空闲。";
      return;
    }

    if (active) {
      workerWasActive = true;
      if (workerFinishTimer !== null) {
        window.clearTimeout(workerFinishTimer);
        workerFinishTimer = null;
      }
      var hint = typeof status.task_hint === "string" && status.task_hint
        ? status.task_hint
        : "DeepSeek Worker 正在执行任务。";
      el.statusDot.classList.add("working");
      setWorkerPet("working");
      setDockWorkerStatus("Worker 执行中", "working");
      el.workerStatusTitle.textContent = "DeepSeek Worker 正在执行";
      el.workerStatusSub.textContent = "已检测到真实 Worker 进程。";
      return;
    }

    el.statusDot.classList.add("ready");
    if (workerWasActive) {
      workerWasActive = false;
      setWorkerPet("finishing");
      setDockWorkerStatus("Worker 收尾中", "working");
      el.workerStatusTitle.textContent = "Worker 刚刚完成，正在收尾";
      el.workerStatusSub.textContent = "桌宠会保留工作状态约 4 秒。";
      if (workerFinishTimer !== null) window.clearTimeout(workerFinishTimer);
      workerFinishTimer = window.setTimeout(function () {
        workerFinishTimer = null;
        setWorkerPet("ready");
        setDockWorkerStatus("Worker 就绪", "ready");
        el.workerStatusTitle.textContent = "Worker 就绪";
        el.workerStatusSub.textContent = "当前没有检测到运行中的 DeepSeek Worker。";
      }, 4000);
      return;
    }
    setWorkerPet("ready");
    setDockWorkerStatus("Worker 就绪", "ready");
    el.workerStatusTitle.textContent = "Worker 就绪";
    el.workerStatusSub.textContent = "当前没有检测到运行中的 DeepSeek Worker。";
  }

  function setCurrentEmpty(title, hint) {
    el.currentEmptyTitle.textContent = title;
    el.currentEmptyHint.textContent = hint || "";
    el.currentEmpty.hidden = false;
    el.currentTasks.hidden = true;
    while (el.currentTasks.firstChild) {
      el.currentTasks.removeChild(el.currentTasks.firstChild);
    }
  }

  function setHistoryEmpty(title, hint) {
    el.historyEmpty.querySelector(".empty-title").textContent = title;
    var hintNode = el.historyEmpty.querySelector(".empty-hint");
    if (hintNode) hintNode.textContent = hint || "";
    el.historyEmpty.hidden = false;
    el.historyTasks.hidden = true;
    el.historyEnd.hidden = true;
    el.historyScroll.scrollTop = 0;
    el.historyScroll.style.maxHeight = "";
    while (el.historyTasks.firstChild) {
      el.historyTasks.removeChild(el.historyTasks.firstChild);
    }
  }

  function setHistoryEmptyForDay(title, hint) {
    historyState.count = 0;
    setHistoryEmpty(title, hint);
    el.historyCount.textContent = historyTitleText(
      historyState.dateKey,
      historyState.todayKey,
      historyState.total || 0
    );
    updateHistoryNav();
  }

  function setHistoryUnavailable() {
    historyState.historyOk = false;
    setHistoryEmpty(
      "任务历史暂不可用",
      "无法读取该日任务列表，请稍后重试；日期导航仍然可用。"
    );
    el.historyCount.textContent =
      historyDateLabel(historyState.dateKey, historyState.todayKey) +
      " · 共 — 条";
  }

  function showHistoryLoading() {
    historyState.historyOk = false;
    setHistoryEmpty(
      "正在读取该日任务",
      "正在从本机监视器获取该日任务。"
    );
    el.historyCount.textContent =
      historyDateLabel(historyState.dateKey, historyState.todayKey) +
      " · 共 — 条";
  }

  function updateHistoryNav() {
    if (!historyState.dateKey || !historyState.todayKey) return;
    el.historyDate.value = historyState.dateKey;
    el.historyDate.max = historyState.todayKey;
    var nextDisabled = !canGoNext(historyState.dateKey, historyState.todayKey);
    el.historyNext.disabled = nextDisabled;
    el.historyNext.setAttribute("aria-disabled", String(nextDisabled));
    el.historyCount.textContent = historyTitleText(
      historyState.dateKey,
      historyState.todayKey,
      historyState.historyOk ? historyState.total : "—"
    );
  }

  function updateHistoryEndVisibility() {
    if (!el.historyScroll || !el.historyEnd) return;
    if (!historyState.count) {
      el.historyEnd.hidden = true;
      return;
    }
    var sc = el.historyScroll;
    var atBottom =
      sc.scrollHeight - sc.scrollTop - sc.clientHeight <=
      HISTORY_SCROLL_BOTTOM_TOLERANCE;
    if (atBottom) {
      el.historyEndText.textContent = historyEndText(
        historyState.dateKey,
        historyState.todayKey,
        historyState.count
      );
      el.historyPrevShortcut.textContent = historyPrevShortcutText(
        historyState.dateKey,
        historyState.todayKey
      );
      el.historyEnd.hidden = false;
    } else {
      el.historyEnd.hidden = true;
    }
  }

  function historyScrollGap() {
    var gap = "10px";
    if (el.historyTasks && window.getComputedStyle) {
      gap = window.getComputedStyle(el.historyTasks).gap || gap;
    }
    var parsed = parseFloat(gap);
    return Number.isFinite(parsed) ? parsed : 10;
  }

  function updateHistoryScrollMetrics(count) {
    if (!el.historyScroll || !el.historyTasks) return;
    if (!historyNeedsScroll(count)) {
      el.historyScroll.style.maxHeight = "";
    } else {
      var gap = historyScrollGap();
      var measured = function () {
        var items = Array.prototype.slice.call(
          el.historyTasks.children,
          0,
          HISTORY_MAX_VISIBLE
        );
        var sum = items.reduce(function (total, item) {
          return total + item.offsetHeight;
        }, 0);
        return sum + gap * Math.max(0, items.length - 1);
      };
      var height = measured();
      if (!Number.isFinite(height) || height <= 0) {
        height = el.historyScroll.clientHeight;
      }
      el.historyScroll.style.maxHeight =
        Math.max(1, Math.round(height + 1)) + "px";
      // 滚动条出现后行高可能变化，再量一次前 10 条，避免硬编码裁切。
      window.requestAnimationFrame(function () {
        if (!historyNeedsScroll(historyState.count)) return;
        var second = measured();
        if (Number.isFinite(second) && second > 0) {
          el.historyScroll.style.maxHeight =
            Math.max(1, Math.round(second + 1)) + "px";
        }
        updateHistoryEndVisibility();
      });
    }
    updateHistoryEndVisibility();
  }

  function renderHistoryContainer(itemNodes) {
    if (!itemNodes.length) {
      setHistoryEmptyForDay(
        "这一天没有任务",
        "该日期没有已结束的任务，可以查看其他日期。"
      );
      return;
    }
    var preserve = historyState.resetScroll ? 0 : el.historyScroll.scrollTop;
    el.historyEmpty.hidden = true;
    el.historyTasks.hidden = false;
    while (el.historyTasks.firstChild) {
      el.historyTasks.removeChild(el.historyTasks.firstChild);
    }
    itemNodes.forEach(function (node) {
      el.historyTasks.appendChild(node);
    });
    el.historyCount.textContent = historyTitleText(
      historyState.dateKey,
      historyState.todayKey,
      historyState.total
    );
    el.historyScroll.scrollTop = historyState.resetScroll ? 0 : preserve;
    historyState.resetScroll = false;
    updateHistoryNav();
    updateHistoryScrollMetrics(itemNodes.length);
  }

  function makeTag(text, className) {
    var tag = document.createElement("span");
    tag.className = "tag " + className;
    tag.textContent = text;
    return tag;
  }

  function taskDisplayOf(task) {
    if (typeof task.display === "string" && task.display) return task.display;
    if (typeof task.display_task === "string" && task.display_task.trim()) {
      return task.display_task.trim();
    }
    return "任务";
  }

  function taskIdOf(task) {
    return task.run_id || task.task_id || "unknown";
  }

  function taskElementId(runId) {
    return "current-task-" + String(runId || "unknown").replace(/[^a-zA-Z0-9_-]/g, "-");
  }

  function compactTaskLabel(value) {
    var text = String(value || "任务").replace(/\s+/g, " ").trim();
    return text.length > 16 ? text.slice(0, 16) + "…" : text;
  }

  function scrollToCurrentTask(runId) {
    var target = document.getElementById(taskElementId(runId));
    if (!target) return;
    scrollTargetRunId = String(runId || "");
    if (scrollTargetClearTimer !== null) {
      window.clearTimeout(scrollTargetClearTimer);
    }
    target.scrollIntoView({
      behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
      block: "center"
    });
    target.classList.add("is-scroll-target");
    scrollTargetClearTimer = window.setTimeout(function () {
      scrollTargetRunId = null;
      target.classList.remove("is-scroll-target");
      scrollTargetClearTimer = null;
    }, 1300);
  }

  function renderDockTasks(tasks) {
    if (!el.dockTasks || !el.dockTaskCount || !el.dockTaskLinks) return;
    var running = tasks.filter(function (task) { return task.status === "running"; });
    el.dockTasks.hidden = running.length === 0;
    el.dockTaskCount.textContent = "运行中 " + running.length;
    while (el.dockTaskLinks.firstChild) {
      el.dockTaskLinks.removeChild(el.dockTaskLinks.firstChild);
    }
    running.forEach(function (task) {
      var button = document.createElement("button");
      var fullTitle = taskDisplayOf(task);
      button.type = "button";
      button.className = "dock-task-link";
      button.textContent = compactTaskLabel(fullTitle);
      button.title = "跳到任务：" + fullTitle;
      button.setAttribute("aria-label", "跳到正在运行的任务：" + fullTitle);
      button.addEventListener("click", function () {
        scrollToCurrentTask(taskIdOf(task));
      });
      el.dockTaskLinks.appendChild(button);
    });
  }

  /* --------------------------- 统一 v1 渲染 --------------------------- */

  function unifiedMetaLine(task) {
    var line = document.createElement("div");
    line.className = "task-meta";
    var parts = [];
    if (task.model) parts.push("模型 " + task.model);
    if (task.source_id) parts.push("来源 " + task.source_id);
    if (task.account_id) parts.push("账户 " + task.account_id);
    if (task.session_id) parts.push("会话 " + task.session_id);
    line.textContent = parts.join(" · ");
    return line;
  }

  function unifiedTaskHasUsage(task) {
    var usage = task && task.usage;
    if (!usage) return false;
    return (
      Number(usage.input_tokens) > 0 ||
      Number(usage.output_tokens) > 0 ||
      Number(usage.cached_tokens) > 0 ||
      Number(usage.request_count) > 0
    );
  }

  function unifiedTaskMissingEndEvent(task) {
    if (!task) return false;
    if (task.status === "running" || task.status === "queued") return false;
    return task.exit_status === "unknown" || !task.ended_at;
  }

  function makeUsageLine(task) {
    var usage = task.usage;
    if (!usage || !unifiedTaskHasUsage(task)) return null;
    var parts = [];
    if (Number(usage.input_tokens) > 0) parts.push("输入 " + usage.input_tokens + " tokens");
    if (Number(usage.cached_tokens) > 0) parts.push("缓存 " + usage.cached_tokens + " tokens");
    if (Number(usage.output_tokens) > 0) parts.push("输出 " + usage.output_tokens + " tokens");
    if (Number(usage.request_count) > 0) parts.push("请求 " + usage.request_count + " 次");
    var line = document.createElement("div");
    line.className = "task-meta";
    line.textContent = "用量 " + parts.join(" · ");
    return line;
  }

  function unifiedCostLineText(task) {
    var cost = task.cost || null;
    if (!cost) {
      if (task.status === "running" || task.status === "queued") {
        return "进行中，结束后核算";
      }
      if (unifiedTaskHasUsage(task)) {
        return "旧记录缺少核算结果（已保留 Token 用量）";
      }
      if (unifiedTaskMissingEndEvent(task)) {
        return "旧记录缺少结束事件，无法可靠核算";
      }
      return "旧记录缺少余额快照与 Token，无法核算";
    }
    var label = FEE_METHOD_TEXT[cost.method] || "暂不可核算";
    if (cost.amount !== null && cost.amount !== undefined && cost.amount !== "") {
      return (
        label +
        "：" +
        formatAmount(cost.amount, cost.currency) +
        (cost.uncertain ? "（分摊不确定）" : "")
      );
    }
    var reason = UNIFIED_COST_REASON_TEXT[cost.reason] || UNIFIED_COST_UNKNOWN_REASON;
    return label + "（" + reason + "）";
  }

  function makeUnifiedCostLine(task) {
    var line = document.createElement("div");
    line.className = "cost cost-muted";
    var cost = task.cost || null;
    if (
      cost &&
      cost.amount !== null &&
      cost.amount !== undefined &&
      cost.amount !== ""
    ) {
      line.classList.remove("cost-muted");
      if (cost.method !== "unavailable") {
        line.classList.add("cost-settled");
      }
    }
    line.textContent = unifiedCostLineText(task);
    return line;
  }

  function unifiedStatusLine(task) {
    var line = document.createElement("div");
    line.className = "task-status";
    if (task.status === "queued") {
      line.textContent = "排队中";
      return line;
    }
    if (task.status === "running") {
      var running = durationFromIso(task.started_at, null);
      line.textContent = running === null ? "运行中" : "已运行 " + formatDuration(running);
      return line;
    }
    line.textContent =
      "开始 " +
      formatTime(task.started_at) +
      " · 结束 " +
      formatTime(task.ended_at) +
      " · 耗时 " +
      formatDuration(durationFromIso(task.started_at, task.ended_at));
    return line;
  }

  function resultInfo(task) {
    if (task.exit_status === "success" || task.exit_code === 0) {
      return { text: "成功", className: "tag-success" };
    }
    if (task.exit_status === "failure" || (task.exit_code && task.exit_code !== 0)) {
      return {
        text: "失败" + (task.exit_code ? "（退出码 " + task.exit_code + "）" : ""),
        className: "tag-fail"
      };
    }
    if (task.exit_status === "unknown") {
      return { text: "已中断（未收到结束事件）", className: "tag-neutral" };
    }
    if (task.status === "cancelled") {
      return { text: "已取消", className: "tag-neutral" };
    }
    return { text: "已结束", className: "tag-neutral" };
  }

  function appendUsageAndCost(item, task) {
    var usage = makeUsageLine(task);
    if (usage) item.appendChild(usage);
    item.appendChild(makeUnifiedCostLine(task));
  }

  function renderUnifiedCurrent(tasks) {
    renderDockTasks(tasks);
    if (!tasks.length) {
      setCurrentEmpty("没有任务在运行", "当前没有运行中的任务（含 Hermes 与 Codex Worker）。");
      return;
    }
    el.currentEmpty.hidden = true;
    el.currentTasks.hidden = false;
    while (el.currentTasks.firstChild) {
      el.currentTasks.removeChild(el.currentTasks.firstChild);
    }

    tasks.forEach(function (task) {
      var item = document.createElement("li");
      item.className = "task-item" + (task.status === "queued" ? " queued" : "");
      item.id = taskElementId(taskIdOf(task));
      item.tabIndex = -1;
      if (scrollTargetRunId === String(taskIdOf(task))) {
        item.classList.add("is-scroll-target");
      }

      var top = document.createElement("div");
      top.className = "task-item-top";
      var title = document.createElement("span");
      title.className = "task-title";
      title.textContent = taskDisplayOf(task);
      title.title = taskDisplayOf(task);
      top.appendChild(title);
      top.appendChild(
        task.status === "queued"
          ? makeTag("排队中", "tag-queued")
          : makeTag("运行中", "tag-running")
      );
      item.appendChild(top);
      item.appendChild(unifiedStatusLine(task));
      item.appendChild(unifiedMetaLine(task));
      appendUsageAndCost(item, task);
      el.currentTasks.appendChild(item);
    });
  }

  function buildUnifiedHistoryItem(task) {
    var item = document.createElement("li");
    item.className = "history-item";
    var top = document.createElement("div");
    top.className = "history-item-top";
    var title = document.createElement("span");
    title.className = "task-title";
    title.textContent = taskDisplayOf(task);
    title.title = taskDisplayOf(task);
    top.appendChild(title);
    top.appendChild(makeTag(resultInfo(task).text, resultInfo(task).className));
    item.appendChild(top);
    item.appendChild(unifiedStatusLine(task));
    item.appendChild(unifiedMetaLine(task));
    appendUsageAndCost(item, task);
    return item;
  }

  function renderUnifiedHistory(tasks) {
    var ended = tasks.filter(function (task) {
      return task.status === "ended" || task.status === "cancelled";
    });
    historyState.count = ended.length;
    historyState.historyOk = true;
    renderHistoryContainer(ended.map(buildUnifiedHistoryItem));
  }

  function currentTasksOf(data) {
    if (!data || data.ok !== true || !Array.isArray(data.tasks)) {
      throw new Error("unified tasks bad payload");
    }
    return data.tasks.filter(function (task) {
      return task.status === "running" || task.status === "queued";
    });
  }

  function renderUnifiedStatus(status) {
    if (!status || status.ok !== true) {
      v1.statusOk = false;
      el.activeSummary.textContent = "统一状态暂不可读取";
      el.retentionCard.hidden = true;
      el.retentionChip.hidden = true;
      return;
    }
    v1.statusOk = true;
    var latest = status.latest_active;
    var text;
    if (latest && (latest.status === "running" || latest.status === "queued")) {
      text = "最近活跃：" + taskDisplayOf(latest);
      if (Number(status.other_active_count) > 0) {
        text += " · 另有 " + status.other_active_count + " 个任务";
      }
    } else {
      text = "当前无活跃任务";
    }
    el.activeSummary.textContent = text;

    var counts = status.counts || {};
    var retentionText =
      "保留 " +
      (status.retention_days || "—") +
      " 天 · 容量上限 " +
      formatMB(status.size_limit_bytes) +
      " · 当前 " +
      formatMB(status.database_size_bytes) +
      " · 任务 " +
      (counts.tasks || 0) +
      " · 请求 " +
      (counts.requests || 0);
    el.retentionLine.textContent = retentionText;
    el.retentionNote.textContent = "统一 SQLite · 仅本机";
    el.retentionCard.hidden = false;
    el.retentionChip.hidden = false;
    el.retentionChipValue.textContent = (status.retention_days || "—") + " 天";
    v1.alerts = Array.isArray(status.low_balance_alerts)
      ? status.low_balance_alerts
      : [];
  }

  function alertFor(accountId, currency, alerts) {
    if (!Array.isArray(alerts)) return null;
    var match = null;
    alerts.forEach(function (alert) {
      if (!alert || alert.account_id !== accountId) return;
      if (alert.currency && alert.currency !== currency) return;
      match = alert;
    });
    return match;
  }

  function renderUnifiedAccounts(accounts, alerts) {
    if (!el.accountList) return;
    while (el.accountList.firstChild) {
      el.accountList.removeChild(el.accountList.firstChild);
    }
    if (!accounts.length) {
      el.accountList.hidden = true;
      return;
    }
    el.accountList.hidden = false;
    accounts.forEach(function (account) {
      var item = document.createElement("div");
      item.className = "account-item" + (account.enabled === false ? " disabled" : "");

      var head = document.createElement("div");
      head.className = "account-item-head";
      var name = document.createElement("span");
      name.className = "account-name";
      name.textContent = account.display_name || account.account_id || "账户";
      head.appendChild(name);
      var idSpan = document.createElement("span");
      idSpan.className = "account-id";
      idSpan.textContent = account.account_id || "";
      head.appendChild(idSpan);
      if (account.enabled === false) {
        head.appendChild(makeTag("已停用", "tag-neutral"));
      }
      item.appendChild(head);

      var snapshot = account.last_snapshot;
      if (snapshot && snapshot.ok === true &&
          Array.isArray(snapshot.entries) && snapshot.entries.length) {
        snapshot.entries.forEach(function (entry) {
          var row = document.createElement("div");
          row.className = "account-row";
          var amount = document.createElement("strong");
          amount.className = "account-amount";
          amount.textContent = formatAmount(entry.total_balance, entry.currency);
          row.appendChild(amount);
          var meta = document.createElement("span");
          meta.className = "account-row-meta";
          var stale = snapshot.stale === true;
          meta.textContent =
            (entry.currency || "—") +
            " · 更新于 " +
            formatTime(snapshot.fetched_at) +
            (stale ? " · 最近一次读取失败" : "");
          row.appendChild(meta);
          if (alertFor(account.account_id, entry.currency, alerts)) {
            row.appendChild(makeTag("低余额", "tag-fail"));
          }
          item.appendChild(row);
        });
      } else if (snapshot) {
        var failRow = document.createElement("div");
        failRow.className = "account-row account-row-error";
        failRow.textContent =
          "余额暂不可用" +
          (snapshot.failure_reason ? "（" + snapshot.failure_reason + "）" : "");
        item.appendChild(failRow);
      } else {
        var emptyRow = document.createElement("div");
        emptyRow.className = "account-row account-row-muted";
        emptyRow.textContent = "尚未读取余额";
        item.appendChild(emptyRow);
      }
      // 刻意不渲染 keychain_service / keychain_account。
      el.accountList.appendChild(item);
    });
  }

  function prettyPoolMembers(ids) {
    var labels = {
      "codex-deepseek": "Codex",
      "hermes-deepseek": "Hermes"
    };
    return (Array.isArray(ids) ? ids : [])
      .map(function (id) {
        return labels[id] || id;
      })
      .join(" / ");
  }

  function renderBalanceCards(accounts, pools, alerts) {
    if (pools && pools.length) {
      renderPoolCards(pools);
      return;
    }
    renderUnifiedAccounts(accounts, alerts);
  }

  function renderPoolCards(pools) {
    if (!el.accountList) return;
    while (el.accountList.firstChild) {
      el.accountList.removeChild(el.accountList.firstChild);
    }
    if (!pools.length) {
      el.accountList.hidden = true;
      return;
    }
    el.accountList.hidden = false;
    pools.forEach(function (pool) {
      var item = document.createElement("div");
      item.className = "account-item";

      var head = document.createElement("div");
      head.className = "account-item-head";
      var name = document.createElement("span");
      name.className = "account-name";
      name.textContent = pool.display_name || pool.pool_id || "共享余额";
      head.appendChild(name);
      var idSpan = document.createElement("span");
      idSpan.className = "account-id";
      idSpan.textContent = pool.pool_id || "";
      head.appendChild(idSpan);
      item.appendChild(head);

      if (pool.account_ids && pool.account_ids.length) {
        var members = document.createElement("div");
        members.className = "account-row-meta";
        members.textContent = "包含 " + prettyPoolMembers(pool.account_ids);
        item.appendChild(members);
      }

      var snapshot = pool.last_snapshot;
      if (
        snapshot &&
        snapshot.ok === true &&
        Array.isArray(snapshot.entries) &&
        snapshot.entries.length
      ) {
        snapshot.entries.forEach(function (entry) {
          var row = document.createElement("div");
          row.className = "account-row";
          var amount = document.createElement("strong");
          amount.className = "account-amount";
          amount.textContent = formatAmount(entry.total_balance, entry.currency);
          row.appendChild(amount);
          var meta = document.createElement("span");
          meta.className = "account-row-meta";
          var stale = snapshot.stale === true;
          meta.textContent =
            (entry.currency || "—") +
            " · 更新于 " +
            formatTime(snapshot.fetched_at) +
            (stale ? " · 最近一次读取失败" : "");
          row.appendChild(meta);
          if (pool.low === true) {
            row.appendChild(makeTag("低余额", "tag-fail"));
          }
          item.appendChild(row);
        });
      } else if (snapshot) {
        var failRow = document.createElement("div");
        failRow.className = "account-row account-row-error";
        failRow.textContent =
          "余额暂不可用" +
          (snapshot.failure_reason ? "（" + snapshot.failure_reason + "）" : "");
        item.appendChild(failRow);
      } else {
        var emptyRow = document.createElement("div");
        emptyRow.className = "account-row account-row-muted";
        emptyRow.textContent = "尚未读取余额";
        item.appendChild(emptyRow);
      }
      el.accountList.appendChild(item);
    });
  }

  function populateSelect(select, items, idKey, labelKey, selected, allLabel) {
    var previous = selected || "";
    while (select.firstChild) {
      select.removeChild(select.firstChild);
    }
    var all = document.createElement("option");
    all.value = "";
    all.textContent = allLabel;
    select.appendChild(all);
    items.forEach(function (item) {
      var id = item[idKey];
      if (!id) return;
      var option = document.createElement("option");
      option.value = String(id);
      var label = item[labelKey];
      option.textContent =
        label && String(label) !== String(id)
          ? String(label) + "（" + id + "）"
          : String(id);
      select.appendChild(option);
    });
    select.value = previous;
  }

  function renderUnifiedSources(data) {
    var sources =
      data && data.ok === true && Array.isArray(data.sources) ? data.sources : [];
    v1.sources = sources;
    v1.sourcesOk = true;
    populateSelect(
      el.filterSource,
      sources,
      "source_id",
      "source_id",
      v1.sourceFilter,
      "全部来源"
    );
    v1.sourceFilter = el.filterSource.value;
    el.filterBar.hidden = sources.length === 0 && v1.accounts.length === 0;
  }

  function renderAccountsFilter(accounts) {
    populateSelect(
      el.filterAccount,
      accounts,
      "account_id",
      "display_name",
      v1.accountFilter,
      "全部账户"
    );
    v1.accountFilter = el.filterAccount.value;
    if (el.filterBar) {
      el.filterBar.hidden = accounts.length === 0 && v1.sources.length === 0;
    }
  }

  function hideLegacyBalanceUI() {
    el.balanceValue.hidden = true;
    el.balanceDetail.hidden = true;
    el.balanceTime.hidden = true;
    if (el.accountList) el.accountList.hidden = false;
  }

  function showLegacyBalanceUI() {
    el.balanceValue.hidden = false;
    el.balanceDetail.hidden = false;
    el.balanceTime.hidden = false;
    if (el.accountList) el.accountList.hidden = true;
  }

  /* --------------------------- 旧 API 渲染/回退 --------------------------- */

  function formatSourceTitle(task) {
    var title = typeof task.thread_title === "string" ? task.thread_title.trim() : "";
    if (!title || /<codex_delegation>|[\r\n]/.test(title) || title.length > 140) {
      var id = typeof task.thread_id === "string" ? task.thread_id.trim() : "";
      return id ? "未命名对话（" + id.slice(0, 8) + "…）" : "未命名对话";
    }
    return title;
  }

  function makeSourceLine(task) {
    var line = document.createElement("div");
    line.className = "task-source";
    line.appendChild(document.createTextNode("来源对话："));
    var title = document.createElement("span");
    title.className = "source-title";
    title.textContent = formatSourceTitle(task);
    line.appendChild(title);
    return line;
  }

  function makeMetaLine(task) {
    var line = document.createElement("div");
    line.className = "task-meta";
    var parts = [];
    if (task.model) parts.push("模型 " + task.model);
    if (task.reasoning) parts.push("推理 " + task.reasoning);
    if (task.project_key) parts.push("项目 " + task.project_key);
    line.textContent = parts.join(" · ");
    return line;
  }

  function makeCostLine(task) {
    var line = document.createElement("div");
    line.className = "cost";
    if (task.cost_status === "settled") {
      line.classList.add("cost-settled");
      line.textContent =
        "余额差额估算：" +
        formatAmount(task.estimated_consumption, task.cost_currency) +
        "（按运行时长分摊）";
    } else if (task.cost_status === "waiting_group") {
      line.classList.add("cost-muted");
      line.textContent = "等待并发组结算";
    } else if (task.cost_status === "unavailable") {
      line.classList.add("cost-muted");
      var reason = COST_REASON_TEXT[task.cost_reason];
      line.textContent = "暂不可核算" + (reason ? "（" + reason + "）" : "");
    } else {
      line.classList.add("cost-muted");
      line.textContent = "未开始，不计入费用";
    }
    return line;
  }

  function renderCurrent(tasks) {
    renderDockTasks(tasks);
    if (!tasks.length) {
      setCurrentEmpty("没有任务在运行", "当前没有运行中的 DeepSeek Worker 任务。");
      return;
    }
    el.currentEmpty.hidden = true;
    el.currentTasks.hidden = false;
    while (el.currentTasks.firstChild) {
      el.currentTasks.removeChild(el.currentTasks.firstChild);
    }

    tasks.forEach(function (task) {
      var item = document.createElement("li");
      item.className = "task-item" + (task.status === "queued" ? " queued" : "");
      item.id = taskElementId(taskIdOf(task));
      item.tabIndex = -1;
      if (scrollTargetRunId === String(taskIdOf(task))) {
        item.classList.add("is-scroll-target");
      }

      var top = document.createElement("div");
      top.className = "task-item-top";
      var title = document.createElement("span");
      title.className = "task-title";
      title.textContent = taskDisplayOf(task);
      title.title = taskDisplayOf(task);
      top.appendChild(title);
      top.appendChild(
        task.status === "queued"
          ? makeTag("排队中", "tag-queued")
          : makeTag("运行中", "tag-running")
      );
      item.appendChild(top);

      var statusLine = document.createElement("div");
      statusLine.className = "task-status";
      if (task.status === "queued") {
        var reason = QUEUE_REASON_TEXT[task.queue_reason] || "等待分配";
        statusLine.textContent =
          reason + " · 队列第 " + (task.queue_position || "—") + " 位";
      } else {
        statusLine.textContent = "已运行 " + formatDuration(task.elapsed_seconds);
        if (task.slot_released && task.slot_note) {
          statusLine.textContent += " · 进程已消失，等待结束事件";
        }
      }
      item.appendChild(statusLine);
      item.appendChild(makeSourceLine(task));
      item.appendChild(makeMetaLine(task));
      item.appendChild(makeCostLine(task));
      el.currentTasks.appendChild(item);
    });
  }

  function buildLegacyHistoryItem(task) {
    var item = document.createElement("li");
    item.className = "history-item";
    var top = document.createElement("div");
    top.className = "history-item-top";
    var title = document.createElement("span");
    title.className = "task-title";
    title.textContent = taskDisplayOf(task);
    title.title = taskDisplayOf(task);
    top.appendChild(title);
    var info = resultInfo(task);
    top.appendChild(makeTag(info.text, info.className));
    item.appendChild(top);
    item.appendChild(makeSourceLine(task));
    item.appendChild(makeMetaLine(task));
    var timeLine = document.createElement("div");
    timeLine.className = "task-status";
    timeLine.textContent =
      "开始 " +
      formatTime(task.started_at) +
      " · 结束 " +
      formatTime(task.ended_at) +
      " · 耗时 " +
      formatDuration(task.elapsed_seconds);
    item.appendChild(timeLine);
    item.appendChild(makeCostLine(task));
    return item;
  }

  function renderLegacyHistory(tasks) {
    historyState.count = tasks.length;
    historyState.total = tasks.length;
    historyState.historyOk = true;
    renderHistoryContainer(tasks.map(buildLegacyHistoryItem));
  }

  function renderLegacyTasks(data) {
    if (!data || data.ok !== true) throw new Error("legacy tasks unavailable");
    renderCurrent(Array.isArray(data.current) ? data.current : []);
    var allHistory = Array.isArray(data.history) ? data.history : [];
    var filtered = filterHistoryByLocalDay(
      allHistory,
      historyState.dateKey,
      new Date().getTimezoneOffset()
    );
    renderLegacyHistory(filtered);
  }

  /* --------------------------- 数据加载 --------------------------- */

  function loadWorkerStatus() {
    fetch("/api/worker-status", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("status unavailable");
        return response.json();
      })
      .then(setWorkerStatus)
      .catch(function () {
        setWorkerStatus(null);
      });
  }

  function loadUnifiedStatus() {
    fetch("/api/v1/status", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("unified status unavailable");
        return response.json();
      })
      .then(renderUnifiedStatus)
      .catch(function () {
        renderUnifiedStatus(null);
      });
  }

  function loadUnifiedTasks() {
    var params = [];
    params.push("limit=300");
    if (v1.sourceFilter) {
      params.push("source_id=" + encodeURIComponent(v1.sourceFilter));
    }
    if (v1.accountFilter) {
      params.push("account_id=" + encodeURIComponent(v1.accountFilter));
    }
    var url = "/api/v1/tasks" + (params.length ? "?" + params.join("&") : "");
    fetch(url, { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("unified tasks unavailable");
        return response.json();
      })
      .then(function (data) {
        v1.tasksOk = true;
        var current = currentTasksOf(data);
        renderUnifiedCurrent(current);
        if (el.filterNote) {
          el.filterNote.textContent = "当前 " + current.length + " 条";
        }
      })
      .catch(function () {
        v1.tasksOk = false;
        loadLegacyTasks();
      });
  }

  function loadUnifiedHistory() {
    if (!historyState.dateKey || !historyState.todayKey) return;
    var seq = ++historyState.requestSeq;
    var dateKey = historyState.dateKey;
    var sourceFilter = v1.sourceFilter || "";
    var accountFilter = v1.accountFilter || "";
    var selectedDate = parseDateKey(dateKey);
    var tzOffset = selectedDate
      ? selectedDate.getTimezoneOffset()
      : new Date().getTimezoneOffset();
    var collected = [];
    var total = null;

    function loadPage(offset, page) {
      var params = [
        "limit=" + HISTORY_PAGE_SIZE,
        "offset=" + offset,
        "date=" + encodeURIComponent(dateKey),
        "tz_offset=" + encodeURIComponent(String(tzOffset)),
        "status=ended,cancelled"
      ];
      if (sourceFilter) {
        params.push("source_id=" + encodeURIComponent(sourceFilter));
      }
      if (accountFilter) {
        params.push("account_id=" + encodeURIComponent(accountFilter));
      }
      fetch("/api/v1/tasks?" + params.join("&"), { cache: "no-store" })
        .then(function (response) {
          if (!response.ok) throw new Error("unified history unavailable");
          return response.json();
        })
        .then(function (data) {
          if (seq !== historyState.requestSeq) return;
          if (!data || data.ok !== true || !Array.isArray(data.tasks)) {
            throw new Error("unified history bad payload");
          }
          collected = collected.concat(data.tasks);
          total = Number(data.total);
          var hasMore = data.has_more === true;
          if (
            hasMore &&
            offset + data.tasks.length < total &&
            collected.length < HISTORY_MAX_ROWS &&
            page < HISTORY_MAX_PAGES
          ) {
            loadPage(offset + data.tasks.length, page + 1);
            return;
          }
          if (seq !== historyState.requestSeq) return;
          historyState.total = Number.isFinite(total) ? total : collected.length;
          historyState.historyOk = true;
          renderUnifiedHistory(collected);
        })
        .catch(function () {
          if (seq !== historyState.requestSeq) return;
          setHistoryUnavailable();
        });
    }

    loadPage(0, 0);
  }

  function loadLegacyTasks() {
    fetch("/api/tasks", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("legacy tasks unavailable");
        return response.json();
      })
      .then(renderLegacyTasks)
      .catch(function () {
        setCurrentEmpty(
          "暂时无法读取任务状态",
          "无法连接本机监视器 API，请稍后重试。"
        );
        setHistoryUnavailable();
      });
  }

  function loadLegacyBalance() {
    if (el.refreshBtn.disabled) return;
    setBalanceLoading(true);
    hideBalanceError();
    showLegacyBalanceUI();

    fetch("/api/balance", { cache: "no-store" })
      .then(function (response) {
        return response.json().then(function (data) {
          return { ok: response.ok, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok || !result.data || result.data.is_available !== true) {
          throw new Error("unavailable");
        }
        var balances = Array.isArray(result.data.balances)
          ? result.data.balances.filter(function (item) {
              return item && typeof item === "object";
            })
          : [];
        var entry =
          balances.find(function (item) {
            return item.currency === "CNY";
          }) || balances[0];
        if (!entry) throw new Error("unavailable");

        el.balanceValue.textContent = formatAmount(entry.total_balance, entry.currency);
        if (el.dockBalanceValue) {
          el.dockBalanceValue.textContent = formatAmount(entry.total_balance, entry.currency);
        }
        var parts = [];
        if (entry.granted_balance !== "" && entry.granted_balance != null) {
          parts.push("赠送 " + formatAmount(entry.granted_balance, entry.currency));
        }
        if (entry.topped_up_balance !== "" && entry.topped_up_balance != null) {
          parts.push("充值 " + formatAmount(entry.topped_up_balance, entry.currency));
        }
        el.balanceDetail.textContent = parts.join(" · ");
        el.balanceTime.textContent = "最近读取 " + formatTime(result.data.fetched_at);
      })
      .catch(function () {
        el.balanceValue.textContent = "—";
        if (el.dockBalanceValue) el.dockBalanceValue.textContent = "暂不可读取";
        el.balanceDetail.textContent = "";
        el.balanceTime.textContent = "读取失败";
        showBalanceError();
      })
      .then(function () {
        setBalanceLoading(false);
      });
  }

  function loadUnifiedAccounts() {
    fetch("/api/v1/accounts", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("unified accounts unavailable");
        return response.json();
      })
      .then(function (data) {
        v1.accountsOk = true;
        v1.accounts = Array.isArray(data.accounts) ? data.accounts : [];
        v1.pools = Array.isArray(data.balance_pools) ? data.balance_pools : [];
        v1.alerts = Array.isArray(data.low_balance_alerts)
          ? data.low_balance_alerts
          : v1.alerts;
        renderBalanceCards(v1.accounts, v1.pools, v1.alerts);
        renderAccountsFilter(v1.accounts);
        hideLegacyBalanceUI();
        hideBalanceError();
        if (el.dockBalanceValue) {
          var first = v1.pools.length ? v1.pools[0] : v1.accounts[0];
          var snapshot = first && first.last_snapshot;
          var entry =
            snapshot && Array.isArray(snapshot.entries) ? snapshot.entries[0] : null;
          el.dockBalanceValue.textContent = entry
            ? formatAmount(entry.total_balance, entry.currency)
            : "暂不可读取";
        }
      })
      .catch(function () {
        v1.accountsOk = false;
        loadLegacyBalance();
      });
  }

  function loadUnifiedSources() {
    fetch("/api/v1/sources", { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("unified sources unavailable");
        return response.json();
      })
      .then(renderUnifiedSources)
      .catch(function () {
        v1.sourcesOk = false;
        el.filterBar.hidden = true;
      });
  }

  function onFilterChange() {
    v1.sourceFilter = el.filterSource.value;
    v1.accountFilter = el.filterAccount.value;
    historyState.historyOk = false;
    historyState.resetScroll = true;
    showHistoryLoading();
    loadUnifiedTasks();
    loadUnifiedHistory();
  }

  function applyHistoryDateChange(change) {
    if (!change || change.dateKey === historyState.dateKey) return;
    historyState.dateKey = change.dateKey;
    if (change.resetScroll) historyState.resetScroll = true;
    historyState.historyOk = false;
    el.historyEnd.hidden = true;
    showHistoryLoading();
    updateHistoryNav();
    loadUnifiedHistory();
  }

  function initHistoryDateControls() {
    historyState.todayKey = localDateKey(new Date());
    historyState.dateKey = historyState.todayKey;
    historyState.resetScroll = true;
    el.historyDate.value = historyState.todayKey;
    el.historyDate.max = historyState.todayKey;
    el.historyPrev.addEventListener("click", function () {
      applyHistoryDateChange(
        historyNavigate(historyState.dateKey, -1, historyState.todayKey)
      );
    });
    el.historyNext.addEventListener("click", function () {
      applyHistoryDateChange(
        historyNavigate(historyState.dateKey, 1, historyState.todayKey)
      );
    });
    el.historyToday.addEventListener("click", function () {
      applyHistoryDateChange({
        dateKey: historyState.todayKey,
        resetScroll: true
      });
    });
    el.historyYesterday.addEventListener("click", function () {
      applyHistoryDateChange({
        dateKey: addDaysKey(historyState.todayKey, -1),
        resetScroll: true
      });
    });
    el.historyDate.addEventListener("change", function () {
      var key = el.historyDate.value;
      if (!isValidDateKey(key)) return;
      if (key > historyState.todayKey) {
        key = historyState.todayKey;
        el.historyDate.value = key;
      }
      applyHistoryDateChange({ dateKey: key, resetScroll: true });
    });
    el.historyPrevShortcut.addEventListener("click", function () {
      applyHistoryDateChange(
        historyNavigate(historyState.dateKey, -1, historyState.todayKey)
      );
    });
    el.historyScroll.addEventListener("scroll", updateHistoryEndVisibility, {
      passive: true
    });
    window.addEventListener("resize", function () {
      updateHistoryScrollMetrics(historyState.count);
    });
    updateHistoryNav();
  }

  function refreshV1Accounts() {
    var jobs;
    if (v1.pools.length) {
      jobs = v1.pools.map(function (pool) {
        if (!pool.pool_id) return Promise.resolve(null);
        return fetch(
          "/api/v1/balance-pools/" + encodeURIComponent(pool.pool_id) + "/refresh",
          {
            method: "POST",
            cache: "no-store",
            headers: { "Content-Type": "application/json" },
            body: "{}"
          }
        ).catch(function () {
          return null;
        });
      });
    } else {
      var ids = v1.accounts.map(function (account) {
        return account.account_id;
      });
      jobs = ids.map(function (id) {
        if (!id) return Promise.resolve(null);
        return fetch(
          "/api/v1/accounts/" + encodeURIComponent(id) + "/refresh",
          {
            method: "POST",
            cache: "no-store",
            headers: { "Content-Type": "application/json" },
            body: "{}"
          }
        ).catch(function () {
          return null;
        });
      });
    }
    return Promise.all(jobs);
  }

  function onRefreshBalance() {
    if (el.refreshBtn.disabled) return;
    if (v1.accountsOk && v1.accounts.length) {
      setBalanceLoading(true);
      refreshV1Accounts()
        .then(function () {
          return loadUnifiedAccounts();
        })
        .then(function () {
          setBalanceLoading(false);
        })
        .catch(function () {
          setBalanceLoading(false);
          loadLegacyBalance();
        });
      return;
    }
    loadLegacyBalance();
  }

  function makePresenceToken() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID().replace(/-/g, "");
    }
    var bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    return Array.prototype.map
      .call(bytes, function (value) {
        return value.toString(16).padStart(2, "0");
      })
      .join("");
  }

  function postPresence(path, token, keepalive) {
    return fetch(path, {
      method: "POST",
      cache: "no-store",
      keepalive: keepalive === true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: token }),
    }).catch(function () {
      // Presence is advisory. A missed beat only permits a later double-click
      // to reopen the local page; it never changes Worker state.
    });
  }

  function installPresenceHeartbeat() {
    var token = makePresenceToken();
    var heartbeat = function () {
      postPresence("/api/monitor-presence/heartbeat", token, false);
    };
    heartbeat();
    window.setInterval(heartbeat, 15000);
    window.addEventListener("pagehide", function () {
      postPresence("/api/monitor-presence/close", token, true);
    });
  }

  function onDockBalanceClick() {
    // 窄窗口/滚动时余额只显示在顶部横栏徽章上：点击当场刷新，不跳转页面。
    if (el.refreshBtn.disabled) return; // 已有刷新请求进行中
    if (el.dockBalanceValue) el.dockBalanceValue.textContent = "读取中…";
    onRefreshBalance();
  }

  function onDockWorkerClick() {
    // 点击 Worker 徽章：平滑回到最上面的横栏（Worker 状态区）。
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function init() {
    el.refreshBtn.addEventListener("click", onRefreshBalance);
    if (el.dockBalanceChip) el.dockBalanceChip.addEventListener("click", onDockBalanceClick);
    if (el.dockWorkerChip) el.dockWorkerChip.addEventListener("click", onDockWorkerClick);
    el.filterSource.addEventListener("change", onFilterChange);
    el.filterAccount.addEventListener("change", onFilterChange);
    initHistoryDateControls();
    updateScrollMotion();
    window.addEventListener("scroll", updateScrollMotion, { passive: true });
    window.addEventListener("resize", updateScrollMotion);

    loadWorkerStatus();
    loadUnifiedStatus();
    loadUnifiedTasks();
    loadUnifiedHistory();
    loadUnifiedAccounts();
    loadUnifiedSources();
    installPresenceHeartbeat();
    window.setInterval(loadWorkerStatus, POLL_MS);
    window.setInterval(loadUnifiedStatus, POLL_MS);
    window.setInterval(loadUnifiedTasks, POLL_MS);
    window.setInterval(loadUnifiedHistory, POLL_MS);
    window.setInterval(loadUnifiedAccounts, POLL_MS * 5);
    window.setInterval(loadUnifiedSources, POLL_MS * 5);
  }

  // --------------------------- 纯前端自检 ---------------------------
  // 不依赖 DOM，可执行：node app.js
  function runFrontendSelfCheck() {
    var failures = [];
    function check(name, actual, expected) {
      if (actual !== expected) {
        failures.push(
          name + "：期望 \"" + expected + "\"，实际 \"" + actual + "\""
        );
      }
    }

    check(
      "旧记录有用量",
      unifiedCostLineText({
        status: "ended",
        usage: { input_tokens: 12, output_tokens: 8, request_count: 1 }
      }),
      "旧记录缺少核算结果（已保留 Token 用量）"
    );
    check(
      "旧记录缺结束事件",
      unifiedCostLineText({ status: "ended" }),
      "旧记录缺少结束事件，无法可靠核算"
    );
    check(
      "旧记录中断无结束事件",
      unifiedCostLineText({ status: "ended", exit_status: "unknown" }),
      "旧记录缺少结束事件，无法可靠核算"
    );
    check(
      "旧记录无快照无 Token",
      unifiedCostLineText({ status: "ended", ended_at: "2026-08-07T01:05:00Z" }),
      "旧记录缺少余额快照与 Token，无法核算"
    );
    check(
      "余额差异常",
      unifiedCostLineText({
        status: "ended",
        cost: { method: "unavailable", amount: null, reason: "recharge_or_negative_delta" }
      }),
      "暂不可核算（余额差异常，可能中途充值或存在并发变化，无法可靠核算金额）"
    );
    check(
      "未知 reason 安全回退",
      unifiedCostLineText({
        status: "ended",
        cost: { method: "unavailable", amount: null, reason: "internal:refresh_error:RuntimeError" }
      }),
      "暂不可核算（核算信息暂不完整）"
    );
    check(
      "进行中保持原文案",
      unifiedCostLineText({
        status: "running",
        usage: { input_tokens: 1 }
      }),
      "进行中，结束后核算"
    );
    check("今天标签", historyDateLabel("2026-08-08", "2026-08-08"), "今天");
    check("昨天标签", historyDateLabel("2026-08-07", "2026-08-08"), "昨天");
    check("具体日期标签", historyDateLabel("2026-08-06", "2026-08-08"), "8月6日");
    check(
      "跨年日期标签",
      historyDateLabel("2025-12-30", "2026-01-01"),
      "2025年12月30日"
    );
    check(
      "标题计数文案",
      historyTitleText("2026-08-08", "2026-08-08", 12),
      "今天 · 共 12 条"
    );
    check(
      "前一天切换",
      historyNavigate("2026-08-08", -1, "2026-08-08").dateKey,
      "2026-08-07"
    );
    check(
      "非今天可回后一天",
      historyNavigate("2026-08-07", 1, "2026-08-08").dateKey,
      "2026-08-08"
    );
    check(
      "后一天不超过今天",
      historyNavigate("2026-08-08", 1, "2026-08-08").dateKey,
      "2026-08-08"
    );
    check("今天禁用后一天", canGoNext("2026-08-08", "2026-08-08"), false);
    check("昨天可回后一天", canGoNext("2026-08-07", "2026-08-08"), true);
    check("10条不强制滚动", historyNeedsScroll(10), false);
    check("11条启用框内滚动", historyNeedsScroll(11), true);
    check(
      "切换日期要求重置滚动",
      historyNavigate("2026-08-08", -1, "2026-08-08").resetScroll,
      true
    );
    check("同日后一天不重置", historyNavigate("2026-08-08", 1, "2026-08-08").resetScroll, false);
    check(
      "框底结束文案",
      historyEndText("2026-08-08", "2026-08-08", 12),
      "今天的 12 条任务已全部显示"
    );
    check(
      "查看前一天按钮文案",
      historyPrevShortcutText("2026-08-08", "2026-08-08"),
      "查看前一天：8月7日"
    );
    check(
      "本地日区间换算（北京）",
      (function () {
        var range = localDayRangeFromKey("2026-08-08", -480);
        return (
          range[0] === Date.UTC(2026, 7, 7, 16) &&
          range[1] === Date.UTC(2026, 7, 8, 16)
        );
      })(),
      true
    );
    check(
      "旧任务时间字段回退",
      taskDayTimestampMs({ started_at: "2026-08-08T02:00:00Z" }),
      Date.parse("2026-08-08T02:00:00Z")
    );
    check(
      "回退过滤不混日",
      filterHistoryByLocalDay(
        [
          {
            status: "ended",
            ended_at: "2026-08-07T15:59:00Z",
            run_id: "outside"
          },
          {
            status: "ended",
            ended_at: "2026-08-07T16:00:00Z",
            run_id: "inside"
          }
        ],
        "2026-08-08",
        -480
      ).length,
      1
    );

    if (failures.length) {
      console.error("app.js 前端自检失败：");
      failures.forEach(function (line) {
        console.error("- " + line);
      });
      if (typeof process !== "undefined" && process.exitCode !== undefined) {
        process.exitCode = 1;
      }
      return false;
    }
    console.log(
      "app.js 前端自检通过：日期导航、10条阈值、滚动重置与结束文案均符合预期。"
    );
    return true;
  }

  if (typeof document !== "undefined") {
    document.addEventListener("DOMContentLoaded", init);
  } else if (typeof module !== "undefined" && module.exports) {
    runFrontendSelfCheck();
  }
})();

// 矩阵雨字符动态闪烁（纯装饰，独立于监控逻辑）：
// 保持每列 <br> 结构，周期性把字符随机重采样为 0/1；
// 绿光/扫描线/下落动画等 CSS 效果完全不变。
(function () {
  if (typeof document === "undefined") return;
  var columns = document.querySelectorAll(".worker-matrix-column");
  if (!columns.length) return;
  var bits = ["0", "1"];
  var perColumn = 4;
  var tickMs = 160;
  setInterval(function () {
    for (var i = 0; i < columns.length; i++) {
      var parts = [];
      for (var j = 0; j < perColumn; j++) {
        parts.push(bits[(Math.random() * bits.length) | 0]);
      }
      columns[i].innerHTML = parts.join("<br>");
    }
  }, tickMs);
})();
