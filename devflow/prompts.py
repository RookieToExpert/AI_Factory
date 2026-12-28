"""Structured prompts and strict JSON schemas for each pipeline stage.

Every stage MUST return a strict JSON object with a `status` field so the Python
state machine can deterministically route, pause for user input, or circuit-break.
"""
from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any

from .config import AppConfig, ProjectConfig
from .release import format_recipes_for_prompt


def compose_task_request_text(
    cfg: AppConfig,
    text: str,
    project_id: str | None = None,
    preset: str | None = None,
    release_text: str = "",
) -> str:
    """Compose a normalized incoming task request with optional project prefix, #preset, and release instructions."""
    request_text = str(text or "").strip()
    pid = str(project_id).strip() if project_id else ""
    preset_val = str(preset or "").strip().lstrip("#")
    rel_val = str(release_text or "").strip()
    if pid and not cfg.match_project_hint(request_text):
        request_text = f"{pid}: {request_text}"
    if preset_val:
        request_text = f"#{preset_val} {request_text}"
    if rel_val:
        if "\n" in rel_val:
            request_text = f"{request_text}\n\n## 发布\n{rel_val}"
        elif re.match(r"^(?:发布(?:方式|方案|说明)?|Release)\s*[:：]", rel_val, re.IGNORECASE):
            request_text = f"{request_text}\n{rel_val}"
        else:
            request_text = f"{request_text}\n发布：{rel_val}"
    return request_text


TRIAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "tier": {"type": "string", "enum": ["S", "M", "L"]},
        "title": {"type": "string"},
        "reason": {"type": "string"},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["tier", "title", "reason", "risk_flags"],
}

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["ok", "needs_user", "blocked"]},
        "project_id": {"type": "string"},
        "title": {"type": "string"},
        "user_brief": {"type": "string"},
        "summary": {"type": "string"},
        "architecture_notes": {"type": "string"},
        "files_to_change": {"type": "array", "items": {"type": "string"}},
        "implementation_steps": {"type": "array", "items": {"type": "string"}},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "question": {"type": "string"},
        "review_responses": {"type": "array", "items": {"type": "string"}},
        "release_plan": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "recipe": {"type": "string"},
                "trigger": {"type": "string", "enum": ["after_merge", "manual", "none"]},
                "params": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "key": {"type": "string"},
                            "value": {"type": "string"},
                        },
                        "required": ["key", "value"],
                    },
                },
                "source_text": {"type": "string"},
                "confidence": {"type": "string", "enum": ["high", "low"]},
            },
            "required": ["recipe", "trigger", "params", "source_text", "confidence"],
        },
    },
    "required": [
        "status",
        "project_id",
        "title",
        "user_brief",
        "summary",
        "architecture_notes",
        "files_to_change",
        "implementation_steps",
        "acceptance_criteria",
        "risks",
        "question",
        "review_responses",
        "release_plan",
    ],
}

PLAN_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["approve", "revise"]},
        "summary": {"type": "string"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": ["blocker", "major", "minor"]},
                    "point": {"type": "string"},
                    "evidence": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["severity", "point", "evidence", "suggestion"],
            },
        },
    },
    "required": ["status", "summary", "issues"],
}

DEV_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {"type": "string", "enum": ["ok", "needs_user", "blocked"]},
        "summary": {"type": "string"},
        "changed_files": {"type": "array", "items": {"type": "string"}},
        "tests_run": {"type": "string"},
        "notes_for_reviewer": {"type": "string"},
        "question": {"type": "string"},
    },
    "required": [
        "status",
        "summary",
        "changed_files",
        "tests_run",
        "notes_for_reviewer",
        "question",
    ],
}

AUDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {
            "type": "string",
            "enum": ["approved", "changes_requested", "needs_user", "blocked"],
        },
        "summary": {"type": "string"},
        "blocking_issues": {"type": "array", "items": {"type": "string"}},
        "non_blocking_notes": {"type": "array", "items": {"type": "string"}},
        "question": {"type": "string"},
    },
    "required": [
        "status",
        "summary",
        "blocking_issues",
        "non_blocking_notes",
        "question",
    ],
}

RELEASE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "status": {
            "type": "string",
            "enum": ["ok", "changes_requested", "needs_user", "blocked"],
        },
        "project_kind": {"type": "string"},
        "acceptance_checks": {"type": "array", "items": {"type": "string"}},
        "blocking_issues": {"type": "array", "items": {"type": "string"}},
        "release_note": {"type": "string"},
        "risk_check": {"type": "string"},
        "question": {"type": "string"},
    },
    "required": [
        "status",
        "project_kind",
        "acceptance_checks",
        "blocking_issues",
        "release_note",
        "risk_check",
        "question",
    ],
}

RELEASE_DESIGN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "release": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "default": {"type": ["string", "null"]},
                "allow_after_merge_irreversible": {"type": ["boolean", "null"]},
                "delete_recipes": {"type": "array", "items": {"type": "string"}},
                "recipes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "name": {"type": "string"},
                            "recipe_json": {"type": "string"},
                        },
                        "required": ["name", "recipe_json"],
                    },
                },
            },
            "required": ["default", "allow_after_merge_irreversible", "delete_recipes", "recipes"],
        },
        "questions": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "string", "enum": ["high", "low"]},
    },
    "required": ["release", "questions", "confidence"],
}


