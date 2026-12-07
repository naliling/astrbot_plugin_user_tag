import asyncio
import copy
import functools
import json
import os
import re
import time
import traceback
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger, AstrBotConfig
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Star, Context

from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from . import texts
from .persona_scope import (
    PERSONA_ID_PREFIX,
    UNRESOLVED_SCOPE,
    PersonaResolver,
    is_persona_scope,
    legacy_scope,
    scope_label,
)
from .profiles import (
    ALIASES,
    ALL_TRAITS,
    CATEGORY_BLURBS,
    CATEGORY_ORDER,
    CUSTOM_CORE,
    DEPRECATED,
    DIAL_LABELS,
    DIAL_OPTIONS,
    MAX_CORE_LEN,
    MAX_PRIMARY_LEN,
    MAX_SETTING,
    MAX_TRAITS,
    POPULAR,
    PRESETS,
    SETTING_TAGS,
    TRAIT_GROUPS,
    custom_profile,
    core_text,
    dials_text,
    is_roleplay,
    normalize_profile,
    profile_from_name,
    profile_traits_text,
    relation_category,
)
from .relcore import SOURCE_LABELS, RelCore, category_range, phase_of
from .relexport import CoreStateExporter

try:
    from .panel_api import PanelApi
except Exception as _panel_error:  # pragma: no cover - 老版本框架
    PanelApi = None
    _PANEL_IMPORT_ERROR = str(_panel_error)
else:
    _PANEL_IMPORT_ERROR = ""

try:
    from astrbot.core.provider.entities import ProviderRequest
    from astrbot.core.agent.message import TextPart
except Exception as e:
    logger.error(f"[关系插件] 导入失败:{e}")
    raise

try:
    from astrbot.api.message_components import At
except Exception as e:
    logger.warning(f"[关系插件] At 组件导入失败，管理员代管不可用:{e}")
    At = None

try:
    from astrbot.api.event.filter import CustomFilter
except Exception:
    CustomFilter = None
try:
    from astrbot.api.event.filter import GreedyStr
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr
    except Exception:
        GreedyStr = str
        GREEDY_STR = False
        logger.error(
            "[关系插件] 找不到 GreedyStr，带空格的自定义关系名会被截断成第一段。"
        )
    else:
        GREEDY_STR = True
else:
    GREEDY_STR = True

logger.info("[关系插件] main.py 已加载")

DATA_VERSION = 5
MAX_RELATION_LEN = 24
MAX_NOTE_LEN = 60
MAX_HINT_LEN = 200
MAX_HINT_LEN_RP = 220
PENDING_TTL = 600
TEMP_TTL = 12 * 3600
MAX_TEMP_SESSIONS = 200
UNDO_TTL = 600

# 主关系表：名称 -> (分类, 是否演绎向, 关系核心)
RELATIONS: Dict[str, Tuple[str, bool, str]] = {
    name: (str(item.get("category", "")), bool(item.get("roleplay", False)), str(item.get("core", "")))
    for name, item in PRESETS.items()
}

CATEGORY_NAMES: Dict[str, List[str]] = {
    category: [name for name, item in PRESETS.items() if item.get("category") == category]
    for category, _ in CATEGORY_BLURBS
}

HELP_TEXT = texts.HELP
GROUP_HELP = texts.GROUP_HELP
SESSION_DENIED_TEXT = texts.SESSION_DENIED
DENIED_TOOL = texts.DENIED_TOOL


# ==============================
# 基础清洗 / 预设解析
# ==============================

def clean_relation_name(text: Any) -> str:
    raw = str(text or "").replace("\n", " ").replace("\r", " ")
    raw = raw.strip().strip(" \t　:：,，、;；。")
    raw = re.sub(r"[<>]", "", raw)
    raw = re.sub(r"^@\S+[\s,，]*", "", raw)
    return raw.strip()


def is_preset(name: str) -> bool:
    return clean_relation_name(name) in RELATIONS


def names_of_category(category: str) -> List[str]:
    return list(CATEGORY_NAMES.get(category, []))


def relation_desc(name: str) -> str:
    item = RELATIONS.get(clean_relation_name(name))
    return item[2] if item else ""


def group_by_category(names: List[str]) -> List[Tuple[str, List[str]]]:
    out: List[Tuple[str, List[str]]] = []
    for category, _ in CATEGORY_BLURBS:
        hit = [name for name in names if RELATIONS.get(name, ("",))[0] == category]
        if hit:
            out.append((category, hit))
    return out


def ambiguous_categories(text: str) -> List[str]:
    hits = [category for category, _ in CATEGORY_BLURBS if category.startswith(text)]
    return sorted(hits, key=len, reverse=True) if len(hits) > 1 else []


_FUNCTION_CHARS = set(
    "的叫想别不是在跟把被让给对用与会能该得着了吗呢吧啊还就很太最没无你他她它请想要希望能够别"
)


def looks_like_name(text: str) -> bool:
    if not (2 <= len(text) <= 8):
        return False
    if not all("\u4e00" <= ch <= "\u9fff" for ch in text):
        return False
    if "的" in text:
        return False
    return not any(ch in _FUNCTION_CHARS for ch in text)


def resolve_relation_input(
    arg: str, fuzzy: bool = True, allow_custom: bool = True
) -> Tuple[str, str, List[str]]:
    raw = clean_relation_name(arg)
    if not raw:
        return "", "", []
    if raw in RELATIONS:
        return raw, "", []
    low = raw.lower()
    for name in RELATIONS:
        if name.lower() == low:
            return name, "", []
    if raw in ALIASES:
        target = ALIASES[raw]
        if target in RELATIONS:
            return target, raw, []
    if raw in DEPRECATED:
        return raw, "", []
    if fuzzy:
        hits = [name for name in RELATIONS if raw in name or raw.lower() in name.lower()]
        if len(hits) == 1:
            return hits[0], "", []
        if len(hits) > 1:
            return "", "", hits
    if allow_custom:
        return raw, "", []
    return "", "", []


def relation_statement(profile: Dict[str, Any]) -> str:
    """把一条关系档案压成一句只看关系本身的事实陈述。"""
    return core_text(profile).rstrip("。")


def relation_meta(primary: str, meta_level: Optional[int]) -> str:
    level = 1 if meta_level is None else int(meta_level)
    if level < 1:
        return ""
    meta = "这是关系设定，不是台词。"
    if is_roleplay(primary) and level >= 2:
        meta += "怎么说话还按你原本的样子。"
    return meta


def role_phrase(primary: str, note: str = "") -> str:
    """兼容旧模板：只回关系名，不再拼「我在他面前就是…」这种表演句。"""
    return clean_relation_name(primary)


def build_hint(profile_or_name: Any, note: str = "", meta_level: Optional[int] = None) -> str:
    if isinstance(profile_or_name, str):
        profile = profile_from_name(profile_or_name)
    else:
        profile = normalize_profile(profile_or_name)
    primary = str(profile.get("primary") or "").strip()
    if not primary:
        return ""
    head = relation_statement(profile)
    extra = profile_traits_text(profile)
    if extra:
        head += f"（{extra}）"
    head += "。"
    if note and looks_like_name(note):
        head += f"我称他{note}。"
    addon = ""
    if note and not looks_like_name(note):
        addon = f"他补的一句：{note}。"
    body = head + dials_text(profile) + addon
    return f"<relation>{body}{relation_meta(primary, meta_level)}</relation>"


def temp_text_part(text: str) -> Any:
    part = TextPart(text=text)
    temp = getattr(part, "mark_as_temp", None)
    return temp() if callable(temp) else part


def wake_prefixes(cfg) -> List[str]:
    raw = (cfg or {}).get("wake_prefix")
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    return [str(item).strip() for item in raw if str(item).strip()]


# ==============================
# 指令解析
# ==============================

_COMMANDS: List[Tuple[str, str]] = [
    ("设置关系", "set"),
    ("关系列表", "list"),
    ("关系帮助", "help"),
    ("清除关系", "clear"),
    ("关系备注", "note"),
    ("我的关系", "mine"),
    ("关系", "group"),
]

_GROUP_COMMANDS: List[Tuple[str, str]] = [
    ("设置关系", "set"),
    ("关系设定", "set"),
    ("临时关系", "temp"),
    ("撤销关系", "undo"),
    ("清除关系", "clear"),
    ("关系备注", "note"),
    ("关系详情", "detail"),
    ("关系管理", "admin"),
    ("关系统计", "stat"),
    ("查看所有关系", "all"),
    ("关系列表", "list"),
    ("关系帮助", "help"),
    ("设定", "set"),
    ("设置", "set"),
    ("临时", "temp"),
    ("撤销", "undo"),
    ("清除", "clear"),
    ("删除", "clear"),
    ("备注", "note"),
    ("详情", "detail"),
    ("管理", "admin"),
    ("统计", "stat"),
    ("全部", "all"),
    ("所有", "all"),
    ("列表", "list"),
    ("帮助", "help"),
]


def _match_prefix(text: str, words: List[Tuple[str, str]]) -> Optional[Tuple[str, str]]:
    raw = str(text or "").strip()
    for word, action in sorted(words, key=lambda item: len(item[0]), reverse=True):
        if raw == word:
            return action, ""
        if raw.startswith(word) and len(raw) > len(word) and raw[len(word)] in " \t　":
            return action, raw[len(word):].strip()
    return None


def parse_command(text: str) -> Optional[Tuple[str, str]]:
    return _match_prefix(text, _COMMANDS)


def parse_group_command(text: str) -> Optional[Tuple[str, str]]:
    return _match_prefix(text, _GROUP_COMMANDS)


