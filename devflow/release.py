"""Project release recipes configuration, instruction extraction, and plan validation."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any

RELEASE_DRIVERS: frozenset[str] = frozenset({
    "none",
    "command",
    "ssh_artifact",
    "rayctl_ssh",
    "github_workflow",
})
RELEASE_INPUT_TYPES: frozenset[str] = frozenset({"string", "bool", "int", "float", "enum"})
RELEASE_TRIGGERS: frozenset[str] = frozenset({"after_merge", "manual", "none"})

_RECIPE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_INPUT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

_RELEASE_HEADING_RE = re.compile(
    r"^\s*#{1,6}\s*(?:发布(?:方式|方案|说明)?|Release(?:\s+(?:Plan|Instructions?|Mode|Strategy))?)\s*[:：]?\s*$",
    re.IGNORECASE,
)
_ANY_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")
_RELEASE_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:发布方式|发布方案|发布说明|发布|Release(?:\s+(?:Plan|Mode|Instructions?))?)\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ReleaseInputSpec:
    name: str
    type: str = "string"
    required: bool = False
    default: Any = None
    pattern: str | None = None
    enum: tuple[Any, ...] = ()
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": self.type,
            "required": self.required,
        }
        if self.default is not None:
            out["default"] = self.default
        if self.pattern:
            out["pattern"] = self.pattern
        if self.enum:
            out["enum"] = list(self.enum)
        if self.description:
            out["description"] = self.description
        return out


@dataclass(frozen=True)
class ReleaseVerifyConfig:
    release_assets: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    tag_template: str = ""
    allow_draft: bool = False
    allow_prerelease: bool = True
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def has_checks(self) -> bool:
        return bool(self.release_assets or self.artifacts)


@dataclass(frozen=True)
class ReleaseRecipeConfig:
    name: str
    type: str = "none"
    description: str = ""
    inputs: dict[str, ReleaseInputSpec] = field(default_factory=dict)
    verify: ReleaseVerifyConfig = field(default_factory=ReleaseVerifyConfig)
    irreversible: bool = False
    allow_after_merge: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def allows_after_merge(self, project_default_allow: bool = False) -> bool:
        if not self.irreversible:
            return True
        if self.allow_after_merge is not None:
            return bool(self.allow_after_merge)
        return bool(project_default_allow)


@dataclass(frozen=True)
class ProjectReleaseConfig:
    default: str
    recipes: dict[str, ReleaseRecipeConfig]
    allow_after_merge_irreversible: bool = False
    is_legacy: bool = False

    def get_recipe(self, name: str | None) -> ReleaseRecipeConfig | None:
        if not name:
            return None
        return self.recipes.get(name)

    @property
    def default_recipe(self) -> ReleaseRecipeConfig:
        return self.recipes[self.default]


@dataclass(frozen=True)
class ReleasePlanValidation:
    ok: bool
    release_plan: dict[str, Any] | None
    question: str = ""
    reason: str = ""
    forced_manual: bool = False


def _coerce_input_value(spec: ReleaseInputSpec, value: Any) -> tuple[bool, Any, str]:
    """Deterministically validate and coerce one parameter value against ReleaseInputSpec."""
    itype = spec.type
    if isinstance(value, (dict, list)):
        return False, None, f"参数 `{spec.name}` 类型非法（期望 `{itype}`，收到集合类型）"

    if itype == "bool":
        if isinstance(value, bool):
            coerced: Any = value
        elif isinstance(value, str):
            low = value.strip().lower()
            if low in {"true", "1", "yes", "y", "on"}:
                coerced = True
            elif low in {"false", "0", "no", "n", "off"}:
                coerced = False
            else:
                return False, None, f"参数 `{spec.name}` 必须是布尔值（true/false），当前为 `{value}`"
        else:
            return False, None, f"参数 `{spec.name}` 必须是布尔值（true/false），当前为 `{value}`"
    elif itype == "int":
        if isinstance(value, bool):
            return False, None, f"参数 `{spec.name}` 必须是整数，不能为布尔值"
        if isinstance(value, int):
            coerced = value
        elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            coerced = int(value.strip())
        else:
            return False, None, f"参数 `{spec.name}` 必须是整数，当前为 `{value}`"
    elif itype == "float":
        if isinstance(value, bool):
            return False, None, f"参数 `{spec.name}` 必须是浮点数，不能为布尔值"
        if isinstance(value, (int, float)):
            coerced = float(value)
        elif isinstance(value, str):
            try:
                coerced = float(value.strip())
            except ValueError:
                return False, None, f"参数 `{spec.name}` 必须是数字，当前为 `{value}`"
        else:
            return False, None, f"参数 `{spec.name}` 必须是数字，当前为 `{value}`"
        if math.isnan(coerced) or math.isinf(coerced):
            return False, None, f"参数 `{spec.name}` 不能为 NaN/Inf"
    elif itype == "enum":
        if not spec.enum:
            return False, None, f"参数 `{spec.name}` 枚举定义为空"
        matched = None
        found = False
        val_str = str(value).strip() if isinstance(value, str) else value
        for item in spec.enum:
            if value == item or (isinstance(value, str) and str(item) == val_str):
                matched = item
                found = True
                break
        if not found:
            allowed = ", ".join(str(x) for x in spec.enum)
            return False, None, f"参数 `{spec.name}` 值 `{value}` 不在允许枚举中（可选：{allowed}）"
        coerced = matched
    else:  # string
        coerced = str(value).strip()
        if spec.required and not coerced:
            return False, None, f"必填参数 `{spec.name}` 不能为空"
        if spec.pattern:
            if not re.fullmatch(spec.pattern, coerced):
                return False, None, f"参数 `{spec.name}` 值 `{coerced}` 不符合格式要求 `{spec.pattern}`"

    if spec.enum and itype != "enum":
        if coerced not in spec.enum and str(coerced) not in [str(x) for x in spec.enum]:
            allowed = ", ".join(str(x) for x in spec.enum)
            return False, None, f"参数 `{spec.name}` 值 `{coerced}` 不在允许范围中（可选：{allowed}）"

    return True, coerced, ""


def _parse_input_spec(name: str, raw: Any, *, strict: bool = False) -> ReleaseInputSpec:
    if not _INPUT_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid release input name: {name!r}")
    if not isinstance(raw, dict):
        raise ValueError(f"release input '{name}' must be a mapping")
    itype = str(raw.get("type", "string")).strip().lower() or "string"
    if itype not in RELEASE_INPUT_TYPES:
        raise ValueError(f"release input '{name}' has unsupported type: {itype!r}")
    required = bool(raw.get("required", False))
    description = str(raw.get("description", "") or "").strip()

    pattern_raw = raw.get("pattern")
    pattern: str | None = None
    if pattern_raw is not None and str(pattern_raw).strip():
        pattern = str(pattern_raw)
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"release input '{name}' has invalid regex pattern: {exc}") from exc

    enum_raw = raw.get("enum")
    enum_tuple: tuple[Any, ...] = ()
    if enum_raw is not None:
        if not isinstance(enum_raw, (list, tuple)) or not enum_raw:
            raise ValueError(f"release input '{name}' enum must be a non-empty list")
        enum_tuple = tuple(enum_raw)
    elif itype == "enum":
        raise ValueError(f"release input '{name}' with type 'enum' requires a non-empty enum list")

    default_val = raw.get("default")
    spec = ReleaseInputSpec(
        name=name,
        type=itype,
        required=required,
        default=default_val,
        pattern=pattern,
        enum=enum_tuple,
        description=description,
    )
    if default_val is not None:
        ok, coerced, err = _coerce_input_value(spec, default_val)
        if not ok:
            if strict:
                raise ValueError(f"release input '{name}' default is invalid: {err}")
        else:
            spec = ReleaseInputSpec(
                name=name,
                type=itype,
                required=required,
                default=coerced,
                pattern=pattern,
                enum=enum_tuple,
                description=description,
            )
    return spec


def _parse_verify_config(raw: Any, *, strict: bool = False) -> ReleaseVerifyConfig:
    if raw is None:
        return ReleaseVerifyConfig()
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("release verify must be a mapping")
        return ReleaseVerifyConfig()

    def _str_list(key: str) -> tuple[str, ...]:
        val = raw.get(key)
        if val is None:
            return ()
        if not isinstance(val, (list, tuple)) or not all(isinstance(x, str) for x in val):
            if strict:
                raise ValueError(f"release verify.{key} must be a list of strings")
            return ()
        return tuple(x.strip() for x in val if x.strip())

    return ReleaseVerifyConfig(
        release_assets=_str_list("release_assets"),
        artifacts=_str_list("artifacts"),
        tag_template=str(raw.get("tag_template", "") or "").strip(),
        allow_draft=bool(raw.get("allow_draft", False)),
        allow_prerelease=bool(raw.get("allow_prerelease", True)),
        raw=dict(raw),
    )


def _parse_recipe(name: str, raw: Any, *, strict: bool = False) -> ReleaseRecipeConfig:
    if strict and not _RECIPE_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid release recipe name: {name!r}")
    if not isinstance(raw, dict):
        raise ValueError(f"release recipe '{name}' must be a mapping")
    rtype = str(raw.get("type", "none")).strip() or "none"
    if strict and rtype not in RELEASE_DRIVERS:
        raise ValueError(f"release recipe '{name}' has unsupported type: {rtype!r}")
    if strict and rtype == "github_workflow":
        wf = str(raw.get("workflow", "") or "").strip()
        if not wf:
            raise ValueError(f"release recipe '{name}' (github_workflow) requires 'workflow'")
    for int_key in ("timeout_sec", "poll_interval_sec", "fail_log_lines"):
        if int_key in raw and raw[int_key] is not None:
            try:
                ival = int(raw[int_key])
            except (TypeError, ValueError) as exc:
                if strict:
                    raise ValueError(f"release recipe '{name}'.{int_key} must be an integer") from exc
                ival = 1
            if strict and ival <= 0:
                raise ValueError(f"release recipe '{name}'.{int_key} must be > 0")

    raw_inputs = raw.get("inputs")
    parsed_inputs: dict[str, ReleaseInputSpec] = {}
    if raw_inputs is not None:
        if not isinstance(raw_inputs, dict):
            if strict:
                raise ValueError(f"release recipe '{name}'.inputs must be a mapping")
        else:
            for k, v in raw_inputs.items():
                parsed_inputs[str(k)] = _parse_input_spec(str(k), v, strict=strict)

    verify_cfg = _parse_verify_config(raw.get("verify"), strict=strict)
    allow_after = raw.get("allow_after_merge")
    allow_after_bool = bool(allow_after) if allow_after is not None else None
    return ReleaseRecipeConfig(
        name=name,
        type=rtype,
        description=str(raw.get("description", "") or "").strip(),
        inputs=parsed_inputs,
        verify=verify_cfg,
        irreversible=bool(raw.get("irreversible", False)),
        allow_after_merge=allow_after_bool,
        raw={**raw, "type": rtype},
    )


def validate_release_config_dict(raw: Any) -> dict[str, Any]:
    """Validate and return a clean serializable `release` config dictionary for persistence."""
    if not isinstance(raw, dict):
        raise ValueError("release must be a mapping")
    recipes_raw = raw.get("recipes")
    if not isinstance(recipes_raw, dict) or not recipes_raw:
        raise ValueError("release.recipes must be a non-empty mapping")

    cleaned_recipes: dict[str, dict[str, Any]] = {}
    for rname, rcfg in recipes_raw.items():
        name_str = str(rname).strip()
        parsed = _parse_recipe(name_str, rcfg, strict=True)
        entry = dict(parsed.raw)
        entry["type"] = parsed.type
        if parsed.description:
            entry["description"] = parsed.description
        if parsed.inputs:
            entry["inputs"] = {k: v.to_dict() for k, v in parsed.inputs.items()}
        elif "inputs" in entry and not entry["inputs"]:
            entry.pop("inputs", None)
        cleaned_recipes[name_str] = entry

    default_name = str(raw.get("default", "") or "").strip()
    if not default_name or default_name not in cleaned_recipes:
        raise ValueError(
            f"release.default ({default_name!r}) must reference a recipe in release.recipes "
            f"({', '.join(cleaned_recipes.keys())})"
        )

    out: dict[str, Any] = {
        "default": default_name,
        "recipes": cleaned_recipes,
    }
    if "allow_after_merge_irreversible" in raw and raw["allow_after_merge_irreversible"] is not None:
        out["allow_after_merge_irreversible"] = bool(raw["allow_after_merge_irreversible"])
    return out


def normalize_project_release_and_deploy(
    release_raw: Any,
    deploy_raw: Any,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Normalize project `release` and `deploy` fields.

    Returns `(release_dict, deploy_compat_dict, has_explicit_release)`.
    """
    if isinstance(release_raw, dict) and release_raw.get("recipes"):
        recipes_in = release_raw.get("recipes") or {}
        recipes_out = {
            str(k): ({**v, "type": str(v.get("type", "none") or "none")} if isinstance(v, dict) else {"type": "none"})
            for k, v in recipes_in.items()
        }
        default_name = str(release_raw.get("default") or "").strip()
        if not default_name or default_name not in recipes_out:
            default_name = next(iter(recipes_out.keys()))
        norm_release: dict[str, Any] = {
            "default": default_name,
            "recipes": recipes_out,
        }
        if "allow_after_merge_irreversible" in release_raw:
            norm_release["allow_after_merge_irreversible"] = bool(release_raw["allow_after_merge_irreversible"])
        default_recipe = dict(recipes_out[default_name])
        return norm_release, default_recipe, True

    deploy_dict = dict(deploy_raw) if isinstance(deploy_raw, dict) and deploy_raw else {"type": "none"}
    deploy_dict.setdefault("type", "none")
    mapped_release = {
        "default": "legacy",
        "recipes": {
            "legacy": dict(deploy_dict),
        },
    }
    return mapped_release, deploy_dict, False