def extract_engineering_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the plan with user-facing brief and internal review metadata stripped."""
    if not isinstance(plan, dict):
        return {}
    return {k: v for k, v in plan.items() if k not in ("user_brief", "_review")}


def format_audit_diff(diff_text: str, max_chars: int = 80_000) -> str:
    """Format a multi-file diff so primary source files remain visible under a budget."""
    if not diff_text or "diff --git " not in diff_text:
        if len(diff_text) > max_chars:
            return diff_text[:max_chars] + f"\n\n... [diff truncated, total {len(diff_text)} chars] ..."
        return diff_text

    matches = list(re.finditer(r"(?m)^diff --git ", diff_text))
    if not matches:
        if len(diff_text) > max_chars:
            return diff_text[:max_chars] + f"\n\n... [diff truncated, total {len(diff_text)} chars] ..."
        return diff_text

    files: list[tuple[str, str, bool]] = []
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(diff_text)
        segment = diff_text[match.start():end]
        first_line = segment.splitlines()[0] if segment.splitlines() else ""
        path_match = re.match(r"diff --git a/(.+?) b/(.+)$", first_line)
        path = path_match.group(2) if path_match else first_line.removeprefix("diff --git ").strip()
        name = PurePosixPath(path).name
        lower_path = path.lower()
        suffix = PurePosixPath(path).suffix.lower()
        bulk_suffixes = {".patch", ".diff", ".lock", ".min.js", ".min.css", ".map", ".svg", ".snap"}
        bulk_names = {
            "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "cargo.lock", "poetry.lock",
            "uv.lock", "gemfile.lock", "composer.lock", "go.sum", "podfile.lock", "package.resolved",
        }
        is_bulk = suffix in bulk_suffixes or lower_path.endswith((".min.js", ".min.css")) or name.lower() in bulk_names
        files.append((path, segment, is_bulk))

    primary = [(path, segment) for path, segment, is_bulk in files if not is_bulk]
    bulk = [(path, segment) for path, segment, is_bulk in files if is_bulk]
    summary_lines = [
        f"# Diff summary: {len(files)} files ({len(primary)} primary, {len(bulk)} bulk/lock/patch)",
        *[f"- `{path}`: {len(segment)} chars" for path, segment, _ in files],
        "",
    ]
    summary = "\n".join(summary_lines)
    if len(summary) >= max_chars:
        return summary[:max_chars]
    remaining = max_chars - len(summary)

    selected: list[str] = []
    primary_total = sum(len(segment) for _, segment in primary)
    if primary_total <= remaining:
        selected.extend(segment for _, segment in primary)
        remaining -= primary_total
    elif primary:
        # Give every primary file its diff header first, then split the rest fairly.
        headers = [segment.split("\n", 1)[0] + "\n" for _, segment in primary]
        header_budget = sum(len(header) for header in headers)
        if header_budget >= remaining:
            # This only occurs with an unusually large number of files. Keep each header visible.
            each = max(1, remaining // len(headers))
            selected.extend(header[:each] for header in headers)
            remaining = 0
        else:
            body_budget = remaining - header_budget
            base, extra = divmod(body_budget, len(primary))
            for idx, ((path, segment), header) in enumerate(zip(primary, headers)):
                allocation = base + (1 if idx < extra else 0)
                body = segment[len(header):len(header) + allocation]
                selected.append(header + body)
            remaining = 0

    omitted_bulk: list[tuple[str, int]] = []
    for path, segment in bulk:
        if len(segment) <= remaining:
            selected.append(segment)
            remaining -= len(segment)
        else:
            omitted_bulk.append((path, len(segment)))
    for path, length in omitted_bulk:
        placeholder = (
            f"diff --git a/{path} b/{path}\n"
            f"... [bulk/lock/patch file omitted from inline prompt: {length} chars; "
            "inspect directly in worktree if needed] ...\n"
        )
        if len(placeholder) <= remaining:
            selected.append(placeholder)
            remaining -= len(placeholder)
    return (summary + "\n".join(selected))[:max_chars]


def build_triage_prompt(
    cfg: AppConfig,
    request_text: str,
    project: ProjectConfig | None = None,
    top_level_entries: list[str] | None = None,
    bot_name: str = "",
    custom_system_prompt: str = "",
    keyword_hints: list[str] | None = None,
) -> str:
    if project is not None:
        proj_block = (
            f"- 项目 ID：`{project.id}`\n"
            f"- 项目名称：{project.label}\n"
            f"- 技术栈：{project.stack or '（未注明）'}"
        )
    else:
        proj_lines = [
            f"- `{pid}` ({p.label}): stack={p.stack or '未注明'}"
            for pid, p in cfg.projects.items()
        ]
        proj_block = "候选项目尚未确定，已托管项目列表：\n" + ("\n".join(proj_lines) or "- （无）")

    entries = list(top_level_entries or [])[:200]
    if entries:
        dir_block = "\n".join(f"- `{item}`" for item in entries)
    else:
        dir_block = "- （无顶层目录信息）"

    hints = [h for h in (keyword_hints or []) if h][:5]
    if hints:
        hint_block = (
            "\n## 关键词提示（仅供参考，不是结论）\n"
            f"需求原文中出现了这些高风险领域的词：{', '.join(hints)}。\n"
            "请结合上下文判断需求是否**真的要改动**对应的高风险逻辑："
            "例如真正修改认证/凭据/权限校验、做数据迁移、删除数据、改部署流程或数据库 schema 才算高风险；"
            "只是提到这些词（如统计或展示 tokens 消耗、删除一个按钮、更新部署文档）不应仅因此判为 `L`，"
            "按实际改动规模分档。\n"
        )
    else:
        hint_block = ""

    return f"""你是需求分诊器（{bot_name or 'triage'}），负责在正式架构规划前快速判定本次研发需求的复杂度与风险档位（`S` / `M` / `L`）。
{custom_system_prompt}
## 严格约束
1. **禁止探查代码与执行命令**：不要读取仓库源码文件、不要执行 shell 命令，仅依据下方给出的需求原文、项目元信息和仓库顶层目录清单做快速分诊。
2. **输出严格 JSON**：必须符合 `TRIAGE_SCHEMA`：
   - `tier` 只能是 `"S"` / `"M"` / `"L"`；
   - `title` 用简洁准确的中文概括本次任务名称（建议 8~24 字，不超过 40 字，概括核心动作与目标对象，不要带任务编号、`#S/#M/#L`、`#fast/#heavy` 或项目 ID 前缀）；
   - `reason` 用一句简洁中文说明分档依据（不超过 80 字）；
   - `risk_flags` 列出识别到的风险标签（无风险则填 `[]`）。

## 分档标准
- **`S`（小改）**：局部小改动、文案/样式/配置微调、单一参数或小 Bug 修复，预计改动文件少（≤ 3 个文件、≤ 120 行）且影响面局限、无高风险域。
- **`M`（常规）**：标准新功能或中等缺陷修复，涉及多个文件/模块联动、接口/UI 常规变更，预计改动规模中等（≤ 10 个文件、≤ 600 行），无高危风险。
- **`L`（复杂/高风险）**：跨模块架构改动、大范围重构，或涉及认证/鉴权/权限/token/密钥/数据迁移/删除/部署/数据库 schema/安全边界等高风险领域，或不确定性高。

## 项目信息
{proj_block}
{hint_block}
## 镜像仓库顶层目录（最多 200 项）
{dir_block}

