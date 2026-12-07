"""人格作用域。

新版账本是：

    persona-id:<人格 id> -> 用户 QQ -> 关系档案

旧版的 bot QQ 桶不删除，单独放在 legacy；第一次在某个作用域里遇到该用户时，
只复制一份过去，之后两边各走各的。

这里不硬依赖 AstrBot 的具体版本：
- 有 conversation_manager + persona_manager 就按会话生效人格解析；
- 取不到就回退默认人格；
- 都没有就落到 unresolved，仍然允许设置关系，面板也能看到。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

PERSONA_ID_PREFIX = "persona-id:"
LEGACY_BOT_PREFIX = "legacy-bot:"
UNRESOLVED_SCOPE = "unresolved"
NO_PERSONA_MARKER = "[%None]"
CACHE_TTL = 600.0


@dataclass
class PersonaRef:
    key: str
    persona_id: str = ""
    name: str = ""
    source: str = "未解析"
    resolved: bool = False
    is_none: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "persona_id": self.persona_id,
            "name": self.name or self.persona_id or "未解析",
            "source": self.source,
            "resolved": self.resolved,
            "is_none": self.is_none,
        }


def unresolved_ref(source: str = "未解析到人格") -> PersonaRef:
    return PersonaRef(key=UNRESOLVED_SCOPE, name="未解析", source=source)


def persona_ref(persona_id: str, name: str = "", source: str = "会话生效人格") -> PersonaRef:
    pid = str(persona_id or "").strip()
    if not pid:
        return unresolved_ref("人格 id 为空")
    return PersonaRef(
        key=PERSONA_ID_PREFIX + pid,
        persona_id=pid,
        name=str(name or pid),
        source=source,
        resolved=True,
    )


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj.get(name)
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _persona_name(persona: Any) -> str:
    return str(_attr(persona, "name", "persona_name", default="") or "")


def _persona_id(persona: Any) -> str:
    return str(_attr(persona, "persona_id", "id", default="") or "")


class PersonaResolver:
    """按 umo 解析当前会话人格，并给出稳定的作用域键。"""

    def __init__(self, context: Any, logger: Any = None) -> None:
        self.context = context
        self.logger = logger
        self._cache: Dict[str, Any] = {}
        self._cache_at: Dict[str, float] = {}

    async def resolve(self, umo: str, refresh: bool = False) -> PersonaRef:
        key = str(umo or "")
        now = time.time()
        if not refresh and key in self._cache and now - self._cache_at.get(key, 0.0) < CACHE_TTL:
            return self._cache[key]
        ref = await self._resolve_uncached(key)
        self._cache[key] = ref
        self._cache_at[key] = now
        return ref

    async def _resolve_uncached(self, umo: str) -> PersonaRef:
        context = self.context
        manager = getattr(context, "persona_manager", None)
        conversation_manager = getattr(context, "conversation_manager", None)

        conversation_persona_id: Optional[str] = None
        if conversation_manager is not None and umo:
            try:
                conversation_id = await conversation_manager.get_curr_conversation_id(umo)
                if conversation_id:
                    conversation = await conversation_manager.get_conversation(umo, conversation_id)
                    conversation_persona_id = _attr(conversation, "persona_id", default=None)
            except Exception:
                conversation_persona_id = None

        if manager is not None and hasattr(manager, "resolve_selected_persona"):
            try:
                result = await manager.resolve_selected_persona(
                    umo=umo,
                    conversation_persona_id=conversation_persona_id,
                    platform_name="",
                    provider_settings=None,
                )
                if isinstance(result, (tuple, list)):
                    selected_id = result[0] if len(result) > 0 else None
                    selected = result[1] if len(result) > 1 else None
                else:
                    selected_id, selected = None, result
                if selected_id == NO_PERSONA_MARKER:
                    return PersonaRef(
                        key=UNRESOLVED_SCOPE,
                        name="未解析",
                        source="该会话显式不用人格",
                        is_none=True,
                    )
                if selected is not None:
                    pid = str(selected_id or _persona_id(selected) or _persona_name(selected) or "").strip()
                    if pid:
                        return persona_ref(
                            pid,
                            _persona_name(selected),
                            "会话生效人格" if conversation_persona_id else "默认人格",
                        )
            except Exception:
                if self.logger is not None:
                    self.logger.debug("[关系插件] resolve_selected_persona 失败，回退默认人格", exc_info=True)

        if manager is not None and hasattr(manager, "get_default_persona_v3"):
            try:
                default = await manager.get_default_persona_v3(umo)
                if default is not None:
                    pid = _persona_id(default) or _persona_name(default)
                    if pid:
                        return persona_ref(pid, _persona_name(default), "默认人格")
            except Exception:
                if self.logger is not None:
                    self.logger.debug("[关系插件] get_default_persona_v3 失败", exc_info=True)

        return unresolved_ref()

    def invalidate(self, umo: Optional[str] = None) -> None:
        if umo is None:
            self._cache.clear()
            self._cache_at.clear()
            return
        key = str(umo or "")
        self._cache.pop(key, None)
        self._cache_at.pop(key, None)

    # ------------------------------------------------------------------
    # 面板用：列出 AstrBot 里的人格
    # ------------------------------------------------------------------
    def list_personas(self) -> List[Dict[str, Any]]:
        manager = getattr(self.context, "persona_manager", None)
        out: List[Dict[str, Any]] = []
        seen = set()

        def add(pid: str, name: str, source: str = "人格") -> None:
            pid = str(pid or "").strip()
            if not pid or pid in seen:
                return
            seen.add(pid)
            out.append(
                {
                    "key": PERSONA_ID_PREFIX + pid,
                    "persona_id": pid,
                    "name": str(name or pid),
                    "source": source,
                }
            )

        personas = getattr(manager, "personas", None) if manager is not None else None
        if isinstance(personas, (list, tuple)):
            for item in personas:
                add(_persona_id(item), _persona_name(item), "人格")

        personas_v3 = getattr(manager, "personas_v3", None) if manager is not None else None
        if isinstance(personas_v3, (list, tuple)):
            for item in personas_v3:
                add(_persona_id(item) or _persona_name(item), _persona_name(item), "人格")

        return out


def is_persona_scope(scope: str) -> bool:
    return str(scope or "").startswith(PERSONA_ID_PREFIX)


def legacy_scope(bot_id: str) -> str:
    return LEGACY_BOT_PREFIX + str(bot_id or "default")


def scope_label(scope: str) -> str:
    text = str(scope or "")
    if text.startswith(PERSONA_ID_PREFIX):
        return text[len(PERSONA_ID_PREFIX):]
    if text.startswith(LEGACY_BOT_PREFIX):
        return "旧 BOT " + text[len(LEGACY_BOT_PREFIX):]
    if text == UNRESOLVED_SCOPE:
        return "未解析"
    return text