def get_project_release_config(project: Any) -> ProjectReleaseConfig:
    """Build structured ProjectReleaseConfig from a ProjectConfig instance."""
    has_explicit = bool(getattr(project, "has_explicit_release", False))
    raw_release = getattr(project, "release", None)
    raw_deploy = getattr(project, "deploy", None)
    if not isinstance(raw_release, dict) or not raw_release.get("recipes"):
        raw_release, _, has_explicit = normalize_project_release_and_deploy(raw_release, raw_deploy)
    recipes_raw = raw_release.get("recipes") or {}
    recipes: dict[str, ReleaseRecipeConfig] = {}
    for name, rcfg in recipes_raw.items():
        recipes[str(name)] = _parse_recipe(str(name), rcfg if isinstance(rcfg, dict) else {"type": "none"}, strict=False)
    if not recipes:
        recipes["legacy"] = _parse_recipe("legacy", {"type": "none"}, strict=False)
    default_name = str(raw_release.get("default") or "").strip()
    if default_name not in recipes:
        default_name = next(iter(recipes.keys()))
    return ProjectReleaseConfig(
        default=default_name,
        recipes=recipes,
        allow_after_merge_irreversible=bool(raw_release.get("allow_after_merge_irreversible", False)),
        is_legacy=not has_explicit,
    )