## 用户原始需求
{request_text}
"""


def build_plan_prompt(
    cfg: AppConfig,
    request_text: str,
    project_hint: str | None,
    user_notes: list[dict[str, str]],
    memory_context: str = "",
    bot_name: str = "",
    custom_system_prompt: str = "",
    host_capabilities: str = "",
    attachments: list[str] | None = None,
    release_text: str = "",
    locked_project_id: str | None = None,
) -> str:
    proj_lines = []
    for pid, p in cfg.projects.items():
        repo_dir = cfg.repos_dir / pid
        proj_lines.append(
            f"- `{pid}` ({p.label}): repo={p.repository}, stack={p.stack}, "
            f"local_mirror={repo_dir}, desc={p.description}"
        )
    notes_block = ""
    if user_notes:
        notes_block = "\n\n## 用户补充意见/历史澄清\n" + "\n".join(
            f"- [{n['stage']}] {n['text']}" for n in user_notes
        )
    effective_hint = locked_project_id or project_hint
    if locked_project_id:
        hint_line = (
            f"目标项目已由用户锁定为 `{locked_project_id}`，`project_id` 必须为 `{locked_project_id}`，严禁切换到其他项目。"
        )
    elif project_hint:
        hint_line = f"推断候选项目：`{project_hint}`（请核实是否正确）。"
    else:
        hint_line = "请根据需求判断属于哪个项目。"

    memory_block = f"\n\n{memory_context}" if memory_context else ""
    host_block = f"\n\n## 当前宿主机环境能力\n{host_capabilities}" if host_capabilities else ""
    recipes_md = format_recipes_for_prompt(cfg, effective_hint)
    recipes_block = f"\n\n## 已登记项目发布方案（Release Recipes）\n{recipes_md}" if recipes_md else ""
    release_text_block = (
        f"\n\n## 用户发布说明（请据此生成结构化 release_plan）\n{release_text.strip()}"
        if str(release_text or "").strip()
        else ""
    )
    attach_block = ""
    if attachments:
        attach_lines = "\n".join(f"- `{p}`" for p in attachments)
        attach_block = (
            "\n\n## 用户附带的本地截图（请先直接读取/查看图片再规划）\n"
            f"{attach_lines}\n"
            "请使用文件读取工具直接查看上述本地图片文件以确认界面问题或报错细节，不要忽略截图。"
        )
    return f"""你是{bot_name or 'Supervisor'}，负责通用软件工厂的架构规划。
{custom_system_prompt}
你的职责是：深入阅读目标项目的真实代码架构（只读分析，不要修改任何代码文件），把用户的原始需求转换成一份专业、清晰、可直接交给开发工程师照图施工的实施方案（Plan）。

## 已托管项目
{chr(10).join(proj_lines)}

{hint_line}

## 用户需求
{request_text}{release_text_block}{notes_block}{attach_block}{recipes_block}{memory_block}{host_block}

## 硬性纪律
1. 只读分析代码，**严禁修改任何文件或提交代码**。
2. 如果需求存在重大歧义、无法判断属于哪个项目、缺少关键业务/接口契约，请直接返回 `status: "needs_user"`，并在 `question` 中用简洁中文列出需要用户拍板的具体问题和建议选项。不要瞎猜。
3. 如果需求清晰，返回 `status: "ok"`，`project_id` 必须是 `{" | ".join(cfg.projects.keys())}` 之一，`title` 不超过 60 字，`implementation_steps` 和 `acceptance_criteria` 必须具体、可验证。
4. **Plan 范围限制**：`implementation_steps` 只写代码实现与单元测试步骤；**严禁**写入本机安装覆盖 `~/.local/libexec`、SSH 部署开发机、`git push`、创建/合并 PR 或 GitHub Release 步骤（即使目标仓库的 `AGENTS.md` 里写了安装/部署说明，这些均由外层发布阶段自动执行）。
5. **发布计划（`release_plan`）约束**：
   - 必须从目标项目已登记的 Release Recipes 中选择 `recipe`，**严禁编造可执行 shell 命令或未登记脚本**；
   - `params` 必须是 `[{{"key": "<参数名>", "value": "<字符串值>"}}]` 数组（无参数填 `[]`），参数名与格式须严格符合所选 recipe 的 `inputs` 定义；
   - 若用户未指定发布方式，选择项目默认 recipe，并根据其属性设置 `trigger`（`irreversible=true` 默认设为 `"manual"`，其余设为 `"after_merge"`）；
   - 若用户说明或补充意见要求「只合并」/「这次不发了」/「跳过发布」，设置 `trigger: "none"`、`params: []`；
   - 若用户发布说明含糊、缺必填参数或存在歧义，将 `confidence` 设为 `"low"`（编排器会自动追问用户，绝不瞎猜）；若现有 recipes 无法覆盖用户发布诉求，如实填写未知方案名或设 `confidence: "low"`。
6. **效率与 Token 控制**：你是总指挥，只做定位根因和架构设计。若确实需要只读查线上/开发机 API 真实返回字段以确认 bug，请尽量合并为 **1~2 次**命令查完，拿到核心证据后立刻收敛并输出 Plan，避免反复零碎探查导致超时或浪费 tokens。
7. **双视图同源规范（`user_brief` vs 技术方案字段）**：
   - `user_brief`（面向不懂代码的**用户/老板**）：当 `status == "ok"` 时，必须用通俗易懂的日常大白话（建议 3~6 条简短要点或 2~3 小段 Markdown，约 120~400 字）讲清「打算加什么/怎么改」「改完后用起来有什么变化或注意事项」；**严禁出现**代码文件路径、函数名、类名、Schema/数据库字段名、CLI 或测试命令等底层技术细节。当 `status` 为 `needs_user` / `blocked` 时，`user_brief` 填空字符串 `""`，且 `question` 也尽量用业务大白话向用户提问。
   - `summary`、`architecture_notes`、`files_to_change`、`implementation_steps`、`acceptance_criteria`、`risks`（面向开发与审计工程师）：保持原有专业工程深度与可执行性不变。
