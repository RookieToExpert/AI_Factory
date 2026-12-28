"""Feishu multi-bot thread notifier + single WebSocket listener on supervisor.

Architecture:
- ONLY `supervisor` holds a Feishu WebSocket long-connection (via official lark-oapi).
- `dev`, `audit`, and `release` bots are send-only: they post status updates into the
  exact same Feishu thread using their own App ID / Secret (GrokBot-style clarity,
  zero bot-to-bot ping-pong loops).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid

from .config import BotConfig, FeishuConfig

log = logging.getLogger("devflow.feishu")

FEISHU_ORIGIN = "https://open.feishu.cn/open-apis"


def build_feishu_card(text: str, *, title: str = "", template: str = "") -> dict[str, Any]:
    """Build a Feishu Card 2.0 interactive markdown card (supports inline `code`, lists, links, @mentions)."""
    card_markdown = re.sub(r'<at\s+user_id="([^"]+)"\s*>\s*</at>', r"<at id=\1></at>", text)
    if not template:
        if any(marker in text for marker in ("🚀", "✅", "审核通过")):
            template = "green"
        elif any(marker in text for marker in ("🛑", "❌")):
            template = "red"
        elif any(marker in text for marker in ("⚠️", "⏸")):
            template = "orange"
        else:
            template = "blue"
    resolved_title = title.strip()
    if not resolved_title:
        first = re.sub(r"^\s*<at[^>]*>\s*</at>\s*", "", text, count=1).splitlines()[0] if text else "DevFlow"
        resolved_title = re.sub(r"[*`]", "", first).strip()[:60] or "DevFlow"
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default"},
        "header": {"template": template, "title": {"tag": "plain_text", "content": resolved_title}},
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "elements": [{"tag": "markdown", "content": card_markdown}],
        },
    }


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _feishu_api(path: str, body: dict | None = None, token: str | None = None) -> dict:
    """Call Feishu Open API directly (bypassing HTTP proxy for domestic latency/stability)."""
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(
        FEISHU_ORIGIN + path,
        headers=headers,
        data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
    )
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=20) as resp:
            data = json.load(resp)
    except HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        raise RuntimeError(f"Feishu API {path.split('?')[0]} HTTP {exc.code}: {err_body}") from exc
    if data.get("code") != 0:
        raise RuntimeError(f"Feishu API {path.split('?')[0]} error {data.get('code')}: {data.get('msg')}")
    return data


def _split_feishu_chunks(text: str, max_chars: int = 3200) -> list[str]:
    """Split long Feishu text messages cleanly on paragraph/line boundaries."""
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    cur_len = 0

    def _flush() -> None:
        nonlocal current, cur_len
        if current:
            chunks.append("\n".join(current).strip())
            current = []
            cur_len = 0

    for line in text.splitlines():
        if len(line) > max_chars:
            _flush()
            for i in range(0, len(line), max_chars):
                chunks.append(line[i : i + max_chars])
            continue
        add_len = len(line) + (1 if current else 0)
        if cur_len + add_len > max_chars:
            _flush()
        current.append(line)
        cur_len += len(line) + (1 if len(current) > 1 else 0)
    _flush()
    if len(chunks) <= 1:
        return chunks or [text]
    total = len(chunks)
    return [f"({idx}/{total})\n{part}" for idx, part in enumerate(chunks, 1)]


class BotSender:
    """Thread-safe token-caching sender for one Feishu custom bot identity."""

    def __init__(self, bot_cfg: BotConfig) -> None:
        self.cfg = bot_cfg
        self._lock = threading.Lock()
        self._token: str = ""
        self._expires_at: float = 0.0

    def get_token(self) -> str:
        with self._lock:
            now = time.monotonic()
            if self._token and now < self._expires_at:
                return self._token
            app_id, app_secret = self.cfg.load_credentials()
            res = _feishu_api(
                "/auth/v3/tenant_access_token/internal",
                {"app_id": app_id, "app_secret": app_secret},
            )
            self._token = res["tenant_access_token"]
            self._expires_at = now + max(60, int(res.get("expire", 7200)) - 120)
            return self._token

    def reply_thread(self, parent_message_id: str, text: str, dedup_key: str) -> str:
        """Reply inside the task's Feishu thread with idempotent UUID."""
        dedup = str(uuid.uuid5(uuid.NAMESPACE_URL, f"devflow/{self.cfg.role}/{parent_message_id}/{dedup_key}"))
        body = {
            "msg_type": "interactive",
            "uuid": dedup,
            "reply_in_thread": True,
            "content": json.dumps(build_feishu_card(text), ensure_ascii=False),
        }
        try:
            res = _feishu_api(f"/im/v1/messages/{parent_message_id}/reply", body, token=self.get_token())
        except Exception as exc:
            if "230028" in str(exc) or _is_retryable_feishu_error(exc):
                raise
            fallback = dict(body)
            fallback["msg_type"] = "text"
            fallback["content"] = json.dumps({"text": text}, ensure_ascii=False)
            res = _feishu_api(f"/im/v1/messages/{parent_message_id}/reply", fallback, token=self.get_token())
        return res["data"]["message_id"]

    def send_chat(self, chat_id: str, text: str, dedup_key: str) -> str:
        dedup = str(uuid.uuid5(uuid.NAMESPACE_URL, f"devflow/{self.cfg.role}/{chat_id}/{dedup_key}"))
        res = _feishu_api(
            "/im/v1/messages?receive_id_type=chat_id",
            {
                "receive_id": chat_id,
                "msg_type": "text",
                "uuid": dedup,
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            token=self.get_token(),
        )
        return res["data"]["message_id"]


def _is_retryable_feishu_error(exc: Exception) -> bool:
    """Return True for transient network/timeout/429/5xx errors; False for deterministic 4xx/audit rejections."""
    msg = str(exc)
    if "230028" in msg:
        return False
    m = re.search(r"HTTP (\d{3})", msg)
    if m:
        code = int(m.group(1))
        return code == 429 or code >= 500
    return True


class Notifier:
    """High-level multi-bot reporter (or stdout fallback in local CLI mode)."""

    def __init__(self, feishu_cfg: FeishuConfig, enabled: bool = True) -> None:
        self.cfg = feishu_cfg
        self.enabled = enabled
        self._bots: dict[str, BotSender] = {
            role: BotSender(bcfg) for role, bcfg in feishu_cfg.bots.items()
        }

    @property
    def is_verbose(self) -> bool:
        return getattr(self.cfg, "notify_mode", "concise") == "verbose"

    def post(
        self,
        *,
        role: str,
        parent_message_id: str,
        text: str,
        dedup_key: str,
        mention_owner: bool = False,
        fallback_url: str = "",
        verbose_only: bool = False,
    ) -> None:
        if verbose_only and not self.is_verbose:
            return
        prefix = f'<at user_id="{self.cfg.owner_open_id}"></at> ' if mention_owner else ""
        full_text = prefix + text
        if (
            not self.enabled
            or not parent_message_id
            or parent_message_id.startswith(("cli-", "gh-", "web-", "schedule-"))
        ):
            label = self.cfg.bots[role].name if role in self.cfg.bots else role
            print(f"\n[{label}] {text}\n", flush=True)
            return
        sender = self._bots.get(role) or self._bots["supervisor"]
        chunks = _split_feishu_chunks(full_text)
        retry_delays = (1, 3, 6)
        for idx, chunk in enumerate(chunks):
            chunk_key = dedup_key if len(chunks) == 1 else f"{dedup_key}-p{idx + 1}"
            last_exc: Exception | None = None
            for attempt in range(len(retry_delays) + 1):
                try:
                    sender.reply_thread(parent_message_id, chunk, chunk_key)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if attempt < len(retry_delays) and _is_retryable_feishu_error(exc):
                        wait_s = retry_delays[attempt]
                        log.warning(
                            "Transient Feishu send failure as role=%s (part %d/%d, attempt %d/%d): %s; retrying in %ss",
                            role, idx + 1, len(chunks), attempt + 1, len(retry_delays) + 1, exc, wait_s,
                        )
                        time.sleep(wait_s)
                        continue
                    break
            if last_exc is not None:
                log.exception(
                    "Failed to post Feishu message as role=%s (part %d/%d)",
                    role, idx + 1, len(chunks), exc_info=last_exc,
                )
                if "230028" in str(last_exc):
                    try:
                        sender.reply_thread(
                            parent_message_id,
                            f"{prefix}⚠️ 该条详细内容触发了飞书内容审核（code 230028）未能发出；完整内容已保存在本地日志目录，请查看后直接在此回复 `go`、修改意见或 `cancel`。"
                            + (f"\n[打开 Web 控制台查看详情]({fallback_url})" if fallback_url else ""),
                            f"{dedup_key}-audit-fallback",
                        )
                    except Exception:
                        log.exception("Failed to post Feishu 230028 fallback notice as role=%s", role)
                break

    def send_chat(self, chat_id: str, text: str, dedup_key: str, role: str = "supervisor") -> str:
        """Create a top-level chat message and return its Feishu message ID."""
        if not self.enabled:
            print(f"\n[{role}] {text}\n", flush=True)
            return ""
        sender = self._bots.get(role) or self._bots["supervisor"]
        return sender.send_chat(chat_id, text, dedup_key)

    def check_credentials(self) -> dict[str, str]:
        status: dict[str, str] = {}
        for role, sender in self._bots.items():
            try:
                sender.get_token()
                status[role] = "ok"
            except Exception as exc:
                status[role] = f"error: {exc}"
        return status


@dataclass(frozen=True)
class IncomingMessage:
    message_id: str
    chat_id: str
    root_id: str | None
    parent_id: str | None
    thread_id: str | None
    sender_open_id: str
    text: str
    mentioned_bot: bool
    mentioned_roles: tuple[str, ...] = ()
    attachments: tuple[str, ...] = ()
    project_id: str | None = None
    project_locked: bool = False
    resume_stage: str | None = None
    allow_terminal_reopen: bool = True


_AT_PLACEHOLDER = re.compile(r"@_user_\d+\s*")
_IMG_EXT_BY_CT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def extract_image_keys(content_json: str, message_type: str = "text") -> list[str]:
    """Extract deduplicated Feishu image_key values from `image` or `post` messages."""
    try:
        obj = json.loads(content_json or "{}")
    except json.JSONDecodeError:
        return []
    if not isinstance(obj, dict):
        return []
    keys: list[str] = []
    if message_type == "image":
        key = str(obj.get("image_key") or "").strip()
        if key:
            keys.append(key)
        return keys
    if message_type == "post":
        body = obj
        if "content" not in body:
            for locale in ("zh_cn", "en_us", "ja_jp"):
                if isinstance(body.get(locale), dict):
                    body = body[locale]
                    break
        for line_nodes in body.get("content") or []:
            if not isinstance(line_nodes, list):
                continue
            for node in line_nodes:
                if isinstance(node, dict) and node.get("tag") == "img":
                    key = str(node.get("image_key") or "").strip()
                    if key and key not in keys:
                        keys.append(key)
    return keys


def download_message_images(
    sender: BotSender,
    message_id: str,
    image_keys: list[str],
    dest_dir: Path,
    max_bytes: int = 15 * 1024 * 1024,
) -> list[Path]:
    """Download Feishu message image resources locally so vision-capable CLIs can inspect them."""
    if not message_id or not image_keys:
        return []
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_msg = re.sub(r"[^A-Za-z0-9_.-]+", "_", message_id)[:80] or "msg"
    saved: list[Path] = []
    token = sender.get_token()
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    for idx, image_key in enumerate(image_keys[:6], 1):
        try:
            req = Request(
                f"{FEISHU_ORIGIN}/im/v1/messages/{message_id}/resources/{image_key}?type=image",
                headers={"Authorization": f"Bearer {token}"},
            )
            with opener.open(req, timeout=20) as resp:
                ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                raw = resp.read(max_bytes + 1)
            if not raw or len(raw) > max_bytes:
                log.warning("Skipping Feishu image %s (empty or >%d bytes)", image_key, max_bytes)
                continue
            ext = _IMG_EXT_BY_CT.get(ct, ".png")
            out = dest_dir / f"{safe_msg}-{idx}{ext}"
            out.write_bytes(raw)
            saved.append(out.resolve())
        except Exception as exc:
            log.warning("Failed to download Feishu image %s for msg=%s: %s", image_key, message_id, exc)
    return saved


def parse_message_text(content_json: str, message_type: str = "text") -> str:
    try:
        obj = json.loads(content_json or "{}")
    except json.JSONDecodeError:
        return ""
    if message_type == "post":
        # Feishu post payload can be either {"title": ..., "content": [[...]]}
        # or locale-wrapped {"zh_cn": {"title": ..., "content": [[...]]}}
        body = obj
        if "content" not in body:
            for locale in ("zh_cn", "en_us", "ja_jp"):
                if isinstance(body.get(locale), dict):
                    body = body[locale]
                    break
        parts: list[str] = []
        title = str(body.get("title") or "").strip()
        if title:
            parts.append(title)
        for line_nodes in body.get("content") or []:
            if not isinstance(line_nodes, list):
                continue
            line_parts: list[str] = []
            for node in line_nodes:
                if not isinstance(node, dict):
                    continue
                tag = node.get("tag")
                if tag == "text":
                    line_parts.append(str(node.get("text") or ""))
                elif tag == "a":
                    label = str(node.get("text") or "").strip()
                    href = str(node.get("href") or "").strip()
                    if href and href != label:
                        line_parts.append(f"{label} {href}".strip())
                    else:
                        line_parts.append(href or label)
                elif tag == "code_block":
                    line_parts.append(str(node.get("text") or ""))
                elif tag == "img":
                    line_parts.append("[图片]")
            joined = "".join(line_parts).strip()
            if joined:
                parts.append(joined)
        text = "\n".join(parts)
    else:
        text = str(obj.get("text", ""))
    return _AT_PLACEHOLDER.sub("", text).strip()


def _resolve_bot_identities(feishu_cfg: FeishuConfig) -> tuple[dict[str, str], dict[str, str]]:
    """Query Feishu /bot/v3/info once to map each configured bot's real open_id and display name to its role."""
    role_by_open_id: dict[str, str] = {}
    role_by_name: dict[str, str] = {}
    for role, bot_cfg in feishu_cfg.bots.items():
        role_by_name[role.lower()] = role
        if bot_cfg.name:
            role_by_name[bot_cfg.name.lower().lstrip("@").strip()] = role
        try:
            info = _feishu_api("/bot/v3/info", None, token=BotSender(bot_cfg).get_token()).get("bot") or {}
            open_id = str(info.get("open_id") or "").strip()
            app_name = str(info.get("app_name") or "").lstrip("@").strip().lower()
            if open_id:
                role_by_open_id[open_id] = role
            if app_name:
                role_by_name[app_name] = role
        except Exception as exc:
            log.warning("Could not fetch Feishu bot identity for role=%s: %s", role, exc)
    return role_by_open_id, role_by_name


def resolve_mentioned_roles(
    mentions: list[Any],
    role_by_open_id: dict[str, str],
    role_by_name: dict[str, str],
) -> tuple[bool, tuple[str, ...]]:
    """Resolve Feishu message mentions to configured bot roles using open_id first, then display name."""
    mentioned_roles: list[str] = []
    unknown_mention = False
    for mention in mentions or []:
        if isinstance(mention, dict):
            raw_id = mention.get("id") or {}
            open_id = str(raw_id.get("open_id") if isinstance(raw_id, dict) else "").strip()
            raw_name = mention.get("name", "")
        else:
            id_obj = getattr(mention, "id", None)
            open_id = str(getattr(id_obj, "open_id", "") or "").strip()
            raw_name = getattr(mention, "name", "")
        name = str(raw_name or "").lstrip("@").strip().lower()
        role = role_by_open_id.get(open_id) if open_id else None
        if not role and name:
            role = role_by_name.get(name)
        if role:
            if role not in mentioned_roles:
                mentioned_roles.append(role)
        elif not open_id and not name:
            unknown_mention = True
    # When bot open_ids were resolved, match only our bots (ignoring @colleagues).
    # If /bot/v3/info failed at boot (empty open_id map), fall back conservatively to any mention.
    if role_by_open_id:
        mentioned_bot = bool(mentioned_roles) or (bool(mentions) and unknown_mention)
    else:
        mentioned_bot = bool(mentioned_roles) or bool(mentions)
    return mentioned_bot, tuple(mentioned_roles)


def run_supervisor_ws(
    feishu_cfg: FeishuConfig,
    on_message: Callable[[IncomingMessage], None],
    attachments_dir: Path | None = None,
) -> None:
    """Start the single Feishu WebSocket long-connection for `supervisor`."""
    import lark_oapi as lark

    sup_bot = feishu_cfg.bots["supervisor"]
    app_id, app_secret = sup_bot.load_credentials()
    sup_sender = BotSender(sup_bot)
    role_by_open_id, role_by_name = _resolve_bot_identities(feishu_cfg)
    log.info("Resolved %d Feishu bot identities for mention routing", len(role_by_open_id))

    def _handle_p2_message(data: lark.im.v1.P2ImMessageReceiveV1) -> None:
        try:
            event = data.event
            if event is None or event.sender is None or event.message is None:
                return
            # HARD CIRCUIT BREAKER #6: strictly ignore ALL non-human/bot messages
            if getattr(event.sender, "sender_type", "") != "user":
                return
            sender_id = getattr(getattr(event.sender, "sender_id", None), "open_id", "") or ""
            if sender_id != feishu_cfg.owner_open_id:
                log.debug("Ignoring message from non-owner sender")
                return

            msg = event.message
            chat_id = msg.chat_id or ""
            chat_type = getattr(msg, "chat_type", "") or ""
            msg_type = msg.message_type or ""
            mentions = msg.mentions or []
            log.info(
                "Received Feishu msg=%s chat_type=%s msg_type=%s mentions=%d root=%s",
                msg.message_id, chat_type, msg_type, len(mentions), getattr(msg, "root_id", None),
            )
            if feishu_cfg.chat_id and chat_id != feishu_cfg.chat_id:
                log.info("Ignoring message from non-allowlisted chat_id (expected configured group)")
                return
            if msg_type not in ("text", "post", "image"):
                log.info("Ignoring unsupported msg_type=%s", msg_type)
                return

            raw_content = msg.content or "{}"
            text = parse_message_text(raw_content, msg_type)
            saved_attachments: list[Path] = []
            image_keys = extract_image_keys(raw_content, msg_type)
            if image_keys and attachments_dir is not None and msg.message_id:
                saved_attachments = download_message_images(
                    sup_sender, msg.message_id, image_keys, attachments_dir
                )
            if saved_attachments:
                for img_path in saved_attachments:
                    if "[图片]" in text:
                        text = text.replace("[图片]", f"[图片: {img_path}]", 1)
                    else:
                        text = f"{text}\n[图片: {img_path}]".strip()
            elif msg_type == "image" and not text:
                text = "[图片]"
            if not text:
                log.info("Ignoring empty text after parsing msg=%s", msg.message_id)
                return

            mentioned_bot, mentioned_roles = resolve_mentioned_roles(mentions, role_by_open_id, role_by_name)
            incoming = IncomingMessage(
                message_id=msg.message_id or "",
                chat_id=chat_id,
                root_id=getattr(msg, "root_id", None) or None,
                parent_id=getattr(msg, "parent_id", None) or None,
                thread_id=getattr(msg, "thread_id", None) or None,
                sender_open_id=sender_id,
                text=text,
                mentioned_bot=mentioned_bot,
                mentioned_roles=mentioned_roles,
                attachments=tuple(str(p) for p in saved_attachments),
            )
            threading.Thread(
                target=_safe_dispatch,
                args=(on_message, incoming),
                daemon=True,
            ).start()
        except Exception:
            log.exception("Unhandled error parsing Feishu event")

    def _safe_dispatch(fn: Callable[[IncomingMessage], None], msg: IncomingMessage) -> None:
        try:
            fn(msg)
        except Exception:
            log.exception("Unhandled error handling message %s", msg.message_id)

    def _noop_event(_data) -> None:
        return None

    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_handle_p2_message)
        .register_p2_im_message_reaction_created_v1(_noop_event)
        .register_p2_im_message_reaction_deleted_v1(_noop_event)
        .build()
    )
    ws_client = lark.ws.Client(
        app_id,
        app_secret,
        event_handler=handler,
        log_level=lark.LogLevel.INFO,
    )
    log.info("Starting Feishu WebSocket long-connection for supervisor bot...")
    ws_client.start()