def strip_fenced_code_blocks(text: str) -> str:
    """Remove Markdown fenced code blocks (``` and ~~~) line-by-line so examples are never matched."""
    if not text:
        return ""
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if not in_fence:
            m = re.match(r"^(`{3,}|~{3,})", stripped)
            if m:
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                continue
            out.append(line)
        else:
            m_close = re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped)
            if m_close:
                in_fence = False
                fence_char = ""
                fence_len = 0
    return "\n".join(out)


def extract_release_instruction(raw_text: str | None) -> str:
    """Extract release instructions from Feishu, GitHub Issue, or Web text while skipping fenced code blocks."""
    if not raw_text:
        return ""
    cleaned = strip_fenced_code_blocks(str(raw_text))
    if not cleaned.strip():
        return ""

    lines = cleaned.splitlines()
    fragments: list[str] = []
    seen: set[str] = set()

    def _add(frag: str) -> None:
        val = frag.strip()
        if val and val not in seen:
            seen.add(val)
            fragments.append(val)

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if _RELEASE_HEADING_RE.match(line):
            section_lines: list[str] = []
            j = i + 1
            while j < n and not _ANY_HEADING_RE.match(lines[j]):
                s = lines[j].strip()
                if s:
                    section_lines.append(s)
                j += 1
            if section_lines:
                _add("\n".join(section_lines))
            i = j
            continue

        m = _RELEASE_LINE_RE.match(line)
        if m:
            _add(m.group(1))
        i += 1

    return "\n".join(fragments).strip()