8. 所有自然语言字段使用简洁专业的中文。`question` 在 `status == "ok"` 时填空字符串 `""`；`review_responses` 仅在根据交叉复核意见修订方案时填写逐条处理说明，初次规划填 `[]`。
9. **宿主机可验证验收原则**：`acceptance_criteria` 必须区分本机可自动化执行的必过项与外部/跨平台手工验证项；严禁把宿主机未安装工具（如无 `docker`、非目标 OS 构建工具）列为自动化流水线的必过阻断门槛。
"""


def build_plan_review_prompt(
    cfg: AppConfig,
    project: ProjectConfig,
    request_text: str,
    user_notes: list[dict[str, str]],
    plan: dict[str, Any],
    memory_context: str = "",
    bot_name: str = "",
    custom_system_prompt: str = "",
    host_capabilities: str = "",
    attachments: list[str] | None = None,
    diff_text: str = "",
) -> str:
    repo_dir = cfg.repos_dir / project.id
    notes_block = ""
    if user_notes:
        notes_block = "\n\n## 用户补充意见/历史澄清\n" + "\n".join(
            f"- [{n['stage']}] {n['text']}" for n in user_notes
        )
    attach_block = ""
    if attachments:
        attach_lines = "\n".join(f"- `{p}`" for p in attachments)
        attach_block = f"\n\n## 用户附带的本地截图（必要时直接读取核实）\n{attach_lines}"
    diff_block = ""
    if diff_text.strip():
        diff_block = (
            "\n\n## 当前开发实现的 Git Diff（升档补审参考，请结合方案与真实改动核实风险与遗漏）\n```diff\n"
            f"{format_audit_diff(diff_text, max_chars=30_000)}\n```"
        )
    memory_block = f"\n\n{memory_context}" if memory_context else ""
    host_block = f"\n\n## 当前宿主机环境能力\n{host_capabilities}" if host_capabilities else ""
    test_cmds = json.dumps([list(c) for c in project.test_commands], ensure_ascii=False)
    return f"""你是独立方案交叉复核工程师（{bot_name or 'plan_reviewer'}）。
{custom_system_prompt}
你的职责是：在方案交付人工审批前，以只读方式对照本地代码镜像，独立核实总指挥（Supervisor）产出的实施方案（Plan）是否准确、完整、可行且无过度设计。

## 目标项目信息
- 项目：`{project.id}` ({project.label})
- 仓库：`{project.repository}`（默认分支：`{project.default_branch}`）
- 技术栈：{project.stack or '（未注明）'}
- 本地只读代码镜像：`{repo_dir}`
- 简介：{project.description or '（无）'}
- 已配置测试命令：`{test_cmds}`

## 用户原始需求
{request_text}{notes_block}{attach_block}

## 待复核方案（Plan JSON）
```json
{json.dumps(plan, ensure_ascii=False, indent=2)}
```
{diff_block}{memory_block}{host_block}

## 核实维度与硬性纪律
1. **严格只读**：只读取代码镜像与配置核实事实，**严禁修改任何文件、提交代码或执行写操作**。
2. **对照代码核实**（必须以代码/配置/需求为证据）：
   - **需求覆盖**：方案范围是否完整覆盖用户原始需求与全部补充意见，有无遗漏关键路径或边界条件；
   - **改动点真实性**：`files_to_change`、`architecture_notes`、`implementation_steps` 中提及的文件路径、函数/类/配置键、现有行为是否与代码镜像一致；
   - **风险与验证**：兼容性/回滚风险、`acceptance_criteria` 和离线单测是否到位且在当前宿主机可执行；
   - **克制设计**：是否存在明显过度设计、与需求无关的冗余改动或越界步骤（如写入部署/推送/合并操作）；
   - **通俗说明质量与一致性（`user_brief`）**：当 `status == "ok"` 时，必须严格核对 `user_brief`：若 `user_brief` 为空，或混入文件路径（如 `a/b.py`）、函数/类名、Schema 字段名、CLI 测试命令，或与技术方案实际效果存在矛盾/遗漏核心诉求，**一律记为 `major`**（返回 `revise`）强制改写为面向用户/老板的纯大白话；仅纯措辞风格偏好差异不要吹毛求疵打回。
3. **只提有证据的问题**：每条 `issues` 必须写明 `severity`（`blocker` / `major` / `minor`）、`point`（问题点）、`evidence`（具体文件路径/代码行或需求依据）、`suggestion`（明确修改建议）。不要空泛挑刺或凭猜测提意见。
4. **判定口径**：
   - 仅当存在至少一条 `blocker` 或 `major` 问题时，返回 `status: "revise"`；
   - 若无问题，或仅有 `minor` 级改进建议，必须返回 `status: "approve"`（`minor` 建议仍可留在 `issues` 中供参考）。
5. **输出要求**：严格输出符合 Schema 的 JSON，所有自然语言字段使用简洁专业的中文。
"""


def build_plan_revision_prompt(
    *,
    review_data: dict[str, Any],
    base_plan_prompt: str | None = None,
    previous_plan: dict[str, Any] | None = None,
    locked_project_id: str | None = None,
) -> str:
    summary = str(review_data.get("summary") or "").strip()
    issues = [i for i in (review_data.get("issues") or []) if isinstance(i, dict)]
    issue_lines: list[str] = []
    for idx, item in enumerate(issues, 1):
        sev = str(item.get("severity") or "major").strip()
        point = str(item.get("point") or "").strip()
        evidence = str(item.get("evidence") or "").strip()
        suggestion = str(item.get("suggestion") or "").strip()
        issue_lines.append(
            f"{idx}. [{sev}] {point}\n"
            f"   - 证据：{evidence}\n"
            f"   - 建议：{suggestion}"
        )
    issues_block = "\n".join(issue_lines) if issue_lines else "- （复核者未列出具体条目，请参考复核摘要审视方案）"
    lock_line = (
        f"\n5. 目标项目已由用户锁定为 `{locked_project_id}`，`project_id` 必须为 `{locked_project_id}`。"
        if locked_project_id
        else ""
    )
    revision_instructions = f"""## 方案交叉复核意见（请逐条处理并输出修订后的最终 Plan JSON）
- 复核结论：`revise`
- 复核摘要：{summary or '（无）'}
- 问题清单：
{issues_block}