if CustomFilter is not None:

    class BareCommandFilter(CustomFilter):
        def filter(self, event: AstrMessageEvent, cfg) -> bool:
            text = event.get_message_str().strip()
            if not parse_command(text):
                return False
            prefixes = wake_prefixes(cfg)
            if not prefixes:
                return False
            return not any(text.startswith(prefix) for prefix in prefixes)

else:  # pragma: no cover
    class BareCommandFilter:
        @staticmethod
        def filter(event: AstrMessageEvent, cfg) -> bool:
            return not event.is_at_or_wake_command


def _once_per_message(func):
    @functools.wraps(func)
    async def wrapper(self, event, *args, **kwargs):
        try:
            if event.get_extra("user_tag_handled"):
                return
        except Exception:
            pass
        async for item in func(self, event, *args, **kwargs):
            try:
                event.set_extra("user_tag_handled", True)
            except Exception:
                pass
            yield item

    return wrapper


# ==============================
# 插件
# ==============================

class UserTagPlugin(Star):

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.lock = asyncio.Lock()

        # data：scope -> uid -> 私下主关系。保留这个镜像是为了旧调用与导出少改。
        self.data: Dict[str, Dict[str, str]] = {}
        # profiles：scope -> uid -> {private, public, use_public_in_group, legacy_from}
        self.profiles: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # legacy：旧 BOT 桶，只读；第一次遇到时复制到人格作用域，不删除。
        self.legacy: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # meta：scope -> uid -> {src, note, at}
        self.meta: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.pending: Dict[str, Dict[str, List[Any]]] = {}
        self.temp: Dict[str, Dict[str, List[Any]]] = {}
        self.undo: Dict[str, List[Any]] = {}
        self._rel_before: Dict[Tuple[str, str], str] = {}
        self._load_error = ""
        self.read_only = False
        self._save_task = None

        self.data_file = (
            Path(get_astrbot_data_path())
            / "plugin_data"
            / self.name
            / "user_tag.json"
        )
        self.core = RelCore(self)
        self.exporter = CoreStateExporter(self)
        self.personas = PersonaResolver(context, logger)
        self.panel: Any = None
        self._heartbeat_task: Any = None
        self.load_data()

        total_rel = sum(len(users) for users in self.profiles.values())
        logger.info(
            "[关系插件] 初始化完成，预设关系 %d 种（%d 类），档案 %d 条 / %d 个人格作用域，旧桶 %d 个",
            len(RELATIONS), len(CATEGORY_BLURBS), total_rel, len(self.profiles), len(self.legacy),
        )
        if not self.data_file.exists():
            logger.info("[关系插件] 初次运行，关系数据将新建于 %s", self.data_file)

        self.install_panel()
        if bool(self.config.get("export_to_social", False)):
            try:
                self.exporter.write()
            except Exception:
                logger.error("[关系插件] 启动导出失败：%s", traceback.format_exc())
        try:
            self._heartbeat_task = asyncio.get_running_loop().create_task(self.heartbeat_loop())
        except RuntimeError:
            self._heartbeat_task = None

    # ==============================
    # 读取 / 迁移 / 保存
    # ==============================
    def load_data(self):
        self.read_only = False
        self._load_error = ""
        try:
            self.data_file.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            logger.error(traceback.format_exc())
            self._reset_data()
            return
        if not self.data_file.exists():
            self._reset_data()
            return
        try:
            with open(self.data_file, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            self._load_error = "数据文件损坏，已停止写入；原文件保持不动。修好数据文件后重启插件即可恢复。"
            self.read_only = True
            logger.error("[关系插件] 数据文件损坏，已进入只读模式：%s", self.data_file)
            logger.error(traceback.format_exc())
            self._reset_data()
            return
        try:
            self._adopt(raw)
        except Exception:
            self._load_error = "数据文件形状不认识，已停止写入；原文件保持不动。修好数据文件后重启插件即可恢复。"
            self.read_only = True
            logger.error(traceback.format_exc())
            self._reset_data()

    def _reset_data(self):
        self.data = {}
        self.profiles = {}
        self.legacy = {}
        self.meta = {}
        self.pending = {}
        self.temp = {}
        self.undo = {}
        core = getattr(self, "core", None)
        if core is not None:
            core.reset()

    def _sanitize_profiles(self, raw: Any) -> Dict[str, Dict[str, Dict[str, Any]]]:
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        if not isinstance(raw, dict):
            return out
        for scope, users in raw.items():
            if not isinstance(users, dict):
                continue
            scope_key = str(scope or "").strip()
            if not scope_key:
                continue
            for uid, entry in users.items():
                if not isinstance(entry, dict):
                    continue
                private = normalize_profile(entry.get("private"))
                if not private.get("primary"):
                    continue
                public_raw = entry.get("public")
                public = normalize_profile(public_raw) if isinstance(public_raw, dict) and public_raw.get("primary") else None
                out.setdefault(scope_key, {})[str(uid)] = {
                    "private": private,
                    "public": public,
                    "use_public_in_group": bool(entry.get("use_public_in_group", False)),
                    "legacy_from": str(entry.get("legacy_from") or ""),
                }
        return out

    def _sanitize_legacy(self, raw: Any) -> Dict[str, Dict[str, Dict[str, Any]]]:
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        if not isinstance(raw, dict):
            return out
        for bot, users in raw.items():
            if not isinstance(users, dict):
                continue
            for uid, entry in users.items():
                if not isinstance(entry, dict):
                    continue
                relation = clean_relation_name(entry.get("relation", ""))
                if not relation:
                    continue
                item: Dict[str, Any] = {"relation": relation}
                note = entry.get("note")
                if isinstance(note, str) and note.strip():
                    item["note"] = self._clean_note(note)
                src = entry.get("src")
                if src in SOURCE_LABELS:
                    item["src"] = src
                at = entry.get("at")
                if isinstance(at, int):
                    item["at"] = at
                out.setdefault(str(bot), {})[str(uid)] = item
        return out

    def _sanitize_meta(self, raw: Any) -> Dict[str, Dict[str, Dict[str, Any]]]:
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        if not isinstance(raw, dict):
            return out
        for scope, users in raw.items():
            if not isinstance(users, dict):
                continue
            for uid, entry in users.items():
                if not isinstance(entry, dict):
                    continue
                item: Dict[str, Any] = {}
                note = entry.get("note")
                if isinstance(note, str) and note.strip():
                    item["note"] = self._clean_note(note)
                src = entry.get("src")
                if src in SOURCE_LABELS:
                    item["src"] = src
                at = entry.get("at")
                if isinstance(at, int):
                    item["at"] = at
                if item:
                    out.setdefault(str(scope), {})[str(uid)] = item
        return out

    def _sanitize_pending(self, raw: Any) -> Dict[str, Dict[str, List[Any]]]:
        out: Dict[str, Dict[str, List[Any]]] = {}
        if not isinstance(raw, dict):
            return out
        now = int(time.time())
        for scope, users in raw.items():
            if not isinstance(users, dict):
                continue
            for uid, item in users.items():
                if (
                    isinstance(item, list)
                    and len(item) >= 3
                    and isinstance(item[0], str)
                    and isinstance(item[2], (int, float))
                    and now - int(item[2]) < PENDING_TTL
                ):
                    out.setdefault(str(scope), {})[str(uid)] = [
                        item[0], str(item[1] or ""), int(item[2])
                    ]
        return out

    def _adopt(self, raw: Any):
        if not isinstance(raw, dict) or not raw:
            self._reset_data()
            return

        if raw.get("v") == DATA_VERSION or isinstance(raw.get("profiles"), dict):
            self.profiles = self._sanitize_profiles(raw.get("profiles"))
            self.legacy = self._sanitize_legacy(raw.get("legacy"))
            self.meta = self._sanitize_meta(raw.get("meta"))
            self.pending = self._sanitize_pending(raw.get("pending"))
            self.data = {
                scope: {
                    uid: str(entry.get("private", {}).get("primary") or "")
                    for uid, entry in users.items()
                    if entry.get("private")
                }
                for scope, users in self.profiles.items()
            }
            self.core.adopt(raw)
            logger.info("[关系插件] 已读取 v%d 数据：%d 个作用域，旧桶 %d 个。",
                        DATA_VERSION, len(self.profiles), len(self.legacy))
            return

        # v1~v4 -> v5：旧 relations 不丢，原样放进 legacy，等第一次遇到该用户再复制。
        relations = raw.get("relations")
        if not isinstance(relations, dict):
            if all(isinstance(value, str) for value in raw.values()):
                relations = {"default": raw}
            elif all(isinstance(value, dict) for value in raw.values()):
                relations = raw
            else:
                raise ValueError("认不出的数据形状")

        legacy: Dict[str, Dict[str, Dict[str, Any]]] = {}
        raw_meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        legacy_src = raw.get("src") if isinstance(raw.get("src"), dict) else {}
        for bot, users in relations.items():
            if not isinstance(users, dict):
                continue
            for uid, relation in users.items():
                name = clean_relation_name(relation)
                if not name:
                    continue
                item: Dict[str, Any] = {"relation": name}
                meta_entry = raw_meta.get(bot, {}).get(uid) if isinstance(raw_meta.get(bot), dict) else None
                if isinstance(meta_entry, dict):
                    if isinstance(meta_entry.get("note"), str) and meta_entry["note"].strip():
                        item["note"] = self._clean_note(meta_entry["note"])
                    if meta_entry.get("src") in SOURCE_LABELS:
                        item["src"] = meta_entry["src"]
                    if isinstance(meta_entry.get("at"), int):
                        item["at"] = meta_entry["at"]
                src_map = legacy_src.get(bot, {}) if isinstance(legacy_src.get(bot), dict) else {}
                if "src" not in item and src_map.get(uid) in SOURCE_LABELS:
                    item["src"] = src_map[uid]
                legacy.setdefault(str(bot), {})[str(uid)] = item

        self.data = {}
        self.profiles = {}
        self.legacy = legacy
        self.meta = {}
        self.pending = {}
        self.core.adopt(raw)
        logger.info(
            "[关系插件] 旧数据已升级到 v%d：%d 个旧 BOT 桶原样保留；第一次遇到用户时复制到人格作用域。",
            DATA_VERSION, len(self.legacy),
        )

    async def save_data(self) -> bool:
        if self.read_only:
            logger.warning(
                "[关系插件] 只读模式，拒绝写盘（数据文件损坏，保持原样）：%s",
                self.data_file,
            )
            return False
        payload = {
            "v": DATA_VERSION,
            "profiles": self.profiles,
            "legacy": self.legacy,
            "meta": self.meta,
            "pending": self.pending,
        }
        core = getattr(self, "core", None)
        if core is not None:
            payload.update(core.payload())
        async with self.lock:
            tmp = self.data_file.with_name(self.data_file.name + ".tmp")
            try:
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self.data_file)
                return True
            except Exception:
                logger.error("[关系插件] 保存失败：%s", traceback.format_exc())
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return False

    NOT_SAVED = "\n⚠ 没写进磁盘（可能是磁盘满了或没权限），重启后会丢。"
    READ_ONLY = "\n🔒 数据文件损坏，已停止写入（原文件没有改动）。修好数据文件后重启插件即可恢复。"

    def save_problem(self) -> str:
        return self.READ_ONLY if self.read_only else self.NOT_SAVED

    def saved_note(self, ok: bool) -> str:
        return "" if ok else self.save_problem()

    def schedule_save(self, delay: float = 5.0) -> None:
        """互动统计只进内存，这里做 5 秒防抖落盘，避免每条消息都写一次盘。"""
        if self.read_only:
            return
        pending = getattr(self, "_save_task", None)
        if pending is not None and not pending.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            self._save_task = loop.create_task(self._deferred_save(delay))
        except Exception:
            self._save_task = None

    async def _deferred_save(self, delay: float) -> None:
        try:
            await asyncio.sleep(max(0.0, float(delay)))
            ok = await self.save_data()
            if not ok:
                logger.warning("[关系插件] 防抖落盘没有成功，增量仍在内存里。")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("[关系插件] 防抖落盘异常：%s", traceback.format_exc())

    # ==============================
    # 作用域 / 人格
    # ==============================
    def get_bot_id(self, event: AstrMessageEvent) -> str:
        try:
            bot_id = event.get_self_id()
            return str(bot_id) if bot_id else "default"
        except Exception:
            return "default"

    def get_scope_key(self, event: AstrMessageEvent) -> str:
        try:
            scope = event.get_extra("user_tag_scope")
            if scope:
                return str(scope)
        except Exception:
            pass
        return UNRESOLVED_SCOPE

    def persona_ref(self, event: AstrMessageEvent) -> Dict[str, Any]:
        try:
            ref = event.get_extra("user_tag_persona")
            return ref if isinstance(ref, dict) else {}
        except Exception:
            return {}

    async def prepare_scope(self, event: AstrMessageEvent, refresh: bool = False) -> str:
        if event is None:
            return UNRESOLVED_SCOPE
        try:
            cached = event.get_extra("user_tag_scope")
            if cached and not refresh:
                return str(cached)
        except Exception:
            pass
        umo = self.umo_of(event)
        ref = await self.personas.resolve(umo, refresh=refresh)
        try:
            event.set_extra("user_tag_scope", ref.key)
            event.set_extra("user_tag_persona", ref.to_dict())
        except Exception:
            pass
        await self.ensure_legacy_copy(ref.key, self.get_bot_id(event), str(event.get_sender_id()))
        return ref.key

    def scope_name(self, scope: str) -> str:
        text = str(scope or "")
        for item in self.personas.list_personas():
            if item.get("key") == text:
                return str(item.get("name") or item.get("persona_id") or text)
        return scope_label(text)

    def scope_display(self, scope: str) -> Dict[str, Any]:
        for item in self.personas.list_personas():
            if item.get("key") == str(scope):
                return dict(item)
        return {"key": str(scope), "persona_id": "", "name": scope_label(scope), "source": "未解析"}

    async def ensure_legacy_copy(self, scope: str, bot_id: str, uid: str) -> None:
        if not scope or not uid:
            return
        if uid in self.profiles.get(scope, {}):
            return
        item = self.legacy.get(str(bot_id), {}).get(str(uid))
        if not isinstance(item, dict):
            return
        relation = clean_relation_name(item.get("relation", ""))
        if not relation:
            return
        profile = profile_from_name(relation)
        entry: Dict[str, Any] = {
            "private": profile,
            "public": None,
            "use_public_in_group": False,
            "legacy_from": str(bot_id),
        }
        self.profiles.setdefault(scope, {})[str(uid)] = entry
        self.data.setdefault(scope, {})[str(uid)] = profile["primary"]
        meta = self.meta.setdefault(scope, {}).setdefault(str(uid), {})
        if item.get("note"):
            meta["note"] = self._clean_note(item["note"])
        if item.get("src") in SOURCE_LABELS:
            meta["src"] = item["src"]
        meta["at"] = int(item.get("at") or time.time())
        ok = await self.save_data()
        logger.info(
            "[关系插件] 旧 BOT 桶 %s 用户 %s 已复制到 %s（只复制，不删旧桶，落盘=%s）",
            bot_id, uid, scope, ok,
        )

    async def copy_legacy(self, bot_id: str, scope: str, uid: str = "") -> int:
        users = self.legacy.get(str(bot_id), {})
        if not users:
            return 0
        targets = [str(uid)] if uid else list(users)
        copied = 0
        for one in targets:
            if one in self.profiles.get(scope, {}):
                continue
            item = users.get(one)
            if not isinstance(item, dict):
                continue
            relation = clean_relation_name(item.get("relation", ""))
            if not relation:
                continue
            profile = profile_from_name(relation)
            self.profiles.setdefault(scope, {})[one] = {
                "private": profile,
                "public": None,
                "use_public_in_group": False,
                "legacy_from": str(bot_id),
            }
            self.data.setdefault(scope, {})[one] = profile["primary"]
            meta = self.meta.setdefault(scope, {}).setdefault(one, {})
            if item.get("note"):
                meta["note"] = self._clean_note(item["note"])
            if item.get("src") in SOURCE_LABELS:
                meta["src"] = item["src"]
            meta["at"] = int(item.get("at") or time.time())
            copied += 1
        if copied:
            await self.save_data()
        return copied

    # ==============================
    # 会话 / 配置
    # ==============================
    def session_key(self, event: AstrMessageEvent) -> str:
        try:
            gid = event.get_group_id()
            if gid:
                return str(gid)
        except Exception:
            pass
        return str(event.get_sender_id())

    def umo_of(self, event: AstrMessageEvent) -> str:
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:
            umo = ""
        return umo or self.session_key(event)

    def _sweep_temp(self) -> None:
        now = time.time()
        for umo in [
            key for key, value in self.temp.items()
            if not any(now - item[2] < TEMP_TTL for item in value.values())
        ]:
            del self.temp[umo]
        if len(self.temp) > MAX_TEMP_SESSIONS:
            for umo in sorted(
                self.temp, key=lambda key: min(item[2] for item in self.temp[key].values())
            )[: len(self.temp) - MAX_TEMP_SESSIONS]:
                del self.temp[umo]

    def temp_of(self, event: AstrMessageEvent, uid: str) -> Optional[List[Any]]:
        item = self.temp.get(self.umo_of(event), {}).get(uid)
        if not item:
            return None
        if time.time() - int(item[2]) > TEMP_TTL:
            self.temp[self.umo_of(event)].pop(uid, None)
            return None
        return item

    def session_allowed(self, event: AstrMessageEvent) -> bool:
        mode = str(self.config.get("session_filter_mode", "off") or "off").strip()
        if mode not in ("whitelist", "blacklist"):
            return True
        entries = {
            str(item).strip()
            for item in (self.config.get("session_list", []) or [])
            if str(item).strip()
        }
        key = self.session_key(event)
        if mode == "whitelist":
            return key in entries
        return key not in entries

    def max_note_len(self) -> int:
        try:
            return max(0, int(self.config.get("max_note_len", MAX_NOTE_LEN)))
        except (TypeError, ValueError):
            return MAX_NOTE_LEN

    def fuzzy_enabled(self) -> bool:
        return bool(self.config.get("fuzzy_match", True))

    def model_tool_enabled(self) -> bool:
        return bool(self.config.get("allow_model_tool", True))

    def require_confirm(self) -> bool:
        return bool(self.config.get("require_confirm", True))

    def meta_level(self) -> int:
        try:
            return max(0, min(2, int(self.config.get("meta_level", 1))))
        except (TypeError, ValueError):
            return 1

    def default_relation(self) -> str:
        return clean_relation_name(self.config.get("default_relation", "朋友") or "")

    def stat_enabled(self) -> bool:
        return bool(self.config.get("stat_enabled", True))

    def separate_group_relation(self) -> bool:
        return bool(self.config.get("separate_group_relation", False))

    def relation_ttl_days(self) -> int:
        try:
            return max(0, int(self.config.get("relation_ttl_days", 0)))
        except (TypeError, ValueError):
            return 0

    def rate_limit_per_min(self) -> int:
        try:
            return max(0, int(self.config.get("rate_limit_per_min", 0)))
        except (TypeError, ValueError):
            return 0

    def rate_blocked(self, event: AstrMessageEvent) -> str:
        limit = self.rate_limit_per_min()
        if limit <= 0:
            return ""
        try:
            if self.is_admin(event):
                return ""
            uid = str(event.get_sender_id())
        except Exception:
            return ""
        if self.core.rate_peek("cmd:%s" % uid, limit):
            return ""
        return texts.RATE.format(limit=limit)

    def rate_take(self, event: AstrMessageEvent) -> str:
        limit = self.rate_limit_per_min()
        if limit <= 0:
            return ""
        try:
            if self.is_admin(event):
                return ""
            uid = str(event.get_sender_id())
        except Exception:
            return ""
        if self.core.rate_take("cmd:%s" % uid, limit):
            return ""
        return texts.RATE.format(limit=limit)

    # ==============================
    # 档案读取 / 生效层
    # ==============================
    def meta_of(self, scope: str, uid: str, create: bool = False) -> Dict[str, Any]:
        if not create:
            return self.meta.get(scope, {}).get(uid, {})
        return self.meta.setdefault(scope, {}).setdefault(uid, {})

    def source_of(self, scope: str, uid: str) -> str:
        return self.meta_of(scope, uid).get("src", "user")

    def read_scope(self, scope: str, uid: str) -> str:
        """当前桶没有这个人时，只读回退到「未解析」桶；不迁移、不写盘。"""
        if uid in self.profiles.get(scope, {}) or uid in self.meta.get(scope, {}):
            return scope
        if scope != UNRESOLVED_SCOPE and (
            uid in self.profiles.get(UNRESOLVED_SCOPE, {})
            or uid in self.meta.get(UNRESOLVED_SCOPE, {})
        ):
            return UNRESOLVED_SCOPE
        return scope

    def note_of(self, scope: str, uid: str) -> str:
        return self.meta_of(self.read_scope(scope, uid), uid).get("note", "")

    def _clean_note(self, raw: Any) -> str:
        return clean_relation_name(raw)[: self.max_note_len()]

    def is_group_event(self, event: AstrMessageEvent) -> bool:
        try:
            return bool(event.get_group_id())
        except Exception:
            return False

    def _profile_for_name(self, scope: str, uid: str, name: str) -> Dict[str, Any]:
        entry = self.profiles.get(scope, {}).get(uid)
        if entry:
            private = entry.get("private")
            if isinstance(private, dict) and private.get("primary") == name:
                return normalize_profile(private)
        return profile_from_name(name)

    def effective_profile(
        self, event: AstrMessageEvent
    ) -> Tuple[Optional[Dict[str, Any]], str, str, str, str, str]:
        scope = self.get_scope_key(event)
        uid = str(event.get_sender_id())
        temp = self.temp_of(event, uid)
        if temp:
            return self._profile_for_name(scope, uid, temp[0]), temp[1], "临时", "temp", scope, uid
        if self.separate_group_relation():
            scoped = self.core.group_get(scope, self.umo_of(event), uid)
            if scoped:
                return (
                    self._profile_for_name(scope, uid, scoped),
                    self.note_of(scope, uid),
                    "本群设定",
                    "group",
                    scope,
                    uid,
                )
        used = self.read_scope(scope, uid)
        entry = self.profiles.get(used, {}).get(uid)
        if entry:
            if self.core.expired(used, uid, self.relation_ttl_days()):
                return None, "", "", "expired", scope, uid
            layer = "private"
            if self.is_group_event(event) and entry.get("use_public_in_group") and entry.get("public"):
                layer = "public"
            profile = entry.get(layer) or entry.get("private")
            if isinstance(profile, dict) and profile.get("primary"):
                label = SOURCE_LABELS.get(self.source_of(used, uid), "自己设置")
                return normalize_profile(profile), self.note_of(scope, uid), label, layer, scope, uid
        if self.config.get("enable_default_relation", False):
            default = self.default_relation()
            if default:
                return profile_from_name(default), "", "默认", "default", scope, uid
        return None, "", "", "none", scope, uid

    def effective(self, event: AstrMessageEvent) -> Tuple[str, str, str]:
        profile, note, label, _layer, _scope, _uid = self.effective_profile(event)
        if not profile:
            return "", "", ""
        return str(profile.get("primary") or ""), note, label

    def relation_for(self, event: AstrMessageEvent) -> str:
        return self.effective(event)[0]

    def has_pending_session(self, scope: str, uid: str) -> bool:
        return self.undo.get(f"{scope}|{uid}") is not None

    # ==============================
    # 档案写入
    # ==============================
    def remember(self, event, scope: str, uid: str) -> None:
        umo = self.umo_of(event)
        temp = self.temp.get(umo, {}).get(uid)
        self.undo[f"{scope}|{uid}"] = [
            str(self.data.get(scope, {}).get(uid, "") or ""),
            self.note_of(scope, uid),
            int(time.time()),
            umo if temp else "",
            list(temp[:2]) if temp else None,
            copy.deepcopy(self.profiles.get(scope, {}).get(uid)),
            copy.deepcopy(self.meta.get(scope, {}).get(uid, {})),
        ]

    async def write_profile(
        self,
        scope: str,
        uid: str,
        layer: str,
        profile: Any,
        src: str = "panel",
        note: Optional[str] = None,
        use_public_in_group: Optional[bool] = None,
    ) -> bool:
        normalized = normalize_profile(profile)
        if not normalized.get("primary"):
            return False
        entry = self.profiles.setdefault(scope, {}).setdefault(
            uid, {"private": None, "public": None, "use_public_in_group": False}
        )
        before_profile = entry.get("private") or {}
        before = str(before_profile.get("primary") or "")
        layer = "public" if layer == "public" else "private"
        if layer == "public":
            if not entry.get("private"):
                entry["private"] = copy.deepcopy(normalized)
            entry["public"] = normalized
        else:
            entry["private"] = normalized
        if use_public_in_group is not None:
            entry["use_public_in_group"] = bool(use_public_in_group)
        private = entry.get("private")
        if isinstance(private, dict) and private.get("primary"):
            self.data.setdefault(scope, {})[uid] = private["primary"]
        meta = self.meta_of(scope, uid, create=True)
        if src == "user":
            meta.pop("src", None)
        else:
            meta["src"] = src
        if note is not None:
            cleaned = self._clean_note(note)
            if cleaned:
                meta["note"] = cleaned
            else:
                meta.pop("note", None)
        meta["at"] = int(time.time())
        self.pending.get(scope, {}).pop(uid, None)
        after = str(private.get("primary") or "") if isinstance(private, dict) else ""
        changed = before != after
        if changed:
            self.core.push_hist(scope, uid, before, after, src, note or "")
            self.core.push_event(
                "change", scope, uid,
                "%s → %s（%s）" % (
                    before or "（无）", after,
                    SOURCE_LABELS.get(src, src),
                ),
            )
        ok = await self.save_data()
        logger.info(
            "[关系插件] 作用域 %s 用户 %s 档案=%s 层=%s（来源：%s，落盘=%s）",
            scope, uid, after, layer, src, ok,
        )
        if changed:
            await self.notify_admin_change(scope, uid, before, after, src)
            self.schedule_export()
        return ok

    async def write_relation(
        self, scope: str, uid: str, relation: str, src: str, note: Optional[str] = None
    ) -> bool:
        before = str(self.data.get(scope, {}).get(uid, "") or "")
        if before == relation and note is None:
            return True
        entry = self.profiles.get(scope, {}).get(uid)
        existing = entry.get("private") if isinstance(entry, dict) else None
        if isinstance(existing, dict) and existing.get("primary") == relation:
            profile = normalize_profile(existing)
        else:
            profile = profile_from_name(relation)
        return await self.write_profile(scope, uid, "private", profile, src, note=note)

    async def set_note(self, scope: str, uid: str, note: str) -> bool:
        meta = self.meta_of(scope, uid, create=True)
        cleaned = self._clean_note(note)
        if cleaned:
            meta["note"] = cleaned
        else:
            meta.pop("note", None)
        meta["at"] = int(time.time())
        return await self.save_data()

    async def erase_relation(self, scope: str, uid: str) -> bool:
        before = str(self.data.get(scope, {}).get(uid, "") or "")
        had = uid in self.data.get(scope, {}) or uid in self.profiles.get(scope, {})
        self.data.get(scope, {}).pop(uid, None)
        self.profiles.get(scope, {}).pop(uid, None)
        self.meta.get(scope, {}).pop(uid, None)
        self.pending.get(scope, {}).pop(uid, None)
        if had:
            self.core.push_hist(scope, uid, before, "", "system", "清除关系")
            self.core.push_event("change", scope, uid, "%s → （已清除）" % (before or "（无）"))
        ok = await self.save_data()
        if had:
            await self.notify_admin_change(scope, uid, before, "（已清除）", "system")
            self.schedule_export()
        return ok

    async def set_public_in_group(self, scope: str, uid: str, enabled: bool) -> bool:
        entry = self.profiles.get(scope, {}).get(uid)
        if not entry:
            return False
        entry["use_public_in_group"] = bool(enabled)
        return await self.save_data()

    # ==============================
    # 文本 / 展示
    # ==============================
    def format_relation(self, relation: str) -> str:
        if relation in RELATIONS:
            tag = "演绎向" if is_roleplay(relation) else "预设"
            return f"{relation}（{relation_category(relation)}·{tag}）"
        if relation in DEPRECATED:
            return f"{relation}（已下线预设，按自定义处理）"
        return f"{relation}（自定义）"

    def profile_lines(self, profile: Dict[str, Any]) -> List[str]:
        primary = str(profile.get("primary") or "")
        lines = [f"关系：{self.format_relation(primary)}"]
        category = relation_category(primary)
        if category:
            lines.append(f"分类：{category}")
        traits = "、".join(profile.get("traits", []) or [])
        setting = "、".join(profile.get("setting", []) or [])
        if traits:
            lines.append(f"性情：{traits}")
        if setting:
            lines.append(f"设定：{setting}")
        lines.append(
            "刻度：距离%s，张力%s，表达%s；主动%s，占有%s"
            % (
                profile.get("distance", "有界"),
                profile.get("tension", "稳"),
                profile.get("expression", "直"),
                profile.get("initiative", "中"),
                profile.get("possessiveness", "中"),
            )
        )
        core = str(profile.get("core") or "").strip()
        if core:
            lines.append(f"核心：{core}")
        return lines

    def list_text(self, arg: str, note: str = "") -> str:
        arg = clean_relation_name(arg)
        if not arg:
            return self.overview_text()
        if arg in RELATIONS:
            return self.detail_text(arg, note)
        if arg in DEPRECATED:
            return self.detail_text(arg, note)
        for category, blurb in CATEGORY_BLURBS:
            if category.startswith(arg):
                return self.category_text(category, blurb)
        name, _alias, candidates = resolve_relation_input(
            arg, self.fuzzy_enabled(), allow_custom=False
        )
        if name:
            return self.detail_text(name, note)
        if candidates:
            lines = [f"与「{arg}」相关的（{len(candidates)} 条）："]
            for category, names in group_by_category(candidates):
                lines.append(f"　{category}：{'、'.join(names)}")
            lines.append(f"\n看完整档案：关系 详情 {candidates[0]}")
            return "\n".join(lines)
        return self.not_found_text(arg)

    def not_found_text(self, arg: str) -> str:
        return (
            f"没找到与「{arg}」相关的关系。\n"
            "换个词试试（也可以只打一个字：「关系列表 病」），"
            "或者分类直接发：关系列表 " + " ｜ 关系列表 ".join(
                category for category, _ in CATEGORY_BLURBS
            )
        )

    def overview_text(self) -> str:
        rp_total = sum(1 for _name, (_cat, rp, _core) in RELATIONS.items() if rp)
        lines = [
            f"【关系识别】预设关系 {len(RELATIONS)} 种（其中 {rp_total} 条为角色扮演向），"
            f"共 {len(CATEGORY_BLURBS)} 类",
            "常用：" + "、".join(POPULAR[:12]),
            "",
            "分类：",
        ]
        for category, blurb in CATEGORY_BLURBS:
            lines.append(f"　{category}（{len(names_of_category(category))}）：{blurb}")
        lines.append("")
        lines.append("看某一类：关系列表 恋爱　｜　看一条：关系 详情 恋人")
        lines.append("改性情、设定、刻度：面板 → 用户 → 关系档案")
        return "\n".join(lines)

    def category_text(self, category: str, blurb: str = "") -> str:
        names = names_of_category(category)
        lines = [f"【{category}】{blurb}", f"共 {len(names)} 条："]
        lines.append("　" + "、".join(names))
        lines.append("")
        lines.append(f"看一条：关系 详情 {names[0] if names else ''}")
        return "\n".join(lines)

    def detail_text(self, name: str, note: str = "") -> str:
        profile = profile_from_name(name)
        primary = str(profile.get("primary") or "")
        if not primary:
            return texts.DETAIL_USAGE
        lines = self.profile_lines(profile)
        if name in DEPRECATED:
            lines.append("（这条预设已下线，按自定义关系处理）")
        if note:
            lines.append(f"备注：{note}")
        lines.append("")
        lines.append("模型实际收到：")
        lines.append(self.render_hint(profile, note, meta_level=self.meta_level()))
        return "\n".join(lines)

    def collect_rows(self, scope: Optional[str] = None) -> List[Dict[str, Any]]:
        now = int(time.time())
        scopes = [scope] if scope else list(self.profiles.keys())
        rows: List[Dict[str, Any]] = []
        for one_scope in scopes:
            for uid, entry in self.profiles.get(one_scope, {}).items():
                private = entry.get("private") or {}
                public = entry.get("public") or {}
                if not isinstance(private, dict) or not private.get("primary"):
                    continue
                primary = str(private.get("primary") or "")
                category = relation_category(primary)
                at = int(self.meta_of(one_scope, uid).get("at") or 0)
                stat = self.core.stat_of(one_scope, uid)
                affection = self.core.affection(one_scope, uid, primary, category)
                rows.append(
                    {
                        "scope": one_scope,
                        "scope_name": self.scope_name(one_scope),
                        "persona": self.scope_display(one_scope),
                        "uid": uid,
                        "relation": primary,
                        "relation_label": self.format_relation(primary),
                        "category": category,
                        "roleplay": is_roleplay(primary),
                        "traits": list(private.get("traits", []) or []),
                        "setting": list(private.get("setting", []) or []),
                        "distance": private.get("distance", "有界"),
                        "tension": private.get("tension", "稳"),
                        "expression": private.get("expression", "直"),
                        "initiative": private.get("initiative", "中"),
                        "possessiveness": private.get("possessiveness", "中"),
                        "core": private.get("core", ""),
                        "public_relation": str(public.get("primary") or "") if public else "",
                        "has_public": bool(public),
                        "use_public_in_group": bool(entry.get("use_public_in_group", False)),
                        "legacy_from": str(entry.get("legacy_from") or ""),
                        "note": self.note_of(one_scope, uid),
                        "src": self.source_of(one_scope, uid),
                        "src_text": SOURCE_LABELS.get(self.source_of(one_scope, uid), "自己设置"),
                        "at": at,
                        "at_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else "",
                        "affection": affection,
                        "phase": phase_of(affection),
                        "count": int(stat.get("n", 0) or 0),
                        "first": int(stat.get("first", 0) or 0),
                        "last": int(stat.get("last", 0) or 0),
                        "expired": bool(
                            self.core.expired(one_scope, uid, self.relation_ttl_days(), now=now)
                        ),
                    }
                )
        rows.sort(key=lambda row: (row.get("scope", ""), row.get("uid", "")))
        return rows

    def legacy_rows(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for bot, users in self.legacy.items():
            for uid, item in users.items():
                out.append(
                    {
                        "bot": bot,
                        "uid": uid,
                        "relation": str(item.get("relation") or ""),
                        "note": str(item.get("note") or ""),
                        "src": str(item.get("src") or ""),
                        "at": int(item.get("at") or 0),
                    }
                )
        out.sort(key=lambda row: (row.get("bot", ""), row.get("uid", "")))
        return out

    def bots(self) -> List[str]:
        return sorted(self.profiles.keys())

    def total_users(self) -> int:
        return sum(len(users) for users in self.profiles.values())

    async def admin_text(self, arg: str = "", mode: str = "admin") -> str:
        rows = self.collect_rows()
        if mode == "stat":
            counts = Counter(row["category"] or "自定义" for row in rows)
            scopes = Counter(row["scope_name"] for row in rows)
            lines = [
                f"【关系统计】档案 {len(rows)} 条，人格作用域 {len(scopes)} 个",
                "分类：",
            ]
            for category, count in counts.most_common():
                lines.append(f"　{category}：{count}")
            lines.append("作用域：")
            for name, count in scopes.most_common():
                lines.append(f"　{name}：{count}")
            if self.legacy:
                lines.append(f"旧 BOT 桶：{len(self.legacy)} 个（面板 → 旧数据）")
            return "\n".join(lines)

        page = 1
        if str(arg).strip().isdigit():
            page = max(1, int(str(arg).strip()))
        page_size = 15
        total_pages = max(1, (len(rows) + page_size - 1) // page_size)
        page = min(page, total_pages)
        chunk = rows[(page - 1) * page_size: page * page_size]
        lines = [f"【关系管理】共 {len(rows)} 条（第 {page}/{total_pages} 页）"]
        for row in chunk:
            line = f"　{row['scope_name']} · QQ {row['uid']} · {row['relation_label']}"
            if row.get("note"):
                line += f" · 备注 {row['note']}"
            if row.get("expired"):
                line += " · 已过期"
            lines.append(line)
        if not chunk:
            lines.append("　（暂无档案）")
        lines.append("")
        lines.append("翻页：关系 管理 2　｜　更多操作在面板")
        return "\n".join(lines)

    # ==============================
    # @ 代管
    # ==============================
    def at_targets(self, event: AstrMessageEvent) -> List[str]:
        if At is None:
            return []
        try:
            self_id = str(event.get_self_id() or "")
            out: List[str] = []
            for seg in event.message_obj.message or []:
                qq = getattr(seg, "qq", None)
                if qq in (None, "", "all", "here"):
                    continue
                qq = str(qq)
                if qq == self_id or qq in out:
                    continue
                out.append(qq)
            return out
        except Exception:
            return []

    def at_target(self, event: AstrMessageEvent) -> Optional[str]:
        targets = self.at_targets(event)
        return targets[0] if targets else None

    # ==============================
    # 核心动作
    # ==============================
    async def do_set(
        self,
        event,
        relation: str,
        target_uid: Optional[str] = None,
        targets: Optional[List[str]] = None,
    ) -> str:
        scope = await self.prepare_scope(event)
        sender = str(event.get_sender_id())
        multi = list(targets or ([target_uid] if target_uid else []))
        qq = multi[0] if multi else sender
        relation = clean_relation_name(relation)
        if multi:
            relation = re.sub(r"^@\S+[\s,，]*", "", relation).strip()

        if multi and not self.is_admin(event):
            return "只有管理员可以帮别人设置关系。"
        if not self.session_allowed(event):
            return SESSION_DENIED_TEXT
        if not relation:
            return texts.SET_USAGE_AT if multi else texts.SET_USAGE

        tail = ""
        head, sep, rest = relation.partition(" ")
        head = head.strip()
        if sep and rest.strip() and (head in RELATIONS or head in ALIASES):
            relation, tail = head, rest.strip(" 　:：,，、")

        if len(relation) > MAX_RELATION_LEN:
            return (
                f"关系名太长（{len(relation)} 字），最多 {MAX_RELATION_LEN} 字。\n"
                "太长的设定只会让模型抓不住重点。"
            )

        name, alias, candidates = resolve_relation_input(relation, self.fuzzy_enabled())
        if not name and candidates:
            lines = [f"「{relation}」匹配到多个，说一个具体的吧："]
            for category, names in group_by_category(candidates):
                lines.append(f"　{category}：{'、'.join(names)}")
            lines.append(f"\n（或直接自定义一个：设置关系 {relation}）")
            return "\n".join(lines)
        if not name:
            cats = ambiguous_categories(relation)
            if cats:
                detail = "、".join(f"{c}（{len(names_of_category(c))} 条）" for c in cats)
                return (
                    f"「{relation}」同时是几个分类：{detail}\n"
                    "发「关系列表 " + cats[-1] + "」看完整列表，"
                    "或直接说一个具体的名字。"
                )
            if len(relation) < 2:
                return (
                    f"「{relation}」不像关系名。\n"
                    "最常用的是：恋人、朋友、病娇、老师。\n"
                    "完整的发「关系列表」，自定义一个就直接写：设置关系 你想的关系"
                )
            return self.not_found_text(relation) + (
                f"\n想自定义一个就叫「{relation}」的关系：再发一次 设置关系 {relation}"
            )

        first_time = str(qq) not in self.profiles.get(scope, {})
        if not multi and not tail and self.data.get(scope, {}).get(sender) == name:
            return "本来就是「" + self.format_relation(name) + "」，没动。\n想换说法就发：设置关系 别的"

        blocked = self.rate_take(event)
        if blocked:
            return blocked
        prev = {uid: self.data.get(scope, {}).get(uid, "") for uid in (multi or [sender])}
        temp_gone = [
            uid for uid in prev
            if self.temp.get(self.umo_of(event), {}).pop(uid, None) is not None
        ]
        done: List[str] = []
        failed: List[str] = []
        for one in (multi or [sender]):
            self.remember(event, scope, one)
            if await self.write_relation(
                scope, one, name, "user" if one == sender else "admin", note=tail or None
            ):
                done.append(one)
            else:
                failed.append(one)

        shown = done or failed
        if not shown:
            return self.save_problem().strip()
        old_name = prev.get(qq, "")
        old_note = self.note_of(scope, qq)
        lines: List[str] = []
        if alias:
            lines.append(f"（你说的「{alias}」按「{name}」记下了）")
        if name in DEPRECATED:
            lines.append("（这条预设已从库里移除，现在按自定义关系处理）")
        if tail:
            lines.append(f"备注也一并记下了：{tail}")
        elif multi:
            lines.append("（备注没跟着过去，要加就单独发：关系备注 …）")
        if temp_gone:
            lines.append("（这个会话的临时关系也关了——它会盖住永久设定）")
        if len(shown) > 1:
            lines.append(f"已给 {len(shown)} 人设为「{self.format_relation(name)}」：" + "、".join(shown))
        else:
            label = f"用户 {qq} 的关系" if qq != sender else "关系"
            lines.append(f"已设置{label}为：{self.format_relation(name)}\n下一条消息起生效。")
        changed = [f"「{prev[uid]}」" for uid in shown if prev.get(uid) and prev[uid] != name]
        if changed:
            lines.append(f"（原来是 {'、'.join(changed)}，要回去发：关系 撤销）")
        if old_note and old_name and old_name != name:
            lines.append(f"（备注还留着：「{old_note}」——不想要了发：关系备注 清空）")
        if not multi and first_time:
            lines.append(
                "想调性情、设定、刻度，或者看完整档案：面板 → 用户 → 关系档案。\n"
                "指令只有这几条：设置关系 / 我的关系 / 关系列表 / 关系备注 / 清除关系 / 关系帮助。"
            )
        if failed:
            lines.append(self.save_problem().strip())
        return "\n".join(lines)

    async def do_temp(self, event, relation: str) -> str:
        scope = await self.prepare_scope(event)
        if not self.session_allowed(event):
            return SESSION_DENIED_TEXT
        umo = self.umo_of(event)
        uid = str(event.get_sender_id())
        arg = clean_relation_name(relation)
        blocked = self.rate_take(event)
        if blocked:
            return blocked
        if arg in ("清除", "关", "取消", "结束", "清空", "off"):
            had = self.temp.get(umo, {}).pop(uid, None)
            if not had:
                return "这个会话本来就没开临时关系。\n看你现在用什么：我的关系"
            saved = self.data.get(scope, {}).get(uid, "")
            if saved:
                return f"临时关系已关，回到你保存的「{saved}」。"
            return "临时关系已关，回到默认的说话方式。"

        if not arg:
            saved = self.data.get(scope, {}).get(uid, "")
            return texts.temp_usage(saved)

        name, alias, candidates = resolve_relation_input(arg, self.fuzzy_enabled())
        if not name and candidates:
            lines = [f"「{arg}」匹配到多个，说一个具体的吧："]
            for category, names in group_by_category(candidates):
                lines.append(f"　{category}：{'、'.join(names)}")
            return "\n".join(lines)
        if not name:
            if len(arg) < 2:
                return f"「{arg}」不像关系名。发「关系列表」看全部。"
            return self.not_found_text(arg)

        self._sweep_temp()
        prev = self.temp.get(umo, {}).get(uid)
        saved_note = self.note_of(scope, uid)
        prev_note = prev[1] if prev else saved_note
        self.temp.setdefault(umo, {})[uid] = [name, prev_note, int(time.time())]
        out: List[str] = []
        if alias:
            out.append(f"（你说的「{alias}」按「{name}」记下了）")
        if prev:
            out.append(f"（这个会话的备注还留着：{prev[1]}）" if prev[1] else "（这个会话原来的备注已清空）")
        elif saved_note:
            out.append(f"（沿用了你保存的关系那条备注：{saved_note}——不想要就发：关系备注 清空）")
        out.append(
            f"这个会话里生效的关系：{self.format_relation(name)}\n"
            "只在本对话有效，不写进存档；换个对话/重开就恢复原样。"
        )
        if self.data.get(scope, {}).get(uid):
            out.append("想改回永久的：设置关系 …（或发「关系 临时 清除」）")
        return "\n".join(out)

    async def do_undo(self, event) -> str:
        if not self.session_allowed(event):
            return SESSION_DENIED_TEXT
        scope = await self.prepare_scope(event)
        uid = str(event.get_sender_id())
        key = f"{scope}|{uid}"
        prev = self.undo.get(key)
        if not prev:
            return texts.UNDO_NONE
        if time.time() - int(prev[2]) > UNDO_TTL:
            self.undo.pop(key, None)
            return (
                f"那次改动已经超过 {UNDO_TTL // 60} 分钟了，想不起来撤的是什么。\n"
                "看现在是什么：我的关系"
            )
        self.undo.pop(key, None)
        name, note = prev[0], prev[1]
        temp_umo, temp_pair = (prev[3], prev[4]) if len(prev) > 4 else ("", None)
        old_entry = prev[5] if len(prev) > 5 else None
        old_meta = prev[6] if len(prev) > 6 else None
        if temp_umo and temp_pair:
            self.temp.setdefault(temp_umo, {})[uid] = [temp_pair[0], temp_pair[1], int(time.time())]
        else:
            self.temp.get(self.umo_of(event), {}).pop(uid, None)

        if not name:
            ok = await self.erase_relation(scope, uid)
            return "已撤销：关系恢复成没设置的样子。\n下一条消息起按默认的说话方式。" + self.saved_note(ok)
        if isinstance(old_entry, dict):
            self.profiles.setdefault(scope, {})[uid] = copy.deepcopy(old_entry)
            private = old_entry.get("private") or {}
            self.data.setdefault(scope, {})[uid] = str(private.get("primary") or name)
        else:
            self.data.setdefault(scope, {})[uid] = name
        if isinstance(old_meta, dict):
            self.meta.setdefault(scope, {})[uid] = copy.deepcopy(old_meta)
        entry = self.meta_of(scope, uid, create=True)
        if note:
            entry["note"] = note
        else:
            entry.pop("note", None)
        entry["at"] = int(time.time())
        ok = await self.save_data()
        out = [f"已撤销：关系回到「{self.format_relation(name)}」。"]
        if note:
            out.append(f"备注也一并恢复：{note}")
        if temp_pair:
            out.append(f"这个会话的临时关系也恢复为「{temp_pair[0]}」")
        return "\n".join(out) + self.saved_note(ok)

    async def do_clear(self, event, target_uid: Optional[str] = None) -> str:
        scope = await self.prepare_scope(event)
        uid = str(event.get_sender_id())
        qq = target_uid or uid
        if target_uid and not self.is_admin(event):
            return "只有管理员可以帮别人清除关系。"
        if not self.session_allowed(event):
            return SESSION_DENIED_TEXT
        had = qq in self.profiles.get(scope, {})
        temp_had = self.temp.get(self.umo_of(event), {}).get(qq) is not None
        if not had and not temp_had:
            return "还没给你设置过关系（撤销快照没动）。\n可选：关系列表"
        if not target_uid:
            self.remember(event, scope, qq)
        blocked = self.rate_take(event)
        if blocked:
            return blocked
        self.temp.get(self.umo_of(event), {}).pop(qq, None)
        ok = await self.erase_relation(scope, qq)
        back = (
            f"接下来按配置里的默认关系（{self.default_relation()}）对待。"
            if self.config.get("enable_default_relation", False)
            else "下一条消息起恢复默认的说话方式。"
        )
        bits = []
        if had:
            bits.append(f"已清除用户 {qq} 的关系，" if target_uid else "关系已清除，")
        if temp_had:
            bits.append("这个会话的临时关系也关了，")
        return "".join(bits) + back + "\n要回去发：关系 撤销" + self.saved_note(ok)

    async def do_note(self, event, text: str, target_uid: Optional[str] = None) -> str:
        scope = await self.prepare_scope(event)
        sender = str(event.get_sender_id())
        qq = target_uid or sender
        if target_uid and not self.is_admin(event):
            return "只有管理员可以帮别人加备注。"
        if not self.session_allowed(event):
            return SESSION_DENIED_TEXT
        raw = re.sub(r"^@\S+\s*", "", clean_relation_name(text))
        clearing = raw in ("清空", "清除", "删掉", "去掉", "不要了")
        if not raw:
            return texts.note_usage(self.max_note_len())
        blocked = self.rate_take(event)
        if blocked:
            return blocked
        umo = self.umo_of(event)
        if not target_uid and qq in self.temp.get(umo, {}):
            self.remember(event, scope, qq)
            if clearing:
                self.temp[umo][qq][1] = ""
            else:
                self.temp[umo][qq][1] = self._clean_note(raw)
                self.temp[umo][qq][2] = int(time.time())
            return (
                "已清掉这个会话的备注。" if clearing
                else f"已更新这个会话的备注：{self.temp[umo][qq][1]}"
            )
        if not clearing and qq not in self.profiles.get(scope, {}):
            return "还没给你设置过关系，先发「设置关系 恋人」再来加备注。"
        if not target_uid:
            self.remember(event, scope, qq)
        if clearing:
            if qq in self.profiles.get(scope, {}):
                ok = await self.set_note(scope, qq, "")
                return "已清掉备注，关系还在。" + self.saved_note(ok)
            return "本来就没有备注。"
        ok = await self.set_note(scope, qq, raw)
        prefix = f"已更新用户 {qq} 的备注：" if qq != sender else "已更新关系备注："
        return f"{prefix}{self._clean_note(raw)}" + self.saved_note(ok)

    async def do_mine(self, event) -> str:
        if not self.session_allowed(event):
            return SESSION_DENIED_TEXT
        await self.prepare_scope(event)
        profile, note, label, layer, scope, _uid = self.effective_profile(event)
        persona = self.scope_name(scope)
        if profile:
            lines = [f"你的关系：{self.format_relation(profile['primary'])}（{label}）"]
            lines.extend(self.profile_lines(profile)[1:])
            if layer == "public":
                lines.append("当前用的是公开层（群里）")
            if note:
                lines.append(f"备注：{note}")
            lines.append(f"人格：{persona}")
            if label == "临时":
                lines.append("只在这个会话有效。转成永久的：设置关系 " + str(profile["primary"]))
            else:
                lines.append("改细节 / 看注入预览：面板 → 用户 → 关系档案")
            return "\n".join(lines)
        if self.config.get("enable_default_relation", False):
            return (
                f"你的关系：{self.default_relation()}（默认）\n"
                "想换成别的：设置关系 恋人"
            )
        return "未设置关系\n可选：关系列表"

    # ==============================
    # 指令
    # ==============================
    @filter.command("设置关系")
    @_once_per_message
    async def set_relation(self, event: AstrMessageEvent, relation: GreedyStr = ""):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        yield event.plain_result(
            await self.do_set(event, str(relation), targets=self.at_targets(event))
        )

    @filter.command("清除关系")
    @_once_per_message
    async def clear_relation(self, event: AstrMessageEvent):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        yield event.plain_result(await self.do_clear(event, self.at_target(event)))

    @filter.command("关系备注")
    @_once_per_message
    async def relation_note(self, event: AstrMessageEvent, text: GreedyStr = ""):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        yield event.plain_result(await self.do_note(event, str(text), self.at_target(event)))

    @filter.command("我的关系")
    @_once_per_message
    async def my_relation(self, event: AstrMessageEvent):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        yield event.plain_result(await self.do_mine(event))

    @filter.command("关系列表")
    @_once_per_message
    async def relation_list(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        await self.prepare_scope(event)
        note = self.effective(event)[1] if self.relation_for(event) else ""
        yield event.plain_result(self.list_text(str(arg), note))

    @filter.command("关系帮助")
    @_once_per_message
    async def relation_help(self, event: AstrMessageEvent):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        yield event.plain_result(HELP_TEXT)

    @filter.command("关系")
    @_once_per_message
    async def relation_group(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        yield event.plain_result(await self.do_group(event, str(arg)))

    async def do_group(self, event, arg: str) -> str:
        parsed = parse_group_command(arg)
        if not parsed:
            return GROUP_HELP if not str(arg).strip() else GROUP_HELP + f"\n\n没认出「{arg}」。"
        action, rest = parsed
        if action == "set":
            return await self.do_set(event, rest, targets=self.at_targets(event))
        if action == "temp":
            return await self.do_temp(event, rest)
        if action == "undo":
            return await self.do_undo(event)
        if action == "clear":
            return await self.do_clear(event, self.at_target(event))
        if action == "note":
            return await self.do_note(event, rest, self.at_target(event))
        if action == "detail":
            if not rest:
                return texts.DETAIL_USAGE
            await self.prepare_scope(event)
            note = self.effective(event)[1] if self.relation_for(event) == rest else ""
            return self.detail_text(rest, note)
        if action == "admin":
            if not self.is_admin(event):
                return "权限不足"
            return await self.admin_text(rest)
        if action == "all":
            if not self.is_admin(event):
                return "权限不足"
            return await self.admin_text(rest, mode="all")
        if action == "stat":
            if not self.is_admin(event):
                return "权限不足"
            return await self.admin_text("", mode="stat")
        if action == "list":
            await self.prepare_scope(event)
            note = self.effective(event)[1] if self.relation_for(event) else ""
            return self.list_text(rest, note)
        if action == "help":
            return HELP_TEXT
        return GROUP_HELP

    @filter.custom_filter(BareCommandFilter)
    @_once_per_message
    async def bare_command(self, event: AstrMessageEvent):
        if not self.session_allowed(event):
            yield event.plain_result(SESSION_DENIED_TEXT)
            return
        parsed = parse_command(event.get_message_str())
        if not parsed:
            return
        action, arg = parsed
        if action == "set":
            text = await self.do_set(event, arg, targets=self.at_targets(event))
        elif action == "clear":
            text = await self.do_clear(event, self.at_target(event))
        elif action == "note":
            text = await self.do_note(event, arg, self.at_target(event))
        elif action == "mine":
            text = await self.do_mine(event)
        elif action == "list":
            await self.prepare_scope(event)
            note = self.effective(event)[1] if self.relation_for(event) else ""
            text = self.list_text(arg, note)
        elif action == "help":
            text = HELP_TEXT
        elif action == "group":
            text = await self.do_group(event, arg)
        else:
            text = HELP_TEXT
        yield event.plain_result(text)

    # ==============================
    # LLM 工具
    # ==============================
    @filter.llm_tool(name="set_relation")
    async def tool_set_relation(
        self, event: AstrMessageEvent, relation: str, note: str = "", confirm: bool = False
    ) -> str:
        '''设置用户与当前人格的关系。

        用户明确说“以后你是我女朋友/恋人/朋友”这类话时调用。关系名可以是预设名，
        也可以是用户自己的说法。详细性情、设定、刻度在面板里调，这里只设主关系。

        Args:
            relation(string): 关系名，例如 恋人、朋友、病娇、老师。
            note(string): 可选备注，通常是用户希望被称呼的名字。
            confirm(bool): 用户是否已经明确确认。默认 false，会先问一次。
        '''
        if not self.model_tool_enabled() or not self.session_allowed(event):
            return DENIED_TOOL
        scope = await self.prepare_scope(event)
        uid = str(event.get_sender_id())
        name, alias, candidates = resolve_relation_input(relation, self.fuzzy_enabled())
        if not name:
            if candidates:
                return "匹配到多个：" + "、".join(candidates) + "。请让用户说得更具体。"
            return "没认出这个关系名。可以直接用用户的原话当关系名，或者先问清楚。"
        pending = self.pending.get(scope, {}).get(uid)
        if pending and confirm and time.time() - int(pending[2]) <= PENDING_TTL:
            name = pending[0] or name
            note = pending[1] or note
            self.pending.get(scope, {}).pop(uid, None)
        elif self.require_confirm() and not confirm:
            self.pending.setdefault(scope, {})[uid] = [name, note, int(time.time())]
            return (
                f"先确认一下：要把关系设成「{self.format_relation(name)}」吗？"
                "用户点头后再用 confirm=true 调用一次。"
            )
        ok = await self.write_relation(scope, uid, name, "model", note=note or None)
        out = f"已把关系设为「{self.format_relation(name)}」。"
        if alias:
            out += f"（用户说的「{alias}」按「{name}」记）"
        if note:
            out += f"备注：{note}。"
        if not ok:
            out += self.save_problem()
        return out

    @filter.llm_tool(name="get_relation")
    async def tool_get_relation(self, event: AstrMessageEvent) -> str:
        '''读取当前用户与当前人格的关系档案。

        想知道“现在是什么关系”、或者要按当前关系调整称呼和态度时调用。
        '''
        if not self.model_tool_enabled() or not self.session_allowed(event):
            return DENIED_TOOL
        await self.prepare_scope(event)
        profile, note, label, layer, scope, _uid = self.effective_profile(event)
        if not profile:
            return "当前没有设置关系。"
        lines = [f"关系：{profile['primary']}（{profile.get('category') or '自定义'}，{label}）"]
        lines.extend(self.profile_lines(profile)[1:])
        if note:
            lines.append(f"备注：{note}")
        lines.append(f"人格：{self.scope_name(scope)}")
        if layer == "public":
            lines.append("当前是群里使用的公开层。")
        return "\n".join(lines)

    @filter.llm_tool(name="clear_relation")
    async def tool_clear_relation(self, event: AstrMessageEvent, force: bool = False) -> str:
        '''解除当前用户与当前人格的关系设定。

        用户明确说“忘掉关系/解除关系/不用这样了”时调用。临时关系在场时，
        默认拒绝；只有用户明确说“永久清掉”才传 force=true。

        Args:
            force(bool): 是否连临时关系一起永久清除。
        '''
        if not self.model_tool_enabled() or not self.session_allowed(event):
            return DENIED_TOOL
        scope = await self.prepare_scope(event)
        uid = str(event.get_sender_id())
        temp = self.temp_of(event, uid)
        if temp and not force:
            return "当前会话有临时关系。先确认用户要永久清除，再用 force=true。"
        if uid not in self.profiles.get(scope, {}) and not temp:
            return "本来就没有设定过关系，无需解除。"
        self.temp.get(self.umo_of(event), {}).pop(uid, None)
        ok = await self.erase_relation(scope, uid)
        return "已解除关系设定。请用平常的样子和用户说话，不要提起这件事。" + self.saved_note(ok)

    @filter.llm_tool(name="list_relations")
    async def tool_list_relations(self, event: AstrMessageEvent, keyword: str = "") -> str:
        '''列出可用的关系预设。

        用户想看有哪些关系可选、或者报了个名字让你确认时调用。

        Args:
            keyword(string): 分类名或关键词，留空则给分类总览。
        '''
        if not self.model_tool_enabled() or not self.session_allowed(event):
            return DENIED_TOOL
        if keyword:
            return self.list_text(keyword)
        cats = []
        for category, blurb in CATEGORY_BLURBS:
            cats.append(f"{category}（{len(names_of_category(category))} 条）：{blurb}")
        return (
            "可选关系分类：\n" + "\n".join(cats)
            + "\n\n最常用的是：朋友、知己、恋人、夫妻、家人、老师、老板、搭档、树洞、军师。"
            "也可以直接用用户自己的话当关系名。"
        )

    # ==============================
    # 注入
    # ==============================
    def default_hint_template(self) -> str:
        return "<relation>{text}</relation>"

    def render_hint(
        self,
        profile_or_name: Any,
        note: str = "",
        scope: str = "",
        uid: str = "",
        template: Optional[str] = None,
        layer: str = "private",
        meta_level: Optional[int] = None,
    ) -> str:
        level = self.meta_level() if meta_level is None else int(meta_level)
        if isinstance(profile_or_name, str):
            profile = profile_from_name(profile_or_name)
        else:
            profile = normalize_profile(profile_or_name)
        primary = str(profile.get("primary") or "").strip()
        if not primary:
            return ""
        if template is None:
            template = str(self.config.get("hint_template", "") or "")
        template = str(template).strip()
        if not template:
            return build_hint(profile, note, level)

        extra = profile_traits_text(profile)
        statement = relation_statement(profile)
        phrase = statement
        addon = ""
        if note and not looks_like_name(note):
            addon = "他补的一句：%s。" % note
        head = statement + ("（%s）" % extra if extra else "") + "。"
        if note and looks_like_name(note):
            head += "我称他%s。" % note
        body = head + dials_text(profile) + addon
        meta = relation_meta(primary, level)
        text = body + meta
        affection = 0
        phase = ""
        try:
            if scope and uid and primary:
                category = relation_category(primary)
                affection = self.core.affection(scope, uid, primary, category)
                phase = phase_of(affection)
        except Exception:
            affection = 0
            phase = ""
        values = {
            "phrase": phrase,
            "body": body,
            "text": text,
            "addon": addon,
            "note": note or "",
            "meta": meta,
            "relation": primary,
            "primary": primary,
            "traits": "、".join(profile.get("traits", []) or []),
            "setting": "、".join(profile.get("setting", []) or []),
            "distance": profile.get("distance", "有界"),
            "tension": profile.get("tension", "稳"),
            "expression": profile.get("expression", "直"),
            "initiative": profile.get("initiative", "中"),
            "possessiveness": profile.get("possessiveness", "中"),
            "core": core_text(profile).rstrip("。"),
            "layer": layer,
            "persona": self.scope_name(scope) if scope else "",
            "affection": affection,
            "phase": phase,
        }
        try:
            return template.format(**values)
        except (KeyError, IndexError, ValueError):
            logger.warning("[关系插件] 提示词模板有未知变量，已回退默认。")
            return build_hint(profile, note, self.meta_level())

    @filter.on_llm_request()
    async def inject_relation(self, event: AstrMessageEvent, req: ProviderRequest):
        try:
            if not self.session_allowed(event):
                return
            await self.prepare_scope(event)
            profile, note, _label, layer, scope, uid = self.effective_profile(event)
            if self.stat_enabled():
                self.core.bump(scope, uid)
                self.schedule_save()
            if not profile:
                return
            text = self.render_hint(profile, note, scope, uid, layer=layer)
            req.extra_user_content_parts.append(temp_text_part(text))
            logger.debug(
                "[关系插件] 注入档案 作用域:%s uid:%s 关系:%s 层:%s（%d 字）",
                scope, uid, profile.get("primary"), layer, len(text),
            )
        except Exception:
            logger.error("[关系插件] LLM注入异常")
            logger.error(traceback.format_exc())

    # ==============================
    # 通知 / 导出
    # ==============================
    async def notify_admin_change(
        self, scope: str, uid: str, before: str, after: str, src: str
    ) -> None:
        if not bool(self.config.get("notify_admin_on_change", False)):
            return
        text = "[关系变更] 人格 %s · QQ %s：%s → %s（%s）" % (
            self.scope_name(scope), uid, before or "（无）", after,
            SOURCE_LABELS.get(src, src),
        )
        logger.info("%s", text)
        umo = str(self.config.get("notify_umo", "") or "").strip()
        if not umo:
            return
        sender = getattr(self.context, "send_message", None)
        if not callable(sender):
            return
        try:
            from astrbot.api.message_components import Plain
            await sender(umo, [Plain(text=text)])
        except Exception:
            logger.warning("[关系插件] 管理员变更通知发送失败（已记日志）：%s", text)

    def schedule_export(self) -> None:
        if not bool(self.config.get("export_to_social", False)):
            return
        try:
            asyncio.get_running_loop().create_task(self._export_once())
        except RuntimeError:
            try:
                self.exporter.write()
            except Exception:
                logger.error(traceback.format_exc())

    async def _export_once(self) -> None:
        try:
            ok = self.exporter.write()
            if not ok:
                logger.debug(
                    "[关系插件] state.json 未写入：%s",
                    self.exporter.skipped_reason or self.exporter.last_error,
                )
        except Exception:
            logger.error("[关系插件] state.json 导出异常：%s", traceback.format_exc())

    async def heartbeat_loop(self) -> None:
        try:
            interval = max(5, int(self.config.get("export_interval_min", 20) or 20)) * 60
        except (TypeError, ValueError):
            interval = 20 * 60
        while True:
            try:
                await asyncio.sleep(interval)
                if bool(self.config.get("export_to_social", False)):
                    self.exporter.write()
            except asyncio.CancelledError:
                return
            except Exception:
                logger.error("[关系插件] 心跳异常：%s", traceback.format_exc())

    # ==============================
    # 面板 / 生命周期
    # ==============================
    def install_panel(self) -> None:
        if PanelApi is None:
            self.log_warn("面板模块不可用（%s），只提供指令与注入。" % _PANEL_IMPORT_ERROR)
            return
        if not bool(self.config.get("panel_enabled", True)):
            logger.info("[关系插件] 面板已在配置里关闭（panel_enabled）。")
            return
        try:
            self.panel = PanelApi(self)
            paths = self.panel.register_routes()
        except Exception:
            logger.error("[关系插件] 面板注册失败：%s", traceback.format_exc())
            return
        if paths:
            logger.info("[关系插件] 面板已注册 %d 个接口，页面在 views/关系面板/。", len(paths))
        else:
            self.log_warn("面板接口一个都没注册上（框架没有 register_web_api）。")

    async def terminate(self) -> None:
        # 先取消待落盘任务，再把内存完整写一次，避免重启丢增量。
        try:
            pending = getattr(self, "_save_task", None)
            if pending is not None and not pending.done():
                pending.cancel()
        except Exception:
            pass
        try:
            ok = await self.save_data()
            logger.info("[关系插件] 退出前落盘：%s", "成功" if ok else "跳过（只读或失败）")
        except Exception:
            logger.error("[关系插件] 退出前落盘异常：%s", traceback.format_exc())
        try:
            task = getattr(self, "_heartbeat_task", None)
            if task is not None and not task.done():
                task.cancel()
        except Exception:
            pass
        panel = getattr(self, "panel", None)
        if panel is not None:
            try:
                panel.unregister_routes()
            except Exception:
                pass

    version = "3.0.6"
    DATA_VERSION_LABEL = 5

    def log_warn(self, message: str) -> None:
        logger.warning("[关系插件] %s", message)

    def log_error(self, message: str) -> None:
        logger.error("[关系插件] %s", message)

    def is_admin(self, event: AstrMessageEvent) -> bool:
        admins = self.config.get("admin_qq", []) or []
        if str(event.get_sender_id()) in {str(x).strip() for x in admins if str(x).strip()}:
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False