def normalize_release_params(raw_params: Any) -> tuple[bool, dict[str, Any], str]:
    """Accept either [{key, value}] array (PLAN_SCHEMA) or dict and return a flat dict."""
    if raw_params is None:
        return True, {}, ""
    if isinstance(raw_params, dict):
        return True, {str(k).strip(): v for k, v in raw_params.items() if str(k).strip()}, ""
    if isinstance(raw_params, list):
        out: dict[str, Any] = {}
        for idx, item in enumerate(raw_params):
            if not isinstance(item, dict):
                return False, {}, f"release_plan.params[{idx}] 必须是对象"
            key = str(item.get("key") if "key" in item else item.get("name", "")).strip()
            if not key:
                return False, {}, f"release_plan.params[{idx}] 缺少参数名 `key`"
            if key in out:
                return False, {}, f"release_plan.params 中存在重复参数 `{key}`"
            out[key] = item.get("value", "")
        return True, out, ""
    return False, {}, "release_plan.params 必须是对象或键值数组"


def _format_recipe_catalog_brief(rel_cfg: ProjectReleaseConfig) -> str:
    lines: list[str] = []
    for name, recipe in rel_cfg.recipes.items():
        default_mark = "（默认）" if name == rel_cfg.default else ""
        irrev_mark = " [不可撤回]" if recipe.irreversible else ""
        desc = f" — {recipe.description}" if recipe.description else ""
        inputs_desc = ""
        if recipe.inputs:
            parts = []
            for iname, spec in recipe.inputs.items():
                req = "必填" if spec.required else f"默认={spec.default}"
                extra = f", 正则=`{spec.pattern}`" if spec.pattern else ""
                if spec.enum:
                    extra += f", 可选={list(spec.enum)}"
                parts.append(f"`{iname}`({spec.type}, {req}{extra})")
            inputs_desc = "；参数：" + "、".join(parts)
        lines.append(f"- `{name}`{default_mark} (`{recipe.type}`){irrev_mark}{desc}{inputs_desc}")
    return "\n".join(lines)