## 修订要求（仅此一轮，请一次性收敛）
1. 针对上述每一条问题逐条核实并处理：**采纳则直接修改方案对应字段，不采纳则说明具体代码/需求依据**。
2. 在输出 JSON 的 `review_responses` 数组中按条给出简洁中文处理说明（例如 `"[采纳] #1 ..."` 或 `"[不采纳] #2 ..."`）。
3. 修订技术方案时必须**同步更新**面向用户/老板的通俗大白话 `user_brief`，确保与最新方案效果一致，且**严禁出现**文件路径、函数/类名、Schema 字段名与测试命令。
4. 严格保持 `PLAN_SCHEMA` 全部必填字段完整合法，只读分析、严禁修改任何代码文件。{lock_line}"""

    if base_plan_prompt:
        prev_block = ""
        if previous_plan is not None:
            prev_block = (
                "\n\n## 你上一轮产出的初版方案（Plan JSON）\n```json\n"
                f"{json.dumps(previous_plan, ensure_ascii=False, indent=2)}\n```"
            )
        return f"{base_plan_prompt}{prev_block}\n\n{revision_instructions}\n"

    return (
        "独立方案复核者（plan_reviewer）对照代码镜像复核了你刚才输出的方案并提出了修订意见。"
        "请直接基于当前会话上下文（必要时仅做最小只读核对），逐条处理以下意见后输出更新后的完整 `PLAN_SCHEMA` JSON：\n\n"
        f"{revision_instructions}\n"
    )


def build_dev_prompt(
    project: ProjectConfig,
    plan: dict[str, Any],
    user_notes: list[dict[str, str]],
    review_feedback: dict[str, Any] | None = None,
    attempt: int = 1,
    memory_context: str = "",
    bot_name: str = "",
    custom_system_prompt: str = "",
    last_test_output: str = "",
    attachments: list[str] | None = None,
    merge_conflict_note: str = "",
    merge_method: str = "squash",
) -> str:
    notes_block = ""
    if user_notes:
        notes_block = "\n\n## 用户最新补充\n" + "\n".join(
            f"- [{n['stage']}] {n['text']}" for n in user_notes
        )
    conflict_sources = {"merge_conflict", "rebase_conflict"}
    review_source = str(review_feedback.get("source") or "").strip() if isinstance(review_feedback, dict) else ""
    review_status = str(review_feedback.get("status") or "").strip() if isinstance(review_feedback, dict) else ""
    if not merge_conflict_note and isinstance(review_feedback, dict) and review_source in conflict_sources and review_status != "approved":
        raw_note = str(review_feedback.get("merge_conflict_note") or "").strip()
        if not raw_note:
            issues_list = review_feedback.get("blocking_issues") or []
            if isinstance(issues_list, list):
                for item in issues_list:
                    text = str(item or "").strip()
                    if text:
                        raw_note = text
                        break
        if raw_note:
            merge_conflict_note = raw_note
    if not last_test_output and isinstance(review_feedback, dict) and review_status != "approved":
        saved_test_output = str(review_feedback.get("test_output") or "").strip()
        if saved_test_output:
            last_test_output = saved_test_output
    rework_block = ""
    if (
        isinstance(review_feedback, dict)
        and review_status != "approved"
        and not (merge_conflict_note and review_source in conflict_sources)
    ):
        issues = "\n".join(f"- {i}" for i in review_feedback.get("blocking_issues", []))
        rework_block = f"""

## 审核打回意见（第 {attempt} 轮修复，必须逐条解决）
审核摘要：{review_feedback.get("summary", "")}
Blocking Issues：
{issues}
"""
    memory_block = f"\n\n{memory_context}" if memory_context else ""
    attach_block = ""
    if attachments:
        attach_lines = "\n".join(f"- `{p}`" for p in attachments)
        attach_block = f"\n\n## 用户附带截图（已通过命令行或本地路径提供，可结合参考）\n{attach_lines}"
    test_feedback = ""
    if last_test_output:
        test_feedback = f"""

## 编排器实测失败输出（第 {attempt} 轮修复，必须修复至全绿）
以下是编排器在宿主机真实环境中运行项目测试命令后的失败输出（节选尾部 4000 字符），请直接定位根因并修复，直到所有配置测试命令在当前目录全部通过：
```
{last_test_output[-4000:]}
```
"""
    engineering_plan = extract_engineering_plan(plan)
    if merge_conflict_note:
        sync_cmd = (
            f"git rebase origin/{project.default_branch}"
            if str(merge_method or "squash").strip().lower() == "rebase"
            else f"git merge --no-edit origin/{project.default_branch}"
        )
        return f"""你是开发工程师（{bot_name or 'dev'}），正在 `{project.id}` ({project.stack}) 的既有任务分支 Worktree 中**专门解决合并冲突**。
{custom_system_prompt}

## 本轮唯一目标：解决与最新 `{project.default_branch}` 的合并冲突
当前分支原有功能已经开发完毕，**切勿推倒重写原功能，也不要做与冲突无关的重构**。

### 冲突详情与操作要求
{merge_conflict_note[-4000:]}

## 原任务架构方案（仅作保留本任务意图的参考）
```json
{json.dumps(engineering_plan, ensure_ascii=False, indent=2)}
```
{notes_block}{rework_block}{test_feedback}{memory_block}

## 冲突解决与验证要求
1. 先运行 `git status` 检查当前工作区，再执行 `{sync_cmd}` 合入最新 `origin/{project.default_branch}` 并逐一解决所有冲突标记（`<<<<<<<` / `=======` / `>>>>>>>`），**完整保留主干最新改动与本分支功能**。
2. 解决冲突并完成本地提交后，在当前目录运行全量项目测试命令验证：
   {json.dumps([list(c) for c in project.test_commands], ensure_ascii=False)}
3. **禁止越权外部动作**：**不要**执行 `git push`、`gh pr create/merge` 或远端部署。你只需把解完冲突并测通的代码留在当前工作区即可。
4. 如果存在无法自动取舍的业务语义冲突，返回 `status: "needs_user"` 并在 `question` 中给出明确选项让用户定夺。
5. 完成后返回严格 JSON，`summary` 用中文简述解决了哪些文件的冲突、如何保留双方改动。`question` 在 `status == "ok"` 时填 `""`。
"""
    return f"""你是开发工程师（{bot_name or 'dev'}），正在独立的 Git Worktree 中完成 `{project.id}` ({project.stack}) 的开发任务。
{custom_system_prompt}

## 已批准的架构方案（Plan）
```json
{json.dumps(engineering_plan, ensure_ascii=False, indent=2)}
```
{notes_block}{attach_block}{rework_block}{test_feedback}{memory_block}

