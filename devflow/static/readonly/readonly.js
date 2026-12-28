/* Read-only static dashboard renderer. Zero network calls, zero write actions. */
(function (root) {
  "use strict";

  const STALE_THRESHOLD_MS = 15 * 60 * 1000;
  const BEIJING_OFFSET_MS = 8 * 60 * 60 * 1000;

  const STATUS_META = {
    QUEUED: ["排队中", "idle"],
    PLANNING: ["规划中", "run"],
    DEVELOPING: ["开发中", "run"],
    AUDITING: ["审计中", "run"],
    RELEASING: ["发布中", "run"],
    AWAITING_GO: ["等待确认", "signal"],
    AWAITING_RELEASE: ["待发布确认", "signal"],
    NEEDS_USER: ["需要处理", "signal"],
    DONE: ["已完成", "ok"],
    FAILED: ["失败", "danger"],
    RELEASE_FAILED: ["发布失败·可重试", "danger"],
    CANCELLED: ["已取消", "idle"],
  };

  const ACTIVE_STATUSES = new Set(["QUEUED", "PLANNING", "DEVELOPING", "AUDITING", "RELEASING"]);
  const AWAITING_STATUSES = new Set(["AWAITING_GO", "AWAITING_RELEASE"]);
  const TERMINAL_STATUSES = new Set(["DONE", "FAILED", "RELEASE_FAILED", "CANCELLED"]);

  const TIER_SOURCE_LABELS = {
    manual_tag: "手动指定",
    manual_preset: "预设指定",
    manual_command: "手动改档",
    rule: "关键词规则",
    model: "模型分诊",
    default: "未开分诊·默认",
    fallback: "分诊失败·兜底",
    auto_escalation: "自动升档",
  };

  function tierSourceLabel(source) {
    const key = String(source || "").trim();
    if (!key) return "";
    return Object.prototype.hasOwnProperty.call(TIER_SOURCE_LABELS, key) ? TIER_SOURCE_LABELS[key] : key;
  }

  function formatTierTooltip(task) {
    const srcLabel = tierSourceLabel(task && task.tier_source);
    const reason = String((task && task.tier_reason) || "").trim();
    if (srcLabel && reason) return srcLabel + " · " + reason;
    return srcLabel || reason;
  }

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, function (ch) {
      return {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      }[ch];
    });
  }

  function safeUrl(raw) {
    const target = String(raw ?? "").trim();
    if (/^(?:https?:\/\/|\/|#)/i.test(target)) {
      return target;
    }
    return "#";
  }

  function isExternalHttpUrl(raw) {
    return /^https?:\/\/\S+$/i.test(String(raw ?? "").trim());
  }

  function renderInlineMarkdown(text) {
    let html = esc(text);
    const code = [];
    html = html.replace(/`([^`\n]+)`/g, function (_match, value) {
      const token = "\u0000MD_CODE_" + code.length + "\u0000";
      code.push("<code>" + value + "</code>");
      return token;
    });
    html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
    html = html.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    html = html.replace(/\[([^\]]+)\]\(([^)\s]+(?:\s+[^)]*)?)\)/g, function (_match, label, url) {
      const safe = safeUrl(url);
      return '<a href="' + esc(safe) + '" target="_blank" rel="noopener noreferrer">' + label + "</a>";
    });
    return html.replace(/\u0000MD_CODE_(\d+)\u0000/g, function (_match, index) {
      return code[Number(index)];
    });
  }

  function markdownTableRow(line) {
    const value = String(line).trim().replace(/^\|/, "").replace(/\|$/, "");
    return value.split("|").map(function (cell) {
      return cell.trim();
    });
  }

  function isMarkdownTableSeparator(line) {
    const cells = markdownTableRow(line);
    return cells.length > 0 && cells.every(function (cell) {
      return /^:?-{3,}:?$/.test(cell);
    });
  }

  function isMarkdownTableRow(line) {
    const value = String(line).trim();
    if (!value.includes("|")) return false;
    const cells = markdownTableRow(value);
    return cells.length > 1 || (value.startsWith("|") && value.endsWith("|"));
  }

  function renderMarkdown(md) {
    const lines = String(md ?? "").replace(/\r\n?/g, "\n").split("\n");
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const raw = lines[i];
      const trimmed = raw.trim();
      if (/^\s*```/.test(raw)) {
        const block = [];
        i += 1;
        while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
          block.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1;
        out.push('<pre class="md-code"><code>' + esc(block.join("\n")) + (block.length ? "\n" : "") + "</code></pre>");
        continue;
      }
      if (!trimmed) {
        i += 1;
        continue;
      }
      const heading = raw.match(/^\s*(#{1,4})\s+(.+?)\s*#*\s*$/);
      if (heading) {
        const level = heading[1].length + 1;
        out.push("<h" + level + ">" + renderInlineMarkdown(heading[2]) + "</h" + level + ">");
        i += 1;
        continue;
      }
      if (/^\s*(?:\*\s*){3,}$/.test(raw) || /^\s*(?:-\s*){3,}$/.test(raw) || /^\s*(?:_\s*){3,}$/.test(raw)) {
        out.push("<hr>");
        i += 1;
        continue;
      }
      if (isMarkdownTableRow(raw) && i + 1 < lines.length && isMarkdownTableSeparator(lines[i + 1])) {
        const header = markdownTableRow(raw);
        i += 2;
        const rows = [];
        while (i < lines.length && isMarkdownTableRow(lines[i]) && lines[i].trim()) {
          rows.push(markdownTableRow(lines[i]));
          i += 1;
        }
        const thead = header.map(function (cell) {
          return "<th>" + renderInlineMarkdown(cell) + "</th>";
        }).join("");
        const tbody = rows.map(function (row) {
          return "<tr>" + header.map(function (_cell, index) {
            return "<td>" + renderInlineMarkdown(row[index] || "") + "</td>";
          }).join("") + "</tr>";
        }).join("");
        out.push('<div class="md-table-wrap"><table><thead><tr>' + thead + "</tr></thead><tbody>" + tbody + "</tbody></table></div>");
        continue;
      }
      const unordered = raw.match(/^\s*[-*+]\s+(.+)$/);
      const ordered = raw.match(/^\s*\d+[.)]\s+(.+)$/);
      if (unordered || ordered) {
        const tag = ordered ? "ol" : "ul";
        const itemRe = tag === "ol" ? /^\s*\d+[.)]\s+(.+)$/ : /^\s*[-*+]\s+(.+)$/;
        const items = [];
        while (i < lines.length) {
          const match = lines[i].match(itemRe);
          if (!match) break;
          items.push("<li>" + renderInlineMarkdown(match[1]) + "</li>");
          i += 1;
        }
        out.push("<" + tag + ">" + items.join("") + "</" + tag + ">");
        continue;
      }
      if (/^\s*>\s?/.test(raw)) {
        const quote = [];
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
          quote.push(renderInlineMarkdown(lines[i].replace(/^\s*>\s?/, "")));
          i += 1;
        }
        out.push("<blockquote>" + quote.join("<br>") + "</blockquote>");
        continue;
      }
      const paragraph = [raw.trim()];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^\s*```/.test(lines[i]) &&
        !/^\s*(?:#{1,4})\s+/.test(lines[i]) &&
        !/^\s*(?:[-*+]\s+|\d+[.)]\s+|>\s?)/.test(lines[i]) &&
        !(isMarkdownTableRow(lines[i]) && i + 1 < lines.length && isMarkdownTableSeparator(lines[i + 1]))
      ) {
        paragraph.push(lines[i].trim());
        i += 1;
      }
      out.push("<p>" + renderInlineMarkdown(paragraph.join(" ")) + "</p>");
    }
    return '<div class="md-view">' + out.join("") + "</div>";
  }

  function pad2(num) {
    return num < 10 ? "0" + num : String(num);
  }

  function toBeijingDateParts(iso) {
    if (!iso) return null;
    const ms = Date.parse(String(iso));
    if (!Number.isFinite(ms)) return null;
    const shifted = new Date(ms + BEIJING_OFFSET_MS);
    return {
      year: shifted.getUTCFullYear(),
      month: pad2(shifted.getUTCMonth() + 1),
      day: pad2(shifted.getUTCDate()),
      hour: pad2(shifted.getUTCHours()),
      minute: pad2(shifted.getUTCMinutes()),
      second: pad2(shifted.getUTCSeconds()),
    };
  }

  function formatBeijingHHMM(iso) {
    const p = toBeijingDateParts(iso);
    if (!p) return "--:--";
    return p.hour + ":" + p.minute;
  }

  function formatBeijingTime(iso) {
    const p = toBeijingDateParts(iso);
    if (!p) return "-";
    return p.month + "-" + p.day + " " + p.hour + ":" + p.minute;
  }

  function formatBeijingFull(iso) {
    const p = toBeijingDateParts(iso);
    if (!p) return "-";
    return p.year + "-" + p.month + "-" + p.day + " " + p.hour + ":" + p.minute + ":" + p.second + " (UTC+8)";
  }

  function isSnapshotStale(generatedAt, nowMs) {
    const parsed = Date.parse(String(generatedAt ?? ""));
    if (!Number.isFinite(parsed)) return true;
    const current = typeof nowMs === "number" ? nowMs : Date.now();
    return current - parsed > STALE_THRESHOLD_MS;
  }

  function statusMeta(status) {
    const raw = String(status ?? "").trim();
    const key = raw.toUpperCase();
    if (Object.prototype.hasOwnProperty.call(STATUS_META, key)) {
      return STATUS_META[key];
    }
    return [raw ? "未知状态 (" + raw + ")" : "未知状态", "idle"];
  }

  function statusBadge(status) {
    const pair = statusMeta(status);
    return '<span class="ro-badge" data-tone="' + esc(pair[1]) + '" title="' + esc(status) + '">' + esc(pair[0]) + "</span>";
  }

  function releaseStatusTone(status) {
    const s = String(status ?? "").trim().toLowerCase();
    if (!s) return "idle";
    if (s === "succeeded" || s === "passed" || s === "done" || s === "ok" || s === "deployed") return "ok";
    if (s === "failed" || s === "error") return "danger";
    if (s === "pending" || s === "awaiting" || s === "running" || s === "legacy_running" || s === "awaiting_release") return "signal";
    return "idle";
  }

  function releaseStatusLabel(status) {
    const raw = String(status ?? "").trim();
    const s = raw.toLowerCase();
    const map = {
      succeeded: "已发布",
      awaiting: "待确认发布",
      running: "发布中",
      legacy_running: "发布中",
      failed: "发布失败",
      skipped: "已跳过发布",
    };
    return Object.prototype.hasOwnProperty.call(map, s) ? map[s] : raw;
  }

  function formatTokenCount(value) {
    const num = Number(value);
    if (!Number.isFinite(num) || num < 0) return "0";
    if (num >= 1000000) return (num / 1000000).toFixed(2) + "M";
    if (num >= 1000) return (num / 1000).toFixed(1) + "k";
    return String(Math.round(num));
  }

  function quickReplyCommands(status) {
    const st = String(status ?? "").trim().toUpperCase();
    if (st === "AWAITING_GO") {
      return [
        { cmd: "go", label: "复制 go（确认执行）", tone: "signal" },
        { cmd: "cancel", label: "复制 cancel（取消任务）", tone: "danger" },
      ];
    }
    if (st === "AWAITING_RELEASE") {
      return [
        { cmd: "release", label: "复制 release（确认发布）", tone: "signal" },
        { cmd: "跳过发布", label: "复制 跳过发布", tone: "idle" },
      ];
    }
    if (st === "RELEASE_FAILED") {
      return [
        { cmd: "release", label: "复制 release（重试发布）", tone: "danger" },
        { cmd: "跳过发布", label: "复制 跳过发布", tone: "idle" },
      ];
    }
    if (st === "NEEDS_USER") {
      return [
        { cmd: "retry", label: "复制 retry（重试）", tone: "signal" },
        { cmd: "cancel", label: "复制 cancel（取消任务）", tone: "danger" },
      ];
    }
    return [];
  }

  function groupTasks(tasks) {
    const groups = {
      active: [],
      awaiting: [],
      needs_user: [],
      terminal: [],
      unknown: [],
    };
    for (const task of Array.isArray(tasks) ? tasks : []) {
      const st = String(task && task.status ? task.status : "").trim().toUpperCase();
      if (ACTIVE_STATUSES.has(st)) {
        groups.active.push(task);
      } else if (AWAITING_STATUSES.has(st)) {
        groups.awaiting.push(task);
      } else if (st === "NEEDS_USER") {
        groups.needs_user.push(task);
      } else if (TERMINAL_STATUSES.has(st)) {
        groups.terminal.push(task);
      } else {
        groups.unknown.push(task);
      }
    }
    if (groups.terminal.length > 1) {
      groups.terminal.sort(function (a, b) {
        const aFail = String(a && a.status ? a.status : "").trim().toUpperCase() === "RELEASE_FAILED" ? 0 : 1;
        const bFail = String(b && b.status ? b.status : "").trim().toUpperCase() === "RELEASE_FAILED" ? 0 : 1;
        return aFail - bFail;
      });
    }
    return groups;
  }

  function filterTasks(tasks, options) {
    const opts = options || {};
    const project = String(opts.project || "").trim();
    const query = String(opts.query || "").trim().toLowerCase();
    return (Array.isArray(tasks) ? tasks : []).filter(function (task) {
      if (!task) return false;
      if (project && String(task.project_id || "") !== project) return false;
      if (!query) return true;
      const haystack = [
        task.id,
        task.project_id,
        task.status,
        task.title,
        task.request_text,
        task.last_question,
        task.plan && task.plan.title,
        task.plan && task.plan.summary,
        task.pr_number != null ? "#" + task.pr_number : "",
        task.issue_number != null ? "#" + task.issue_number : "",
        task.release_status,
        task.release_recipe,
        task.release_summary,
      ].filter(Boolean).join(" ").toLowerCase();
      return haystack.includes(query);
    });
  }

  function parseTaskHash(hashValue) {
    const raw = String(hashValue ?? "").replace(/^#/, "");
    if (!raw) return null;
    const match = raw.match(/^task=([A-Za-z0-9_.-]+)$/);
    if (match) return match[1];
    try {
      const params = new URLSearchParams(raw);
      const tid = params.get("task");
      if (tid && /^[A-Za-z0-9_.-]+$/.test(tid)) return tid;
    } catch (_err) {
      return null;
    }
    return null;
  }

  function projectLabelMap(projects) {
    const map = {};
    for (const proj of Array.isArray(projects) ? projects : []) {
      if (proj && proj.id) {
        map[String(proj.id)] = String(proj.label || proj.id);
      }
    }
    return map;
  }

  function renderTruncationBanner(snapshot) {
    if (!snapshot || typeof snapshot !== "object") return "";
    const tasksLen = Array.isArray(snapshot.tasks) ? snapshot.tasks.length : 0;
    const exported = snapshot.exported_tasks != null ? Number(snapshot.exported_tasks) : tasksLen;
    const total = snapshot.total_tasks != null ? Number(snapshot.total_tasks) : exported;
    const isTruncated = Boolean(snapshot.truncated || (Number.isFinite(total) && Number.isFinite(exported) && total > exported));
    if (!isTruncated) return "";
    return (
      '<div class="ro-truncation-banner" role="status">' +
        "当前快照展示 <strong class=\"mono\">" + esc(exported) + "</strong> / 全库共 <strong class=\"mono\">" + esc(total) + "</strong> 条任务" +
        "（已完整保留全部待处理与进行中任务，仅截断较早的历史已结束记录）。" +
      "</div>"
    );
  }

  function renderReleaseInfo(task, compact) {
    if (!task || typeof task !== "object") return "";
    const hasStatus = Boolean(task.release_status);
    const hasRecipe = Boolean(task.release_recipe);
    const hasVerify = typeof task.release_verify_passed === "boolean";
    const hasSummary = Boolean(task.release_summary);
    if (!hasStatus && !hasRecipe && !hasVerify && !hasSummary) return "";

    const bits = [];
    if (hasStatus) {
      const statusText = compact ? ("发布 " + task.release_status) : releaseStatusLabel(task.release_status);
      bits.push(
        '<span class="ro-badge" data-tone="' + esc(releaseStatusTone(task.release_status)) + '">' +
          esc(statusText) +
        "</span>"
      );
    }
    if (hasRecipe) {
      bits.push('<span class="ro-project-pill mono">方案 ' + esc(task.release_recipe) + "</span>");
    }
    if (hasVerify) {
      bits.push(
        '<span class="ro-badge" data-tone="' + (task.release_verify_passed ? "ok" : "danger") + '">' +
          (task.release_verify_passed ? "验收通过" : "验收未通过") +
        "</span>"
      );
    }

    if (compact) {
      return (
        '<div class="ro-release-bar">' +
          '<div class="ro-release-tags">' + bits.join("") + "</div>" +
          (hasSummary ? '<div class="ro-release-summary">' + esc(task.release_summary) + "</div>" : "") +
        "</div>"
      );
    }

    return (
      '<section class="ro-section">' +
        '<h3 class="ro-section-title">发布摘要</h3>' +
        '<div class="ro-release-tags">' + bits.join("") + "</div>" +
        (hasSummary ? '<p class="ro-release-detail-summary">' + esc(task.release_summary) + "</p>" : "") +
      "</section>"
    );
  }

  function renderTokenPill(tokenSummary) {
    if (!tokenSummary || typeof tokenSummary !== "object") return "";
    const total = Number(tokenSummary.total_tokens || 0);
    const nonCached = Number(tokenSummary.non_cached_tokens || 0);
    const estimated = Boolean(tokenSummary.has_estimated);
    const tooltip = "总 Token: " + total + " / 非缓存: " + nonCached + (estimated ? "（含估算）" : "");
    return (
      '<span class="ro-token-pill mono" title="' + esc(tooltip) + '">' +
        "Token " + esc(formatTokenCount(total)) +
        (estimated ? ' <span class="ro-token-est">含估算</span>' : "") +
      "</span>"
    );
  }

  function renderTaskCard(task, labels) {
    const status = String(task.status || "").trim().toUpperCase();
    const tone = statusMeta(task.status)[1];
    const projId = String(task.project_id || "");
    const projLabel = (labels && labels[projId]) || projId || "未分配项目";
    const title = (task.title && String(task.title).trim())
      || (task.plan && task.plan.title ? String(task.plan.title).trim() : "");
    const req = String(task.request_text || "");
    const showQuestion = (status === "NEEDS_USER" || status === "AWAITING_GO" || status === "AWAITING_RELEASE") && task.last_question;
    const questionLabel = status === "AWAITING_RELEASE"
      ? "待发布确认说明"
      : (status === "AWAITING_GO" ? "待确认说明" : "需要处理");
    const issueHtml = isExternalHttpUrl(task.issue_url)
      ? '<a class="ro-pr-link mono" href="' + esc(task.issue_url) + '" target="_blank" rel="noopener noreferrer">' +
        esc(task.issue_number != null ? "Issue #" + task.issue_number : "查看 Issue") + "</a>"
      : (task.issue_number != null ? '<span class="mono">Issue #' + esc(task.issue_number) + "</span>" : "");
    const prHtml = isExternalHttpUrl(task.pr_url)
      ? '<a class="ro-pr-link mono" href="' + esc(task.pr_url) + '" target="_blank" rel="noopener noreferrer">' +
        esc(task.pr_number != null ? "PR #" + task.pr_number : "查看 PR") + "</a>"
      : (task.pr_number != null ? '<span class="mono">PR #' + esc(task.pr_number) + "</span>" : "");
    const reworkParts = [];
    if (Number(task.rework_count || 0) > 0) reworkParts.push("返工 " + esc(task.rework_count) + " 次");
    if (Number(task.conflict_rework_count || 0) > 0) reworkParts.push("冲突返工 " + esc(task.conflict_rework_count) + " 次");
    const reworkHtml = reworkParts.length
      ? '<span class="ro-rework">' + reworkParts.join(" · ") + "</span>"
      : "";
    const isDevQueued = status === "QUEUED" && (
      task.queue_kind === "dev"
      || String(task.paused_stage || "").toUpperCase() === "DEVELOPING"
      || Boolean(task.plan)
    );
    const tokenHtml = renderTokenPill(task.token_summary);
    const releaseHtml = renderReleaseInfo(task, true);
    const tierSrcLabel = tierSourceLabel(task.tier_source);
    const tierBadgeHtml = task.tier
      ? '<span class="ro-badge" data-tone="' + (task.tier === "L" ? "signal" : (task.tier === "S" ? "ok" : "run")) + '" title="' + esc(formatTierTooltip(task)) + '">' +
          esc(tierSrcLabel ? (task.tier + " · " + tierSrcLabel) : task.tier) +
        "</span>"
      : "";

    return (
      '<article class="ro-card" data-task-id="' + esc(task.id) + '" data-tone="' + esc(tone) + '" tabindex="0" role="button" aria-label="查看任务 ' + esc(task.id) + '">' +
        '<div class="ro-card-top">' +
          '<div class="ro-card-ids">' +
            '<span class="ro-task-id mono">' + esc(task.id) + "</span>" +
            tierBadgeHtml +
            '<span class="ro-project-pill">' + esc(projLabel) + "</span>" +
          "</div>" +
          statusBadge(task.status) +
        "</div>" +
        (title ? '<div class="ro-card-title">' + esc(title) + "</div>" : (status === "QUEUED" ? '<div class="ro-card-title">' + (isDevQueued ? "排队等待项目开发并发槽位" : "排队等待规划并发槽位") + "</div>" : "")) +
        (req ? '<p class="ro-card-req">' + esc(req) + "</p>" : "") +
        releaseHtml +
        (showQuestion
          ? '<div class="ro-question-box">' +
              '<div class="ro-question-label">' + esc(questionLabel) + "</div>" +
              "<div>" + esc(task.last_question) + "</div>" +
            "</div>"
          : "") +
        '<div class="ro-card-meta">' +
          "<span>更新 " + esc(formatBeijingTime(task.updated_at)) + "</span>" +
          '<div class="ro-card-meta-right">' + tokenHtml + reworkHtml + issueHtml + prHtml + "</div>" +
        "</div>" +
      "</article>"
    );
  }

  function renderPlanReview(review) {
    if (!review || typeof review !== "object") return "";
    const status = String(review.status || "").toLowerCase();
    if (status === "skipped") {
      return (
        '<section class="ro-section">' +
          '<h3 class="ro-section-title">交叉复核</h3>' +
          '<p class="ro-req-pre">未复核：' + esc(review.reason || "已跳过") + "</p>" +
        "</section>"
      );
    }

    let verdict = "建议修订";
    let tone = "signal";
    if (status === "approve") {
      verdict = "复核通过 (approve)";
      tone = "ok";
    } else if (review.revised) {
      verdict = "建议修订 → 已修订 1 轮 (revise)";
      tone = "signal";
    } else if (status) {
      verdict = "建议修订 (" + status + ")";
    }

    const metaBits = [];
    if (review.model) metaBits.push("模型 " + review.model);
    if (review.effort) metaBits.push("档位 " + review.effort);
    if (typeof review.duration_sec === "number") metaBits.push(review.duration_sec.toFixed(1) + "s");

    const issues = Array.isArray(review.issues) ? review.issues : [];
    const responses = Array.isArray(review.responses) ? review.responses : [];

    const issuesHtml = issues.length
      ? '<ol class="ro-review-list">' + issues.map(function (item) {
          const sev = String(item.severity || "major");
          const sevTone = sev === "blocker" ? "danger" : (sev === "minor" ? "idle" : "signal");
          return (
            "<li>" +
              '<div><span class="ro-badge" data-tone="' + sevTone + '">' + esc(sev) + "</span> " + esc(item.point || "") + "</div>" +
              (item.evidence ? '<div class="ro-review-sub">依据：' + esc(item.evidence) + "</div>" : "") +
              (item.suggestion ? '<div class="ro-review-sub">建议：' + esc(item.suggestion) + "</div>" : "") +
            "</li>"
          );
        }).join("") + "</ol>"
      : "";

    const respHtml = responses.length
      ? '<div class="ro-review-sub"><strong>修订处理：</strong><ul class="ro-review-list">' +
          responses.map(function (resp) { return "<li>" + esc(resp) + "</li>"; }).join("") +
        "</ul></div>"
      : "";

    const errHtml = review.revise_error
      ? '<div class="ro-error-box">修订失败：' + esc(review.revise_error) + "</div>"
      : "";

    return (
      '<section class="ro-section">' +
        '<h3 class="ro-section-title">交叉复核</h3>' +
        '<div class="ro-review-meta">' +
          '<span class="ro-badge" data-tone="' + tone + '">' + esc(verdict) + "</span>" +
          (metaBits.length ? '<span class="mono">' + esc(metaBits.join(" · ")) + "</span>" : "") +
        "</div>" +
        (review.summary ? "<p>" + esc(review.summary) + "</p>" : "") +
        issuesHtml +
        respHtml +
        errHtml +
      "</section>"
    );
  }

  function renderQuickCopySection(task) {
    const cmds = quickReplyCommands(task && task.status);
    if (!cmds.length) return "";
    const buttons = cmds.map(function (item) {
      return (
        '<button type="button" class="ro-copy-btn ro-copy-cmd" data-tone="' + esc(item.tone) + '" ' +
          'data-copy-text="' + esc(item.cmd) + '" data-copy-label="' + esc(item.label) + '">' +
          esc(item.label) +
        "</button>"
      );
    }).join("");
    return (
      '<div class="ro-quick-copy-box">' +
        '<div class="ro-quick-copy-head">快捷复制飞书口令</div>' +
        '<div class="ro-quick-copy-actions">' + buttons + "</div>" +
        '<div class="ro-copy-hint">请切回飞书原任务话题中回复（勿直接发到群聊顶层）</div>' +
      "</div>"
    );
  }

  function renderTaskDetail(task, labels) {
    const projId = String(task.project_id || "");
    const projLabel = (labels && labels[projId]) || projId || "未分配项目";
    const title = (task.title && String(task.title).trim())
      || (task.plan && task.plan.title ? String(task.plan.title).trim() : "")
      || String(task.request_text || task.id);
    const issueHtml = isExternalHttpUrl(task.issue_url)
      ? '<a class="mono" href="' + esc(task.issue_url) + '" target="_blank" rel="noopener noreferrer">' +
        esc(task.issue_number != null ? "Issue #" + task.issue_number : task.issue_url) + "</a>"
      : (task.issue_number != null ? '<span class="mono">Issue #' + esc(task.issue_number) + "</span>" : "-");
    const prHtml = isExternalHttpUrl(task.pr_url)
      ? '<a class="mono" href="' + esc(task.pr_url) + '" target="_blank" rel="noopener noreferrer">' +
        esc(task.pr_number != null ? "PR #" + task.pr_number : task.pr_url) + "</a>"
      : (task.pr_number != null ? '<span class="mono">PR #' + esc(task.pr_number) + "</span>" : "-");
    const tokenSummary = task.token_summary && typeof task.token_summary === "object" ? task.token_summary : null;
    const tokenKvHtml = tokenSummary
      ? '<span class="mono">' + esc(formatTokenCount(tokenSummary.total_tokens)) +
        "（非缓存 " + esc(formatTokenCount(tokenSummary.non_cached_tokens)) + "）" +
        (tokenSummary.has_estimated ? ' <span class="ro-badge" data-tone="signal">含估算</span>' : "") +
        "</span>"
      : "-";

    let planBodyHtml = "";
    if (task.plan_md) {
      planBodyHtml = renderMarkdown(task.plan_md);
    } else if (task.plan && (task.plan.title || task.plan.summary)) {
      planBodyHtml =
        (task.plan.title ? "<h4>" + esc(task.plan.title) + "</h4>" : "") +
        (task.plan.summary ? "<p>" + esc(task.plan.summary) + "</p>" : "");
    } else if (String(task.status || "").toUpperCase() === "QUEUED") {
      const isDevQ = task.queue_kind === "dev" || String(task.paused_stage || "").toUpperCase() === "DEVELOPING" || Boolean(task.plan);
      planBodyHtml = '<div class="ro-empty">' + (isDevQ ? "方案已确认，任务正在排队等待项目开发并发槽位，前序任务合入主干后将自动拉起开发" : "任务正在排队等待规划并发槽位，获取槽位后将自动开始规划") + "</div>";
    } else {
      planBodyHtml = '<div class="ro-empty">暂无方案文档</div>';
    }

    const releaseSectionHtml = renderReleaseInfo(task, false);
    const quickCopyHtml = renderQuickCopySection(task);
    const reviewHtml = task.plan && task.plan._review ? renderPlanReview(task.plan._review) : "";
    const userBrief = task.plan && typeof task.plan.user_brief === "string" ? task.plan.user_brief.trim() : "";
    const taskStatusUpper = String(task.status || "").trim().toUpperCase();
    const releaseStatusLower = String(task.release_status || "").trim().toLowerCase();
    const shouldCollapseRelease = Boolean(
      releaseSectionHtml
      && userBrief
      && taskStatusUpper !== "AWAITING_RELEASE"
      && taskStatusUpper !== "RELEASE_FAILED"
      && releaseStatusLower !== "failed"
    );
    const detailReleaseHtml = shouldCollapseRelease
      ? '<details class="ro-details ro-release-details"><summary>查看底层发布摘要（供开发/运维参考）</summary>' + releaseSectionHtml + "</details>"
      : releaseSectionHtml;
    const planAndReviewHtml = userBrief
      ? (
        '<section class="ro-section">' +
          '<h3 class="ro-section-title">方案说明</h3>' +
          '<div class="ro-user-brief">' + renderMarkdown(userBrief) + "</div>" +
          ((task.plan_md || reviewHtml)
            ? '<details class="ro-details">' +
                "<summary>" + (reviewHtml ? "查看底层技术方案与交叉复核" : "查看底层技术方案") + "</summary>" +
                (task.plan_md ? '<div class="ro-tech-plan">' + renderMarkdown(task.plan_md) + "</div>" : "") +
                reviewHtml +
              "</details>"
            : "") +
        "</section>"
      )
      : (
        '<section class="ro-section">' +
          '<h3 class="ro-section-title">执行方案</h3>' +
          planBodyHtml +
        "</section>" +
        reviewHtml
      );
    const events = Array.isArray(task.events) ? task.events : [];
    const eventsHtml = events.length
      ? '<ul class="ro-timeline">' + events.map(function (ev) {
          return (
            '<li class="ro-event">' +
              '<div class="ro-event-head">' +
                '<span class="mono">' + esc(formatBeijingTime(ev.created_at)) + "</span>" +
                '<span class="ro-badge" data-tone="idle">' + esc(ev.stage || "-") + "</span>" +
                '<span class="mono">' + esc(ev.kind || "") + "</span>" +
              "</div>" +
              '<div class="ro-event-summary">' + esc(ev.summary || "") + "</div>" +
            "</li>"
          );
        }).join("") + "</ul>"
      : '<div class="ro-empty">暂无事件记录</div>';

    const detailTierSrcLabel = tierSourceLabel(task.tier_source);
    const detailTierHtml = task.tier
      ? '<span class="ro-badge" data-tone="' + (task.tier === "L" ? "signal" : (task.tier === "S" ? "ok" : "run")) + '" title="' + esc(formatTierTooltip(task)) + '">档位 ' +
          esc(detailTierSrcLabel ? (task.tier + "（" + detailTierSrcLabel + "）") : task.tier) +
        "</span>"
      : "";

    return (
      '<div class="ro-detail-nav">' +
        '<button id="btn-back" type="button" class="ro-back-btn">返回任务列表</button>' +
        '<div class="ro-detail-nav-right">' +
          '<button type="button" class="ro-copy-btn" data-copy-text="' + esc(task.id) + '" data-copy-label="复制任务号">复制任务号</button>' +
          '<span class="mono ro-updated">' + esc(task.id) + "</span>" +
        "</div>" +
      "</div>" +
      '<div id="ro-copy-status" class="ro-copy-status hidden" role="status" aria-live="polite"></div>' +
      '<section class="ro-section">' +
        '<div class="ro-detail-head">' +
          '<div class="ro-card-ids">' +
            '<span class="ro-task-id mono">' + esc(task.id) + "</span>" +
            '<span class="ro-project-pill">' + esc(projLabel) + "</span>" +
            detailTierHtml +
            (task.preset ? '<span class="ro-badge" data-tone="idle">#' + esc(task.preset) + "</span>" : "") +
          "</div>" +
          statusBadge(task.status) +
        "</div>" +
        '<h2 class="ro-detail-title">' + esc(title) + "</h2>" +
        quickCopyHtml +
        (task.last_question
          ? '<div class="ro-question-box"><div class="ro-question-label">当前等待回复</div><div>' + esc(task.last_question) + "</div></div>"
          : "") +
        (task.error_message
          ? '<div class="ro-error-box">' + esc(task.error_message) + "</div>"
          : "") +
        '<div class="ro-kv-grid">' +
          '<div class="ro-kv"><div class="ro-kv-k">创建时间</div><div class="ro-kv-v mono">' + esc(formatBeijingFull(task.created_at)) + "</div></div>" +
          '<div class="ro-kv"><div class="ro-kv-k">更新时间</div><div class="ro-kv-v mono">' + esc(formatBeijingFull(task.updated_at)) + "</div></div>" +
          '<div class="ro-kv"><div class="ro-kv-k">开发轮次 / 返工</div><div class="ro-kv-v mono">R' + esc(task.dev_round || 0) + " / 返工 " + esc(task.rework_count || 0) + (Number(task.conflict_rework_count || 0) > 0 ? " / 冲突返工 " + esc(task.conflict_rework_count) : "") + "</div></div>" +
          '<div class="ro-kv"><div class="ro-kv-k">Pull Request</div><div class="ro-kv-v">' + prHtml + "</div></div>" +
          (task.issue_number != null || isExternalHttpUrl(task.issue_url)
            ? '<div class="ro-kv"><div class="ro-kv-k">关联 Issue</div><div class="ro-kv-v">' + issueHtml + "</div></div>"
            : "") +
          (tokenSummary
            ? '<div class="ro-kv"><div class="ro-kv-k">Token 消耗</div><div class="ro-kv-v">' + tokenKvHtml + "</div></div>"
            : "") +
        "</div>" +
      "</section>" +
      planAndReviewHtml +
      '<section class="ro-section">' +
        '<h3 class="ro-section-title">原始需求</h3>' +
        '<pre class="ro-req-pre">' + esc(task.request_text || "") + "</pre>" +
      "</section>" +
      detailReleaseHtml +
      '<section class="ro-section">' +
        '<h3 class="ro-section-title">事件时间线 (' + esc(events.length) + ")</h3>" +
        eventsHtml +
      "</section>"
    );
  }

  function renderModelHealth(modelHealth) {
    if (!modelHealth || typeof modelHealth !== "object") return "";
    const names = Object.keys(modelHealth).sort();
    if (!names.length) return "";
    const rows = names.map(function (name) {
      const m = modelHealth[name] || {};
      return (
        "<tr>" +
          '<td class="mono">' + esc(name) + "</td>" +
          '<td class="mono">' + esc(m.starts || 0) + "</td>" +
          '<td class="mono">' + esc(m.completions || 0) + "</td>" +
          '<td class="mono">' + esc(m.capacity_hits || 0) + "</td>" +
          '<td class="mono">' + esc(Number(m.rate_limit_hits) || 0) + "</td>" +
          '<td class="mono">' + esc(m.resumes || 0) + "</td>" +
          '<td class="mono">' + esc(m.failovers || 0) + "</td>" +
        "</tr>"
      );
    }).join("");
    return (
      '<details class="ro-details">' +
        "<summary>模型健康计数 (" + esc(names.length) + ")</summary>" +
        '<div class="ro-model-table-wrap">' +
          '<table class="ro-model-table">' +
            "<thead><tr><th>模型</th><th>启动</th><th>完成</th><th>满载</th><th>限流 (429)</th><th>续跑</th><th>切换</th></tr></thead>" +
            "<tbody>" + rows + "</tbody>" +
          "</table>" +
        "</div>" +
      "</details>"
    );
  }

  function mountApp() {
    if (typeof document === "undefined" || !document.getElementById("main-content")) {
      return;
    }
    const snapshot = (typeof window !== "undefined" && window.DEVFLOW_SNAPSHOT) || {
      generated_at: "",
      snapshot_version: "",
      counts: {},
      projects: [],
      tasks: [],
      model_health: {},
    };

    const allTasks = Array.isArray(snapshot.tasks) ? snapshot.tasks : [];
    const hasAnyReleaseFailed = allTasks.some(function (t) {
      return String(t && t.status ? t.status : "").trim().toUpperCase() === "RELEASE_FAILED";
    });

    const uiState = {
      project: "",
      query: "",
      terminalExpanded: hasAnyReleaseFailed,
      theme: "dark",
    };

    try {
      const savedTheme = window.localStorage && window.localStorage.getItem("devflow-ro-theme");
      if (savedTheme === "light" || savedTheme === "dark") {
        uiState.theme = savedTheme;
      }
    } catch (_err) {
      // Ignore storage access errors in private browsing
    }

    function applyTheme(theme) {
      uiState.theme = theme === "light" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", uiState.theme);
      const btn = document.getElementById("btn-theme");
      if (btn) btn.textContent = uiState.theme === "dark" ? "浅色" : "深色";
      try {
        if (window.localStorage) window.localStorage.setItem("devflow-ro-theme", uiState.theme);
      } catch (_err) {
        // Ignore storage write errors
      }
    }

    const themeBtn = document.getElementById("btn-theme");
    if (themeBtn) {
      themeBtn.addEventListener("click", function () {
        applyTheme(uiState.theme === "dark" ? "light" : "dark");
      });
    }
    applyTheme(uiState.theme);

    function fallbackCopyText(text) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.top = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      if (typeof ta.setSelectionRange === "function") {
        ta.setSelectionRange(0, text.length);
      }
      let ok = false;
      try {
        ok = Boolean(document.execCommand && document.execCommand("copy"));
      } catch (_err) {
        ok = false;
      }
      document.body.removeChild(ta);
      return ok;
    }

    function copyTextToClipboard(text) {
      if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        return navigator.clipboard.writeText(text).then(
          function () { return true; },
          function () { return fallbackCopyText(text); }
        );
      }
      return Promise.resolve(fallbackCopyText(text));
    }

    const mainEl = document.getElementById("main-content");
    if (mainEl) {
      mainEl.addEventListener("click", function (ev) {
        const target = ev.target && ev.target.closest ? ev.target.closest("[data-copy-text]") : null;
        if (!target) return;
        const text = target.getAttribute("data-copy-text") || "";
        const origLabel = target.getAttribute("data-copy-label") || target.textContent || "";
        if (!text) return;
        copyTextToClipboard(text).then(function (ok) {
          const statusEl = document.getElementById("ro-copy-status");
          if (ok) {
            target.textContent = "已复制";
            if (statusEl) {
              statusEl.textContent = "已复制到剪贴板：" + text;
              statusEl.classList.remove("hidden");
            }
            window.setTimeout(function () {
              if (target.isConnected) target.textContent = origLabel;
            }, 1800);
          } else if (statusEl) {
            statusEl.textContent = "复制失败，请手动复制：" + text;
            statusEl.classList.remove("hidden");
          }
        });
      });
    }

    function updateHeaderTimestamp() {
      const updatedEl = document.getElementById("snapshot-updated");
      const staleEl = document.getElementById("snapshot-stale");
      if (updatedEl) {
        if (snapshot.generated_at) {
          updatedEl.textContent = "数据更新于 " + formatBeijingHHMM(snapshot.generated_at) + "（北京时间）";
          updatedEl.title = formatBeijingFull(snapshot.generated_at);
        } else {
          updatedEl.textContent = "暂无快照数据";
        }
      }
      if (staleEl) {
        const stale = Boolean(snapshot.generated_at) && isSnapshotStale(snapshot.generated_at, Date.now());
        staleEl.classList.toggle("hidden", !stale);
      }
    }

    const labels = projectLabelMap(snapshot.projects);
    const projectIds = Array.from(new Set(
      (Array.isArray(snapshot.projects) ? snapshot.projects.map(function (p) { return p.id; }) : [])
        .concat(allTasks.map(function (t) { return t.project_id; }))
        .filter(Boolean)
    )).sort();

    function countReleaseFailed(items) {
      let n = 0;
      for (const item of items) {
        if (String(item && item.status ? item.status : "").trim().toUpperCase() === "RELEASE_FAILED") {
          n += 1;
        }
      }
      return n;
    }

    function renderGroup(id, title, tone, items, collapsible, extraBadgeHtml) {
      const count = items.length;
      const badgeHtml = extraBadgeHtml || "";
      if (collapsible) {
        const expanded = uiState.terminalExpanded;
        return (
          '<section class="ro-group" data-group="' + esc(id) + '">' +
            '<div class="ro-group-head">' +
              '<div class="ro-group-title-wrap">' +
                '<span class="ro-dot" data-tone="' + esc(tone) + '"></span>' +
                '<h2 class="ro-group-title">' + esc(title) + " (" + esc(count) + ")</h2>" +
                badgeHtml +
              "</div>" +
              '<button id="btn-toggle-terminal" type="button" class="ro-toggle-btn" aria-expanded="' + (expanded ? "true" : "false") + '">' +
                (expanded ? "收起" : "展开") +
              "</button>" +
            "</div>" +
            (expanded
              ? (count
                  ? '<div class="ro-card-list">' + items.map(function (t) { return renderTaskCard(t, labels); }).join("") + "</div>"
                  : '<div class="ro-empty">暂无已结束任务</div>')
              : "") +
          "</section>"
        );
      }
      return (
        '<section class="ro-group" data-group="' + esc(id) + '">' +
          '<div class="ro-group-head">' +
            '<div class="ro-group-title-wrap">' +
              '<span class="ro-dot" data-tone="' + esc(tone) + '"></span>' +
              '<h2 class="ro-group-title">' + esc(title) + " (" + esc(count) + ")</h2>" +
              badgeHtml +
            "</div>" +
          "</div>" +
          (count
            ? '<div class="ro-card-list">' + items.map(function (t) { return renderTaskCard(t, labels); }).join("") + "</div>"
            : '<div class="ro-empty">暂无任务</div>') +
        "</section>"
      );
    }

    function openTask(taskId) {
      window.location.hash = "#task=" + encodeURIComponent(taskId);
    }

    function renderAllGroupsHtml(grouped) {
      const relFailCount = countReleaseFailed(grouped.terminal);
      const relFailBadge = relFailCount > 0
        ? '<span class="ro-badge" data-tone="danger">发布失败 ' + esc(relFailCount) + "</span>"
        : "";
      const unknownHtml = grouped.unknown.length > 0
        ? renderGroup("unknown", "未知状态", "idle", grouped.unknown, false, "")
        : "";
      return (
        renderGroup("active", "进行中", "run", grouped.active, false, "") +
        renderGroup("awaiting", "等待确认", "signal", grouped.awaiting, false, "") +
        renderGroup("needs_user", "需要处理 NEEDS_USER", "danger", grouped.needs_user, false, "") +
        renderGroup("terminal", "已结束", relFailCount > 0 ? "danger" : "idle", grouped.terminal, true, relFailBadge) +
        unknownHtml
      );
    }

    function renderStatsHtml(grouped) {
      const relFailCount = countReleaseFailed(grouped.terminal);
      const terminalToneAttr = relFailCount > 0 ? ' data-tone="danger"' : "";
      const terminalAlertHtml = relFailCount > 0
        ? '<div class="ro-stat-alert">发布失败 ' + esc(relFailCount) + "</div>"
        : "";
      return (
        '<div class="ro-stat" data-tone="run"><div class="ro-stat-label">进行中</div><div class="ro-stat-val mono">' + esc(grouped.active.length) + "</div></div>" +
        '<div class="ro-stat" data-tone="signal"><div class="ro-stat-label">等待确认</div><div class="ro-stat-val mono">' + esc(grouped.awaiting.length) + "</div></div>" +
        '<div class="ro-stat" data-tone="danger"><div class="ro-stat-label">需要处理</div><div class="ro-stat-val mono">' + esc(grouped.needs_user.length) + "</div></div>" +
        '<div class="ro-stat"' + terminalToneAttr + '><div class="ro-stat-label">已结束</div><div class="ro-stat-val mono">' + esc(grouped.terminal.length) + "</div>" + terminalAlertHtml + "</div>"
      );
    }

    function renderListView(container) {
      const filtered = filterTasks(allTasks, { project: uiState.project, query: uiState.query });
      const grouped = groupTasks(filtered);

      const projectOptions = ['<option value="">全部项目</option>'].concat(
        projectIds.map(function (pid) {
          const selected = pid === uiState.project ? " selected" : "";
          return '<option value="' + esc(pid) + '"' + selected + ">" + esc(labels[pid] || pid) + "</option>";
        })
      ).join("");

      container.innerHTML =
        renderTruncationBanner(snapshot) +
        '<div id="ro-stats" class="ro-stats">' + renderStatsHtml(grouped) + "</div>" +
        '<div class="ro-filters">' +
          '<select id="filter-project" class="ro-select" aria-label="按项目筛选">' + projectOptions + "</select>" +
          '<input id="filter-query" class="ro-input" type="search" placeholder="搜索任务 ID、标题、Issue 或关键字…" aria-label="搜索任务" value="' + esc(uiState.query) + '">' +
        "</div>" +
        '<div id="ro-groups">' + renderAllGroupsHtml(grouped) + "</div>" +
        renderModelHealth(snapshot.model_health);

      const projSel = document.getElementById("filter-project");
      const queryInput = document.getElementById("filter-query");
      if (projSel) {
        projSel.addEventListener("change", function () {
          uiState.project = projSel.value;
          renderGroupsOnly();
        });
      }
      if (queryInput) {
        queryInput.addEventListener("input", function () {
          uiState.query = queryInput.value;
          renderGroupsOnly();
        });
      }
      bindGroupInteractions();
    }

    function renderGroupsOnly() {
      const filtered = filterTasks(allTasks, { project: uiState.project, query: uiState.query });
      const grouped = groupTasks(filtered);
      const statsEl = document.getElementById("ro-stats");
      if (statsEl) {
        statsEl.innerHTML = renderStatsHtml(grouped);
      }
      const groupsEl = document.getElementById("ro-groups");
      if (groupsEl) {
        groupsEl.innerHTML = renderAllGroupsHtml(grouped);
        bindGroupInteractions();
      }
    }

    function bindGroupInteractions() {
      const toggleBtn = document.getElementById("btn-toggle-terminal");
      if (toggleBtn) {
        toggleBtn.addEventListener("click", function () {
          uiState.terminalExpanded = !uiState.terminalExpanded;
          renderGroupsOnly();
        });
      }
      const cards = document.querySelectorAll(".ro-card[data-task-id]");
      for (const card of cards) {
        card.addEventListener("click", function (ev) {
          if (ev.target && ev.target.closest && ev.target.closest("a")) {
            return;
          }
          openTask(card.getAttribute("data-task-id") || "");
        });
        card.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            openTask(card.getAttribute("data-task-id") || "");
          }
        });
      }
    }

    function renderRoute() {
      updateHeaderTimestamp();
      const container = document.getElementById("main-content");
      if (!container) return;
      const taskId = parseTaskHash(window.location.hash);
      if (taskId) {
        const found = allTasks.find(function (t) { return t && t.id === taskId; });
        if (found) {
          container.innerHTML = renderTaskDetail(found, labels);
          const backBtn = document.getElementById("btn-back");
          if (backBtn) {
            backBtn.addEventListener("click", function () {
              window.location.hash = "";
            });
          }
          if (typeof window.scrollTo === "function") {
            window.scrollTo(0, 0);
          }
          return;
        }
        container.innerHTML =
          '<div class="ro-detail-nav"><button id="btn-back" type="button" class="ro-back-btn">返回任务列表</button></div>' +
          '<div class="ro-empty">未在当前快照中找到任务 ' + esc(taskId) + "</div>";
        const backBtn = document.getElementById("btn-back");
        if (backBtn) {
          backBtn.addEventListener("click", function () {
            window.location.hash = "";
          });
        }
        return;
      }
      renderListView(container);
    }

    window.addEventListener("hashchange", renderRoute);
    renderRoute();
  }

  const exportsObj = {
    STALE_THRESHOLD_MS: STALE_THRESHOLD_MS,
    esc: esc,
    safeUrl: safeUrl,
    isExternalHttpUrl: isExternalHttpUrl,
    renderInlineMarkdown: renderInlineMarkdown,
    renderMarkdown: renderMarkdown,
    formatBeijingHHMM: formatBeijingHHMM,
    formatBeijingTime: formatBeijingTime,
    formatBeijingFull: formatBeijingFull,
    isSnapshotStale: isSnapshotStale,
    tierSourceLabel: tierSourceLabel,
    statusMeta: statusMeta,
    statusBadge: statusBadge,
    quickReplyCommands: quickReplyCommands,
    formatTokenCount: formatTokenCount,
    renderTruncationBanner: renderTruncationBanner,
    releaseStatusLabel: releaseStatusLabel,
    renderReleaseInfo: renderReleaseInfo,
    groupTasks: groupTasks,
    filterTasks: filterTasks,
    parseTaskHash: parseTaskHash,
    renderTaskCard: renderTaskCard,
    renderPlanReview: renderPlanReview,
    renderTaskDetail: renderTaskDetail,
    renderModelHealth: renderModelHealth,
  };

  root.__DEVFLOW_READONLY__ = exportsObj;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exportsObj;
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", mountApp);
    } else {
      mountApp();
    }
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