def synthesize_default_release_plan(
    project: Any,
    *,
    source_text: str = "",
) -> dict[str, Any]:
    """Synthesize a safe default release_plan from project config (used for legacy/existing tasks)."""
    rel_cfg = get_project_release_config(project)
    recipe = rel_cfg.default_recipe
    params: dict[str, Any] = {}
    for name, spec in recipe.inputs.items():
        if spec.default is not None:
            params[name] = spec.default

    forced_manual = False
    if recipe.irreversible and not recipe.allows_after_merge(rel_cfg.allow_after_merge_irreversible):
        trigger = "manual"
        forced_manual = True
    else:
        trigger = "after_merge"

    return {
        "recipe": recipe.name,
        "trigger": trigger,
        "params": params,
        "source_text": source_text,
        "confidence": "high",
        "irreversible": recipe.irreversible,
        "forced_manual": forced_manual,
    }


def _find_none_recipe_name(rel_cfg: ProjectReleaseConfig) -> str:
    for name, recipe in rel_cfg.recipes.items():
        if recipe.type == "none":
            return name
    return rel_cfg.default


def validate_release_plan(
    project: Any,
    raw_release_plan: Any,
    *,
    release_text: str = "",
) -> ReleasePlanValidation:
    """Deterministically validate Plan's `release_plan` against project recipes & input schemas."""
    rel_cfg = get_project_release_config(project)
    catalog_md = _format_recipe_catalog_brief(rel_cfg)

    if raw_release_plan is None or (isinstance(raw_release_plan, dict) and not raw_release_plan):
        if release_text.strip():
            return ReleasePlanValidation(
                ok=False,
                release_plan=None,
                reason="missing_release_plan",
                question=(
                    f"检测到发布说明（`{release_text.strip()[:160]}`），但方案未生成 `release_plan`。\n"
                    f"请确认本次发布方案与参数（或回复 `只合并` / `这次不发了`）：\n{catalog_md}"
                ),
            )
        default_rp = synthesize_default_release_plan(project, source_text="")
        # If the default recipe has required inputs without defaults, still ask user
        missing_req = [
            f"`{n}`" for n, s in rel_cfg.default_recipe.inputs.items() if s.required and s.default is None
        ]
        if missing_req:
            return ReleasePlanValidation(
                ok=False,
                release_plan=None,
                reason="missing_required_default_inputs",
                question=(
                    f"项目 `{project.id}` 默认发布方案 `{rel_cfg.default}` 缺少必填参数："
                    f"{', '.join(missing_req)}。\n请补充对应参数，或回复 `只合并` 跳过本次发布：\n{catalog_md}"
                ),
            )
        return ReleasePlanValidation(
            ok=True,
            release_plan=default_rp,
            forced_manual=bool(default_rp.get("forced_manual")),
        )

    if not isinstance(raw_release_plan, dict):
        return ReleasePlanValidation(
            ok=False,
            release_plan=None,
            reason="invalid_release_plan_type",
            question=f"方案中的 `release_plan` 格式非法。请确认本次发布方案：\n{catalog_md}",
        )

    recipe_name = str(raw_release_plan.get("recipe") or "").strip()
    trigger = str(raw_release_plan.get("trigger") or "").strip().lower()
    confidence = str(raw_release_plan.get("confidence") or "high").strip().lower()
    source_text = str(raw_release_plan.get("source_text") or release_text or "").strip()

    if confidence == "low":
        hint_recipe = f"（模型候选：`{recipe_name}`）" if recipe_name else ""
        return ReleasePlanValidation(
            ok=False,
            release_plan=None,
            reason="low_confidence",
            question=(
                f"发布计划置信度较低{hint_recipe}，为避免猜错参数或误触发发布已暂停确认。\n"
                + (f"- 原始发布说明：{source_text}\n" if source_text else "")
                + f"- 当前项目已登记发布方案：\n{catalog_md}\n\n"
                "请明确回复要使用的发布方案与参数（或回复 `只合并` / `这次不发了` 跳过发布）。"
            ),
        )

    if trigger not in RELEASE_TRIGGERS:
        return ReleasePlanValidation(
            ok=False,
            release_plan=None,
            reason="invalid_trigger",
            question=(
                f"发布触发时机 `{trigger or '(空)'}` 非法（仅支持 `after_merge` / `manual` / `none`）。\n"
                f"请确认本次发布方案与触发方式：\n{catalog_md}"
            ),
        )

    ok_params, raw_params_dict, param_parse_err = normalize_release_params(raw_release_plan.get("params"))
    if not ok_params:
        return ReleasePlanValidation(
            ok=False,
            release_plan=None,
            reason="invalid_params_structure",
            question=f"发布参数结构非法：{param_parse_err}。\n请确认参数后重试：\n{catalog_md}",
        )

    if trigger == "none":
        resolved_name = recipe_name if recipe_name in rel_cfg.recipes else _find_none_recipe_name(rel_cfg)
        return ReleasePlanValidation(
            ok=True,
            release_plan={
                "recipe": resolved_name,
                "trigger": "none",
                "params": {},
                "source_text": source_text,
                "confidence": "high",
                "irreversible": False,
                "forced_manual": False,
            },
        )

    recipe = rel_cfg.get_recipe(recipe_name)
    if recipe is None:
        return ReleasePlanValidation(
            ok=False,
            release_plan=None,
            reason="unknown_recipe",
            question=(
                f"当前项目 `{project.id}` 未登记名为 `{recipe_name or '(未指定)'}` 的发布方案，"
                "现有发布方案无法覆盖该发布诉求。\n"
                f"- 已登记发布方案：\n{catalog_md}\n\n"
                "建议：**单独新建一个任务**编写对应发布脚本/workflow 并在项目配置中登记新的 release recipe"
                "（按普通代码走审核合并）；\n"
                "当前任务你可以：\n"
                "1. 回复 `只合并` / `这次不发了` 退回仅合并代码；\n"
                "2. 回复改用上述已登记方案并给出所需参数；\n"
                "3. 或先暂停，待新 recipe 登记完成后再继续。"
            ),
        )

    # Validate parameters strictly against recipe.inputs
    errors: list[str] = []
    coerced_params: dict[str, Any] = {}

    extra_keys = sorted(k for k in raw_params_dict if k not in recipe.inputs)
    if extra_keys:
        allowed_keys = ", ".join(f"`{k}`" for k in recipe.inputs) or "（无参数）"
        errors.append(
            f"包含未声明的多余参数：{', '.join(f'`{k}`' for k in extra_keys)}（方案 `{recipe.name}` 允许的参数：{allowed_keys}）"
        )

    for input_name, spec in recipe.inputs.items():
        provided = input_name in raw_params_dict and raw_params_dict[input_name] is not None
        raw_val = raw_params_dict.get(input_name)
        if provided and isinstance(raw_val, str) and raw_val.strip() == "":
            provided = False
        if not provided:
            if spec.default is not None:
                coerced_params[input_name] = spec.default
            elif spec.required:
                detail = f"（{spec.description}）" if spec.description else ""
                if spec.pattern:
                    detail += f"，格式 `{spec.pattern}`"
                if spec.enum:
                    detail += f"，可选 {list(spec.enum)}"
                errors.append(f"缺少必填参数 `{input_name}`{detail}")
            continue
        ok_val, coerced, err = _coerce_input_value(spec, raw_val)
        if not ok_val:
            errors.append(err)
        else:
            coerced_params[input_name] = coerced

    if errors:
        err_lines = "\n".join(f"- {e}" for e in errors)
        return ReleasePlanValidation(
            ok=False,
            release_plan=None,
            reason="invalid_params",
            question=(
                f"发布方案 `{recipe.name}` 参数校验未通过：\n{err_lines}\n\n"
                f"方案定义：\n{catalog_md}\n\n"
                "请直接回复补充/修正后的参数，或回复 `只合并` / `这次不发了` 跳过本次发布。"
            ),
        )

    forced_manual = False
    effective_trigger = trigger
    if recipe.irreversible and effective_trigger == "after_merge":
        if not recipe.allows_after_merge(rel_cfg.allow_after_merge_irreversible):
            effective_trigger = "manual"
            forced_manual = True

    return ReleasePlanValidation(
        ok=True,
        release_plan={
            "recipe": recipe.name,
            "trigger": effective_trigger,
            "params": coerced_params,
            "source_text": source_text,
            "confidence": "high",
            "irreversible": recipe.irreversible,
            "forced_manual": forced_manual,
        },
        forced_manual=forced_manual,
    )