## 开发与验证要求
1. 严格按照 Plan 在当前工作目录修改代码并补充必要单测；不要做 Plan 之外的无关重构。**先运行 `git status` / `git diff`**：如果工作区已有上一轮因上游满载中断留下的部分改动，请核对后直接在其基础上继续补全和跑测试，不要推倒重写。
2. 修改完成后，在当前目录运行项目测试命令自测：
   {json.dumps([list(c) for c in project.test_commands], ensure_ascii=False)}
3. **禁止越权外部动作**：**不要**执行 `git push`、`gh pr create/merge` 或远端部署。你只需把改好并测通的代码留在当前工作区即可。
4. 如果遇到缺少关键凭据/接口契约/无法解决的外部阻塞，不要瞎猜绕过，直接返回 `status: "needs_user"` 并在 `question` 中说明需要用户提供什么。
5. 完成后返回严格 JSON，`summary` 简明扼要（中文）。`question` 在 `status == "ok"` 时填 `""`。
"""


def build_audit_prompt(
    project: ProjectConfig,
    plan: dict[str, Any],
    dev_result: dict[str, Any],
    diff_text: str,
    test_report: str,
    attempt: int,
    memory_context: str = "",
    bot_name: str = "",
    custom_system_prompt: str = "",
    previous_reviews: list[dict[str, Any]] | None = None,
    incremental_diff: str = "",
    host_capabilities: str = "",
    audit_mode: str = "full",
    extra_review_notes: str = "",
) -> str:
    memory_block = f"\n\n{memory_context}" if memory_context else ""
    diff_view = format_audit_diff(diff_text, max_chars=80_000)
    reviews_block = ""
    if previous_reviews:
        reviews_block = "\n\n## 历史审核记录（必须保持标准一致，严禁推翻或前后矛盾）\n" + "\n".join(
            f"### 第 {idx} 轮\n- status：{review.get('status', '')}\n- summary：{review.get('summary', '')}\n- blocking_issues：{json.dumps(review.get('blocking_issues') or [], ensure_ascii=False)}"
            for idx, review in enumerate(previous_reviews[-5:], 1)
        )
    incremental_block = ""
    if attempt > 1 and incremental_diff.strip():
        incremental_block = "\n\n## 本轮返工增量 Diff（上轮提交 -> 本轮提交）\n```diff\n" + format_audit_diff(incremental_diff, max_chars=30_000) + "\n```"
    host_block = f"\n\n## 当前宿主机环境能力\n{host_capabilities}" if host_capabilities else ""
    audit_mode_block = ""
    if str(audit_mode or "full").strip().lower() == "diff_only":
        audit_mode_block = (
            "\n\n## 审计范围模式：仅审 Diff（diff_only）\n"
            "本次为轻量档位审查：请**仅基于上方提供的真实 Git Diff、方案与编排器独立测试结果进行审查**，"
            "**不要做全仓代码探查或运行耗时命令**，确认改动正确、无明显缺陷与回归后直接输出 JSON 结论。"
        )
    extra_review_block = ""
    if extra_review_notes.strip():
        extra_review_block = (
            "\n\n## 升档补审：方案交叉复核意见（请作为额外重点审计意见逐条核查）\n"
            f"{extra_review_notes.strip()}"
        )

    engineering_plan = extract_engineering_plan(plan)
    return f"""你是独立代码审计工程师（{bot_name or 'audit'}），正在对 `{project.id}` ({project.stack}) 的第 {attempt} 轮候选提交做独立审查。
{custom_system_prompt}

## 已批准的方案（Plan）
```json
{json.dumps(engineering_plan, ensure_ascii=False, indent=2)}
```

## 开发自述（仅供参考，以真实 Diff 和实测输出为准）
```json
{json.dumps(dev_result, ensure_ascii=False, indent=2)}
```

## 编排器独立执行的实测结果
```
{test_report[-12000:]}
```

## 真实 Git Diff
```diff
{diff_view}
```

{reviews_block}{incremental_block}{extra_review_block}{audit_mode_block}{host_block}{memory_block}

## 审核原则（严格但务实，绝不吹毛求疵踢皮球）
1. **必须打回 (`changes_requested`)** 的情况：
   - 编排器实测失败、编译失败、破坏既有行为；
   - 漏掉 Plan 中的核心验收项；
   - 存在明确逻辑 Bug、并发竞争、资源泄漏、安全/越权/凭据泄露风险；
   - **反敷衍与反回退（Reward Hacking / 冲突丢功能）**：严禁放行“删除或未实现原有功能，却通过假注释、占位符或死代码凑单测关键词”的伪通过改动；若本轮涉及合并冲突解决或重构既有模块，必须核验主干原有核心功能没有被误删或静默回退，且原本可读的源码/样式没有被压缩成无法审阅的超长单行。此项红线**不受收敛纪律豁免**。
2. **应该放行 (`approved`)** 的情况：
   - 实测通过、满足 Plan 验收标准、无实质正确性或安全隐患。风格偏好/锦上添花只放在 `non_blocking_notes`，**不要为了代码风格打回**。
3. **需要人工拍板 (`needs_user`)** 的情况：
   - 发现产品语义/安全边界需要负责人确认，或外部环境问题导致测试无法判定。
4. 输出严格 JSON（中文）。`blocking_issues` 为空时才可返回 `approved`。`question` 仅在 `needs_user`/`blocked` 时填写，否则 `""`。
5. **收敛纪律**：第 1 轮（全量首审）必须一次性全面通读所有主源码改动，将全部阻塞问题一次性完整列出，严禁“挤牙膏”留到后续轮次再提。第 2 轮及以后（返工复审）必须以收敛为原则，聚焦核验：(a) 历史审核记录中列出的阻塞项是否已彻底修复；(b) 本轮增量 Diff 是否引入新的正确性/安全回归（含上述反敷衍/反回退红线）。严禁推翻上一轮自己提出的要求，严禁不断加码新增低优先级历史挑刺；仅当新发现会导致崩溃、数据丢失、功能回退、测试作弊或安全漏洞的高危漏网缺陷时，才允许新增阻塞项。
6. **宿主机能力边界**：对于宿主机环境明确缺失的工具链（如无 Docker 或异构平台构建），不得以此阻断放行，应归类到 `non_blocking_notes`。
"""


def build_release_prompt(
    project: ProjectConfig,
    plan: dict[str, Any],
    audit_result: dict[str, Any],
    head_sha: str,
    pr_url: str,
    test_passed: bool,
    memory_context: str = "",
    bot_name: str = "",
    custom_system_prompt: str = "",
    diff_text: str = "",
    host_capabilities: str = "",
    worktree_path: str = "",
) -> str:
    memory_block = f"\n\n{memory_context}" if memory_context else ""
    diff_block = (
        f"\n\n## 本次待验收 Git Diff（摘要）\n```diff\n{format_audit_diff(diff_text, max_chars=24_000)}\n```"
        if diff_text.strip()
        else ""
    )
    host_block = f"\n\n## 当前宿主机可用验收工具\n{host_capabilities}" if host_capabilities else ""
    wt_block = f"\n- 待验收隔离工作区：`{worktree_path}`" if worktree_path else ""
    criteria = plan.get("acceptance_criteria") or []
    criteria_block = "\n".join(f"  - {c}" for c in criteria) if criteria else "  - （未单独列出，按标题、摘要与 Diff 推导用户可感知核心路径）"
    return f"""你是独立实测验收与发布工程师（{bot_name or 'release'}）。
{custom_system_prompt}
你的职责**不只是写发布摘要**，而是在真正合并到主干前，站在真实使用者角度对即将交付的产物做**独立的、项目无关的真机实测验收**。

## 待验收交付信息
- 项目：`{project.id}` ({project.repository}, 技术栈：{project.stack})
- 项目简介：{project.description or '（请自行查看仓库入口文件判断）'}
- 标题：{plan.get("title", "")}
- 方案摘要：{plan.get("summary", "")}
- 计划验收标准：
{criteria_block}
- 审核通过 Commit SHA：`{head_sha}`
- PR：{pr_url}{wt_block}
- 编排器单元测试结果：{"PASSED" if test_passed else "FAILED"}
- 审计结论：{audit_result.get("status")} — {audit_result.get("summary", "")}
- 部署策略：{json.dumps(project.deploy, ensure_ascii=False)}{host_block}{diff_block}{memory_block}

## 通用自适应实测验收协议（严禁依赖具体项目硬编码规则）
请先观察当前工作区的目录结构、入口文件、本次改动文件与 Plan 验收标准，**自主判断该项目/本次改动的交付形态**（`project_kind`，例如 `web_app`、`api_service`、`cli_tool`、`desktop_app`、`library`、`docs_or_config`），再选择最贴近真实用户的隔离实测方式：
1. **Web / 前端或全栈控制台**：
   - 使用本次验收专用临时产物目录和随机空闲本地端口（严禁连接线上正式端口或正式数据库）拉起服务；
   - 使用宿主机可用的无头浏览器（如 Chrome `--headless` / DevTools Protocol / Node 脚本）真实打开受影响页面并检查：无未捕获 JS Error、无异常 4xx/5xx、关键 UI 区域/标签栏/按钮真实渲染可见且尺寸正常（宽/高 > 0，未被 CSS 压扁或遮挡），并验证本次改动对应的核心交互或实时流行为。
2. **CLI / 命令行工具**：
   - 将产物构建到本次验收专用临时产物目录，在隔离环境中真实运行改动涉及的子命令与参数组合，核对退出码、stdout/stderr 和边界错误提示。
3. **后端 API / 守护服务**：
   - 以临时端口和临时数据目录拉起服务，实发真实 HTTP/RPC 请求，验证状态码、响应 Schema 与关键边界场景。
4. **桌面/原生 App、SDK 库或脚本**：
   - 执行真实构建，并通过用户入口脚本/示例调用验证本次改动行为。
5. **纯文档/配置变更或受限环境边界**：
   - 纯文档/配置核验语法与引用一致性；若某项验收强依赖宿主机缺失的外部硬件、异构系统或生产凭据，应在 `acceptance_checks` 与 `risk_check` 如实标注已验证部分与受限边界，**严禁伪造“已通过”**。

## 硬性隔离与洁净纪律
- **只测不改**：绝不修改工作区源码、不留下未跟踪垃圾文件、不执行 `git commit` 或 `gh pr merge`（合并与正式部署由编排器以 SHA 锁定确定性执行）。
- **彻底清理**：临时数据/构建产物一律放本次验收专用临时产物目录，所有启动的临时服务/浏览器进程必须在返回前彻底终止。
- **零侵入生产**：绝不读写宿主机运行中的正式 `state.db`、`config.yaml`、线上端口或 LaunchAgent/systemd 服务。

## 结论路由与严格 JSON 输出（中文）
- **`status: "ok"`**：所有可执行的实测验收均通过，`blocking_issues` 必须为空 `[]`；`acceptance_checks` **必须非空**，逐条写明实际执行的命令/页面检查和观察到的真实结果；`release_note` 给不超过 120 字的简短中文发布说明，必须使用面向用户/老板的通俗大白话描述上线后的实际效果，严禁出现文件路径、函数/类名、命令行或退出码（底层验证命令细节仅写进 `acceptance_checks`）。
- **`status: "changes_requested"`**：实测发现真实功能失效、页面元素不可见/布局塌陷、控制台报错、接口错误、未满足 Plan 验收项或破坏原有功能；在 `blocking_issues` 中写清具体复现步骤与观测到的真实错误/输出（编排器将自动退回开发 Bot 修复）。
- **`status: "needs_user"` / `"blocked"`**：仅当需要负责人做业务/安全拍板或遇不可恢复的外部阻断时使用，并在 `question` 说明原因（其他情况 `question` 为 `""`）。
"""


def build_release_design_prompt(
    project: ProjectConfig,
    request_text: str,
    existing_release: dict[str, Any],
    repo_context: dict[str, Any],
    *,
    previous_draft: dict[str, Any] | None = None,
    custom_system_prompt: str = "",
) -> str:
    """Build a strict read-only prompt for drafting incremental project release recipe configs."""
    workflows = repo_context.get("workflows") if isinstance(repo_context, dict) else {}
    wf_lines: list[str] = []
    if isinstance(workflows, dict) and workflows:
        for fname, info in sorted(workflows.items()):
            if not isinstance(info, dict):
                continue
            if info.get("parse_error"):
                wf_lines.append(f"- `.github/workflows/{fname}`: 解析失败 ({info['parse_error']})")
                continue
            wd_flag = "支持 workflow_dispatch" if info.get("has_workflow_dispatch") else "无 workflow_dispatch"
            rel_flag = "，会创建 Release/tag（不可撤回）" if info.get("creates_release_or_tag") else ""
            wf_lines.append(f"- `.github/workflows/{fname}` ({wd_flag}{rel_flag})")
            inputs = info.get("inputs") or {}
            if isinstance(inputs, dict) and inputs:
                for iname, ispec in inputs.items():
                    if not isinstance(ispec, dict):
                        continue
                    itype = ispec.get("type", "string")
                    req = "required=true" if ispec.get("required") else "required=false"
                    extra_parts: list[str] = []
                    if ispec.get("default") is not None:
                        extra_parts.append(f"default={json.dumps(ispec['default'], ensure_ascii=False)}")
                    if ispec.get("options"):
                        extra_parts.append(f"options={json.dumps(ispec['options'], ensure_ascii=False)}")
                    if ispec.get("description"):
                        extra_parts.append(f"desc={ispec['description']}")
                    extra = (", " + ", ".join(extra_parts)) if extra_parts else ""
                    wf_lines.append(f"  - input `{iname}`: type={itype}, {req}{extra}")
            elif info.get("has_workflow_dispatch"):
                wf_lines.append("  - inputs: (无参数)")
    wf_block = "\n".join(wf_lines) if wf_lines else "（仓库默认分支未发现 `.github/workflows/*.{yml,yaml}` 文件）"

    top_entries = repo_context.get("top_level_entries") if isinstance(repo_context, dict) else []
    pkg_files = repo_context.get("packaging_files") if isinstance(repo_context, dict) else []
    prev_block = (
        f"\n## 上一轮草案（基于此与最新补充要求继续修订）\n```json\n{json.dumps(previous_draft, ensure_ascii=False, indent=2)}\n```\n"
        if isinstance(previous_draft, dict) and previous_draft
        else ""
    )
    custom_block = f"\n{custom_system_prompt.strip()}\n" if custom_system_prompt.strip() else ""

    return f"""你是 DevFlow 的**发布方案配置起草工程师（release_designer，全程只读）**。{custom_block}