def resolve_effective_release_plan(
    project: Any,
    plan: dict[str, Any] | None,
) -> dict[str, Any]:
    """Resolve the release_plan to execute at merge time (with fallback for pre-upgrade tasks)."""
    if isinstance(plan, dict):
        rp = plan.get("release_plan")
        if isinstance(rp, dict) and rp.get("trigger") in RELEASE_TRIGGERS:
            rel_cfg = get_project_release_config(project)
            recipe_name = str(rp.get("recipe") or "").strip()
            trigger = str(rp.get("trigger") or "after_merge").strip().lower()
            ok_p, params_dict, _ = normalize_release_params(rp.get("params"))
            params = params_dict if ok_p else {}
            recipe = rel_cfg.get_recipe(recipe_name)
            forced_manual = bool(rp.get("forced_manual", False))
            irreversible = bool(recipe.irreversible) if recipe is not None else bool(rp.get("irreversible", False))
            if recipe is not None and recipe.irreversible and trigger == "after_merge":
                if not recipe.allows_after_merge(rel_cfg.allow_after_merge_irreversible):
                    trigger = "manual"
                    forced_manual = True
            return {
                "recipe": recipe_name or rel_cfg.default,
                "trigger": trigger,
                "params": params,
                "source_text": str(rp.get("source_text") or ""),
                "confidence": str(rp.get("confidence") or "high"),
                "irreversible": irreversible,
                "forced_manual": forced_manual,
            }
    return synthesize_default_release_plan(project)


def format_recipes_for_prompt(cfg: Any, project_hint: str | None) -> str:
    """Render registered project release recipes into a prompt section for Supervisor planning."""
    projects = getattr(cfg, "projects", {}) or {}
    if not projects:
        return ""
    if project_hint and project_hint in projects:
        targets = [(project_hint, projects[project_hint])]
    else:
        targets = list(projects.items())

    sections: list[str] = []
    for pid, proj in targets:
        rel_cfg = get_project_release_config(proj)
        lines = [f"### 项目 `{pid}` 发布方案（默认：`{rel_cfg.default}`）"]
        for name, recipe in rel_cfg.recipes.items():
            flags = [f"type={recipe.type}"]
            if name == rel_cfg.default:
                flags.append("default")
            if recipe.irreversible:
                if recipe.allows_after_merge(rel_cfg.allow_after_merge_irreversible):
                    flags.append("irreversible=true(allow_after_merge=true)")
                else:
                    flags.append("irreversible=true(默认强制 manual)")
            desc = f"：{recipe.description}" if recipe.description else ""
            lines.append(f"- `{name}` ({', '.join(flags)}){desc}")
            if recipe.inputs:
                for iname, spec in recipe.inputs.items():
                    meta = [spec.type, "required" if spec.required else f"default={spec.default!r}"]
                    if spec.pattern:
                        meta.append(f"pattern={spec.pattern}")
                    if spec.enum:
                        meta.append(f"enum={list(spec.enum)}")
                    idesc = f" — {spec.description}" if spec.description else ""
                    lines.append(f"    - 参数 `{iname}` ({', '.join(meta)}){idesc}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def format_release_plan_markdown(
    project: Any | None,
    release_plan: dict[str, Any] | None,
    *,
    brief: bool = False,
) -> str:
    """Format release_plan cleanly for Feishu cards and plan.md."""
    if not isinstance(release_plan, dict) or not release_plan:
        return ""
    recipe_name = str(release_plan.get("recipe") or "").strip()
    trigger = str(release_plan.get("trigger") or "after_merge").strip().lower()
    params = release_plan.get("params") if isinstance(release_plan.get("params"), dict) else {}
    irreversible = bool(release_plan.get("irreversible", False))
    forced_manual = bool(release_plan.get("forced_manual", False))

    recipe_type = ""
    recipe_desc = ""
    if project is not None:
        rel_cfg = get_project_release_config(project)
        rcfg = rel_cfg.get_recipe(recipe_name)
        if rcfg is not None:
            recipe_type = rcfg.type
            recipe_desc = rcfg.description
            irreversible = rcfg.irreversible

    trigger_label = {
        "after_merge": "合并后自动执行 (`after_merge`)",
        "manual": "合并后等待人工回复 `release` 执行 (`manual`)",
        "none": "仅合并代码，不执行发布 (`none`)",
    }.get(trigger, trigger)
    if forced_manual:
        trigger_label += "（不可撤回方案默认保护为手动触发）"

    params_str = json.dumps(params, ensure_ascii=False) if params else "（无）"
    irrev_str = "是（不可撤回）" if irreversible else "否"

    if brief:
        parts = [f"方案 `{recipe_name or '-'}`" + (f" ({recipe_type})" if recipe_type else "")]
        if params:
            parts.append(f"参数 `{params_str}`")
        parts.append(f"触发：{trigger_label}")
        if irreversible:
            parts.append("不可撤回")
        return "\n🚀 **发布计划**：" + " · ".join(parts)

    lines = [
        "\n\n🚀 **发布计划**：",
        f"- **发布方案**：`{recipe_name or '-'}`"
        + (f"（`{recipe_type}`" + (f" · {recipe_desc}" if recipe_desc else "") + "）" if recipe_type else ""),
        f"- **发布参数**：`{params_str}`",
        f"- **触发时机**：{trigger_label}",
        f"- **不可撤回**：{irrev_str}",
    ]
    source_text = str(release_plan.get("source_text") or "").strip()
    if source_text:
        lines.append(f"- **发布说明来源**：{source_text}")
    return "\n".join(lines)