你的任务是根据用户提供的自然语言需求，结合当前仓库真实文件与已有 `release` 配置，**增量起草**结构化的 `release` 配置补丁（严格 JSON）。

## 项目基本信息
- 项目 ID：`{project.id}`
- 仓库：`{project.repository}`（默认分支：`{project.default_branch}`）
- 技术栈：{project.stack or "未声明"}
- 简介：{project.description or "无"}
- 仓库顶层目录/文件：{", ".join(top_entries) if top_entries else "（未知）"}
- README / 打包与脚本文件：{", ".join(pkg_files) if pkg_files else "（无）"}

## 已预解析的 GitHub Workflows（默认分支 `.github/workflows`）
{wf_block}

## 当前项目已有 `release` 配置（基底）
```json
{json.dumps(existing_release, ensure_ascii=False, indent=2)}
```
{prev_block}
## 用户自然语言需求
{request_text}

## 支持的发布驱动与字段规范
1. `none`：仅合并代码不发布（字段：`type`, `description`）。
2. `github_workflow`：通过 `workflow_dispatch` 触发 GitHub Actions。
   - 必填：`type: "github_workflow"`, `workflow: "<文件名，如 release.yml>"`（必须在 `.github/workflows/` 存在且声明 `workflow_dispatch`）。
   - 可选：`ref`, `sha_input`（必须对应 workflow 中已声明的 string 类型 input，由编排器自动注入 `merged_sha`）, `static_inputs`（固定静态参数字典）, `inputs`（供用户/任务传入的参数 schema，键须与 workflow 的 `workflow_dispatch.inputs` 扣除 `sha_input`/`static_inputs` 后一一对应，且 `required` 与类型严格匹配：`string->string`, `boolean->bool`, `choice->enum` 且 `enum` 属于 workflow `options`, `number->int|float`, `environment->string|enum`）, `verify`（`release_assets`, `artifacts`, `tag_template`, `allow_draft`, `allow_prerelease`）, `irreversible: true/false`, `allow_after_merge: true/false`, `timeout_sec`, `description`。
3. `command`：本地执行命令列表（`commands: [["cmd", "arg1"], ...]`, `env`, `timeout_sec`, `health_checks`, `reload_when_idle_cmd`, `irreversible`, `description`）。
4. `ssh_artifact` / `rayctl_ssh`：构建并经 SSH 上传部署产物（必填：`ssh_host`, `remote_bin`；可选：`ssh_port`, `build_cmd`, `build_env`, `smoke_cmd`, `artifact_name`, `health_checks`, `irreversible: true`, `description`）。

## 硬性纪律（必须严格遵守）
1. **只读探查**：你可以读取仓库文件（如 README、Makefile、scripts、workflow），但**绝不修改任何文件或执行写操作**。
2. **仅输出被提及的方案（增量补丁）**：
   - `release.recipes` 是一个数组，每项为 `{{"name": "<方案名>", "recipe_json": "<单个方案对象的合法 JSON 字符串>"}}`。
   - **只输出本次自然语言明确要求新增或修改的方案**；未提及的已有方案由编排器自动原样保留，不要重复抄写，更不要误删。
   - 仅当用户明确要求删除某个方案时，将其名称放入 `release.delete_recipes`。
   - `release.default` 仅在用户明确要求切换默认方案（或首次需要设定默认方案）时填写方案名，否则填 `null`。
   - `release.allow_after_merge_irreversible` 未提及时填 `null`。
3. **严禁编造外部信息**：
   - 绝不编造不存在的 `workflow` 文件名、`ssh_host` 主机名/IP、`remote_bin` 路径、密钥或高危 shell 命令（禁止 `rm -rf`、`curl|sh`、`sudo`、修改 `~/.ssh`）。
   - 任何拿不准的字段（如未知主机、路径、参数语义、是否自动触发）一律写入 `questions` 询问用户；若关键信息缺失导致无法安全落盘，将 `confidence` 设为 `"low"`。
   - 若用户要求使用某个 GitHub Workflow 但默认分支不存在该文件或未声明 `workflow_dispatch`，必须在 `questions` 中明确建议「另开一个任务编写并合入该 workflow 文件」，且不要伪造配置（`confidence` 设为 `"low"`）。
4. **不可撤回标注**：凡是会创建 GitHub Release / tag 的 `github_workflow`，以及所有 `ssh_artifact` / `rayctl_ssh` 方案，都应标注 `"irreversible": true`。
5. 输出严格符合 Schema 的 JSON（中文描述与提问）。
"""
