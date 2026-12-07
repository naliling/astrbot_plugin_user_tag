"""网页面板的 HTTP 接口。

面板只做展示和编辑草稿，所有落盘都回到 UserTagPlugin 的
write_profile / write_relation / erase_relation / set_note 这几个入口，
不另开一条直接改字典的路。

数据形状：
    scope（persona-id:<id> / unresolved） -> uid -> {private, public, use_public_in_group}
旧 BOT 桶在 legacy，只读；面板只能把它复制到某个作用域，不能删。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

try:  # pragma: no cover - 取决于 AstrBot 版本
    from astrbot.api.web import json_response as _json_response
    from astrbot.api.web import request as _request

    _WEB_API = True
except Exception:  # noqa: BLE001 - 老版本没有 astrbot.api.web
    from quart import jsonify as _json_response
    from quart import request as _request

    _WEB_API = False

from .profiles import (
    ALL_TRAITS,
    CATEGORY_BLURBS,
    CATEGORY_ORDER,
    DEPRECATED,
    DIAL_LABELS,
    DIAL_OPTIONS,
    POPULAR,
    PRESETS,
    SETTING_TAGS,
    TRAIT_GROUPS,
    normalize_profile,
)
from .relcore import (
    HIST_MAX,
    PHASE_STEPS,
    SOURCE_LABELS,
    category_range,
    phase_of,
)
from .relexport import CONTRACT_STALE_SECONDS

PAGE_API_PREFIX = "/astrbot_plugin_user_tag/page"

USERS_DEFAULT_LIMIT = 24
USERS_MAX_LIMIT = 200


def _arg(name: str, default: Any = "") -> Any:
    if _WEB_API:
        return _request.query.get(name, default)
    return _request.args.get(name, default)


def _header(name: str, default: str = "") -> str:
    try:
        return _request.headers.get(name, default)
    except Exception:
        return default


async def _body() -> Dict[str, Any]:
    try:
        if _WEB_API:
            data = await _request.json(default={})
        else:
            data = await _request.get_json(silent=True)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _respond(payload: Dict[str, Any], code: int = 200):
    if _WEB_API:
        return _json_response(payload)
    if code == 200:
        return _json_response(payload)
    return _json_response(payload), code


def _ok(data: Any = None, **extra: Any):
    body: Dict[str, Any] = {"ok": True}
    if data is not None:
        body["data"] = data
    body.update(extra)
    return _respond(body)


def _err(message: str, code: int = 400):
    return _respond({"ok": False, "error": str(message), "code": code}, code)


def _text(value: Any, limit: int = 240) -> str:
    return str(value or "").strip()[:limit]


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _fmt_time(stamp: Any) -> str:
    try:
        stamp = int(stamp)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))


class PanelApi:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._registered: List[str] = []
        self._unregistered = False

    # ------------------------------------------------------------------
    # 注册
    # ------------------------------------------------------------------
    def register_routes(self) -> List[str]:
        register = getattr(self.plugin.context, "register_web_api", None)
        if not callable(register):
            self.plugin.log_warn("当前 AstrBot 版本没有 register_web_api，面板接口未注册。")
            return []
        specs: List[Tuple[str, Any, List[str], str]] = [
            ("/overview", self.overview, ["GET"], "UserTag panel overview"),
            ("/personas", self.personas, ["GET"], "UserTag panel persona scopes"),
            ("/users", self.users, ["GET"], "UserTag panel user list"),
            ("/user", self.user_detail, ["GET"], "UserTag panel user detail"),
            ("/presets", self.presets, ["GET"], "UserTag panel relation library"),
            ("/preview", self.preview, ["GET", "POST"], "UserTag panel hint preview"),
            ("/profile/save", self.profile_save, ["POST"], "UserTag panel save profile"),
            ("/profile/layer", self.profile_layer, ["POST"], "UserTag panel toggle public layer"),
            ("/set", self.set_relation, ["POST"], "UserTag panel set relation"),
            ("/clear", self.clear_relation, ["POST"], "UserTag panel clear relation"),
            ("/note", self.set_note, ["POST"], "UserTag panel set note"),
            ("/group-set", self.set_group_relation, ["POST"], "UserTag panel set group relation"),
            ("/events", self.events, ["GET"], "UserTag panel change feed"),
            ("/meta", self.meta, ["GET"], "UserTag panel metadata"),
            ("/legacy", self.legacy, ["GET"], "UserTag panel legacy buckets"),
            ("/legacy/copy", self.legacy_copy, ["POST"], "UserTag panel copy legacy bucket"),
            ("/export/status", self.export_status, ["GET"], "UserTag panel export status"),
            ("/export/preview", self.export_preview, ["GET"], "UserTag panel export preview"),
            ("/export/run", self.export_run, ["POST"], "UserTag panel export run"),
        ]
        for route, handler, methods, desc in specs:
            path = f"{PAGE_API_PREFIX}{route}"
            try:
                register(path, self._guard(handler), methods, desc)
                self._registered.append(path)
            except Exception as exc:  # pragma: no cover - 框架差异
                self.plugin.log_warn(f"面板路由 {path} 注册失败：{exc}")
        return list(self._registered)

    def unregister_routes(self) -> None:
        if self._unregistered:
            return
        self._unregistered = True
        context = getattr(self.plugin, "context", None)
        for path in list(self._registered):
            for name in ("unregister_web_api", "remove_web_api", "unregister_route"):
                remover = getattr(context, name, None)
                if not callable(remover):
                    continue
                try:
                    remover(path)
                except Exception:
                    pass
                break
        self._registered = []

    def _guard(self, handler: Any):
        async def guarded(*args: Any, **kwargs: Any):
            if not bool(self.plugin.config.get("panel_enabled", True)):
                return _err("面板已在插件配置里关闭（panel_enabled）。", 404)
            token = _text(self.plugin.config.get("panel_token", ""), 120)
            if token:
                given = _text(_header("X-Rel-Token", ""), 120)
                if given != token:
                    return _err("面板令牌不正确（panel_token）。", 403)
            try:
                return await handler(*args, **kwargs)
            except Exception as exc:  # pragma: no cover - 兜底
                self.plugin.log_error(f"面板接口 {getattr(handler, '__name__', '?')} 出错：{exc}")
                return _err(f"内部错误：{exc}", 500)

        return guarded

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------
    async def overview(self):
        plugin = self.plugin
        rows = plugin.collect_rows()
        today = time.strftime("%Y-%m-%d", time.localtime())
        active_today = 0
        category_counter: Dict[str, int] = {}
        scope_counter: Dict[str, str] = {}
        expiring = 0
        ttl_days = _int(plugin.config.get("relation_ttl_days", 0), 0)
        for row in rows:
            scope = row.get("scope", "")
            scope_counter[scope] = row.get("scope_name", scope)
            if plugin.core.stat_of(scope, row["uid"]).get("days", {}).get(today):
                active_today += 1
            key = row.get("category") or "自定义"
            category_counter[key] = category_counter.get(key, 0) + 1
            if ttl_days > 0 and row.get("expired"):
                expiring += 1
        return _ok(
            {
                "scopes": [
                    {"scope": scope, "name": name, "count": sum(1 for r in rows if r.get("scope") == scope)}
                    for scope, name in sorted(scope_counter.items(), key=lambda item: item[1])
                ],
                "total_users": len(rows),
                "active_today": active_today,
                "expiring": expiring,
                "categories": [
                    {"name": name, "count": count}
                    for name, count in sorted(category_counter.items(), key=lambda item: -item[1])
                ],
                "personas": plugin.personas.list_personas(),
                "legacy_bots": [{"bot": bot, "count": len(users)} for bot, users in plugin.legacy.items()],
                "recent_events": [self._event_row(row) for row in plugin.core.recent_events(12)],
                "export": plugin.exporter.status(),
                "config": self._config_snapshot(),
                "generated_at": int(time.time()),
            }
        )

    async def personas(self):
        plugin = self.plugin
        items = plugin.personas.list_personas()
        known = {item["key"] for item in items}
        for scope in plugin.profiles:
            if scope not in known:
                items.append(plugin.scope_display(scope))
                known.add(scope)
        return _ok(
            {
                "items": items,
                "unresolved": plugin.scope_display("unresolved"),
                "legacy_bots": [{"bot": bot, "count": len(users)} for bot, users in plugin.legacy.items()],
            }
        )

    async def users(self):
        plugin = self.plugin
        q = _text(_arg("q", ""), 80).lower()
        scope_filter = _text(_arg("scope", _arg("bot", "")), 120)
        category_filter = _text(_arg("category", ""), 32)
        sort = _text(_arg("sort", "recent"), 16) or "recent"
        try:
            limit = max(
                1,
                min(USERS_MAX_LIMIT, _int(_arg("limit", USERS_DEFAULT_LIMIT), USERS_DEFAULT_LIMIT)),
            )
        except (TypeError, ValueError):
            limit = USERS_DEFAULT_LIMIT
        page = max(1, _int(_arg("page", 1), 1))

        rows: List[Dict[str, Any]] = []
        for row in plugin.collect_rows(scope_filter or None):
            if category_filter and row.get("category") != category_filter:
                continue
            if q:
                haystack = " ".join(
                    str(row.get(key, ""))
                    for key in ("uid", "relation", "note", "scope_name", "core")
                ).lower()
                if q not in haystack:
                    continue
            rows.append(row)

        if sort == "affection":
            rows.sort(key=lambda r: (-_int(r.get("affection")), -_int(r.get("at"))))
        elif sort == "name":
            rows.sort(key=lambda r: (r.get("relation", ""), r.get("uid", "")))
        elif sort == "uid":
            rows.sort(key=lambda r: r.get("uid", ""))
        else:
            rows.sort(key=lambda r: -_int(r.get("at")))

        total = len(rows)
        start = (page - 1) * limit
        return _ok(
            {
                "total": total,
                "page": page,
                "limit": limit,
                "pages": max(1, (total + limit - 1) // limit),
                "scopes": self._scope_options(),
                "items": [self._decorate_row(row) for row in rows[start: start + limit]],
            }
        )

    async def user_detail(self):
        plugin = self.plugin
        scope = _text(_arg("scope", _arg("bot", "")), 120)
        if not scope:
            scope = plugin.bots()[0] if plugin.bots() else "unresolved"
        uid = _text(_arg("uid", ""), 64)
        if not uid:
            return _err("缺少 uid。")
        row = self._user_row(scope, uid)
        if not row:
            return _err("没有这个人的档案。", 404)
        entry = plugin.profiles.get(scope, {}).get(uid) or {}
        private = entry.get("private") or {}
        public = entry.get("public") or {}
        core = plugin.core
        row["private"] = private
        row["public"] = public
        row["use_public_in_group"] = bool(entry.get("use_public_in_group", False))
        row["legacy_from"] = str(entry.get("legacy_from") or "")
        row["history"] = [
            {
                "at": item.get("at", 0),
                "at_text": _fmt_time(item.get("at")),
                "from": item.get("from", ""),
                "to": item.get("to", ""),
                "by": item.get("by", ""),
                "by_text": SOURCE_LABELS.get(item.get("by", ""), item.get("by", "")),
                "note": item.get("note", ""),
            }
            for item in reversed(core.hist_of(scope, uid))
        ][:HIST_MAX]
        groups = []
        for umo, users in (core.group_rel.get(scope, {}) or {}).items():
            relation = users.get(uid)
            if relation:
                groups.append({"umo": umo, "relation": relation})
        row["groups"] = groups
        row["trend"] = [
            {"date": day, "count": count}
            for day, count in core.recent_counts(scope, uid, 14)
        ]
        row["hint_preview"] = self._hint_preview(private, plugin.note_of(scope, uid), scope, uid)
        row["hint_public"] = (
            self._hint_preview(public, plugin.note_of(scope, uid), scope, uid)
            if public and public.get("primary") else ""
        )
        return _ok(row)

    async def presets(self):
        items = []
        for name, item in PRESETS.items():
            items.append(
                {
                    "name": name,
                    "primary": item.get("primary", name),
                    "category": item.get("category", ""),
                    "roleplay": bool(item.get("roleplay", False)),
                    "traits": list(item.get("traits", [])),
                    "setting": list(item.get("setting", [])),
                    "distance": item.get("distance", "有界"),
                    "tension": item.get("tension", "稳"),
                    "expression": item.get("expression", "直"),
                    "initiative": item.get("initiative", "中"),
                    "possessiveness": item.get("possessiveness", "中"),
                    "core": item.get("core", ""),
                }
            )
        return _ok(
            {
                "items": items,
                "categories": [
                    {"name": name, "blurb": blurb, "count": sum(1 for x in items if x["category"] == name)}
                    for name, blurb in CATEGORY_BLURBS
                ],
                "category_order": list(CATEGORY_ORDER),
                "trait_groups": [{"name": name, "items": list(values)} for name, values in TRAIT_GROUPS],
                "traits": list(ALL_TRAITS),
                "setting_tags": list(SETTING_TAGS),
                "dials": {
                    "distance": ["黏", "有界", "疏离"],
                    "tension": ["稳", "撩", "险"],
                    "expression": ["直", "敛", "拧"],
                    "initiative": ["低", "中", "高"],
                    "possessiveness": ["弱", "中", "强"],
                },
                "dial_labels": DIAL_LABELS,
                "deprecated": list(DEPRECATED),
                "popular": list(POPULAR),
            }
        )

    async def preview(self):
        plugin = self.plugin
        if _WEB_API or _request.method == "POST":
            payload = await self._json()
        else:
            payload = {}
        profile = payload.get("profile")
        note = str(payload.get("note", "") or "")
        layer = _text(payload.get("layer", "private"), 16) or "private"
        scope = _text(payload.get("scope", ""), 120)
        uid = _text(payload.get("uid", ""), 64)
        if not isinstance(profile, dict):
            profile = {}
        if not profile.get("primary"):
            if scope and uid:
                entry = plugin.profiles.get(scope, {}).get(uid) or {}
                profile = entry.get(layer) or entry.get("private") or {}
                if not note:
                    note = plugin.note_of(scope, uid)
        if not profile or not profile.get("primary"):
            return _err("没有可预览的档案。")
        try:
            text = plugin.render_hint(profile, note, scope, uid, layer=layer)
        except Exception as exc:
            return _err(f"预览失败：{exc}", 500)
        return _ok({"text": text, "profile": normalize_profile(profile), "note": note, "layer": layer})

    async def meta(self):
        plugin = self.plugin
        categories = []
        for name, blurb in CATEGORY_BLURBS:
            names = [key for key, item in PRESETS.items() if item.get("category") == name]
            lo, hi = category_range(name)
            categories.append(
                {
                    "name": name,
                    "blurb": blurb,
                    "count": len(names),
                    "names": names,
                    "affection": [lo, hi],
                }
            )
        return _ok(
            {
                "plugin_version": getattr(plugin, "version", ""),
                "data_version": getattr(plugin, "DATA_VERSION_LABEL", 5),
                "categories": categories,
                "phases": [{"name": name, "threshold": threshold} for name, threshold in PHASE_STEPS],
                "source_labels": SOURCE_LABELS,
                "scopes": self._scope_options(),
                "personas": plugin.personas.list_personas(),
                "legacy_bots": [{"bot": bot, "count": len(users)} for bot, users in plugin.legacy.items()],
                "load_error": str(getattr(plugin, "_load_error", "") or ""),
                "read_only": bool(getattr(plugin, "read_only", False)),
                "show_legacy_page": bool(plugin.config.get("show_legacy_page", True)),
                "config": self._config_snapshot(),
            }
        )

    async def events(self):
        limit = max(1, min(200, _int(_arg("limit", 50), 50)))
        rows = [self._event_row(row) for row in self.plugin.core.recent_events(limit)]
        return _ok({"items": rows})

    async def legacy(self):
        plugin = self.plugin
        if not bool(plugin.config.get("show_legacy_page", True)):
            return _ok({"items": [], "bots": [], "disabled": True})
        return _ok(
            {
                "items": plugin.legacy_rows(),
                "bots": [
                    {"bot": bot, "count": len(users)}
                    for bot, users in plugin.legacy.items()
                ],
                "scopes": self._scope_options(),
            }
        )

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------
    async def profile_save(self):
        plugin = self.plugin
        payload = await self._json()
        scope = _text(payload.get("scope", ""), 120)
        uid = _text(payload.get("uid", ""), 64)
        layer = _text(payload.get("layer", "private"), 16) or "private"
        profile = payload.get("profile")
        if not (scope and uid):
            return _err("缺少 scope 或 uid。")
        if not isinstance(profile, dict):
            return _err("缺少 profile。")
        note = payload.get("note")
        note_text = None if note is None else str(note)
        use_public = payload.get("use_public_in_group")
        ok = await plugin.write_profile(
            scope,
            uid,
            layer,
            profile,
            src="panel",
            note=note_text,
            use_public_in_group=None if use_public is None else bool(use_public),
        )
        row = self._user_row(scope, uid)
        return _ok({"saved": bool(ok), "scope": scope, "uid": uid, "user": row})

    async def profile_layer(self):
        plugin = self.plugin
        payload = await self._json()
        scope = _text(payload.get("scope", ""), 120)
        uid = _text(payload.get("uid", ""), 64)
        enabled = bool(payload.get("enabled", False))
        if not (scope and uid):
            return _err("缺少 scope 或 uid。")
        ok = await plugin.set_public_in_group(scope, uid, enabled)
        return _ok({"saved": bool(ok), "use_public_in_group": enabled})

    async def set_relation(self):
        plugin = self.plugin
        payload = await self._json()
        scope = _text(payload.get("scope", ""), 120)
        uid = _text(payload.get("uid", ""), 64)
        relation = _text(payload.get("relation"), 40)
        note = payload.get("note")
        if not (scope and uid):
            return _err("缺少 scope 或 uid。")
        if not relation:
            return _err("缺少 relation。")
        note_text = None if note is None else str(note)
        ok = await plugin.write_relation(scope, uid, relation, "panel", note_text)
        return _ok({"saved": bool(ok), "scope": scope, "uid": uid, "user": self._user_row(scope, uid)})

    async def clear_relation(self):
        plugin = self.plugin
        payload = await self._json()
        scope = _text(payload.get("scope", ""), 120)
        uid = _text(payload.get("uid", ""), 64)
        if not (scope and uid):
            return _err("缺少 scope 或 uid。")
        had = uid in (plugin.profiles.get(scope, {}) or {})
        ok = await plugin.erase_relation(scope, uid)
        return _ok({"saved": bool(ok), "scope": scope, "uid": uid, "had": had})

    async def set_note(self):
        plugin = self.plugin
        payload = await self._json()
        scope = _text(payload.get("scope", ""), 120)
        uid = _text(payload.get("uid"), 64)
        note = str(payload.get("note", "") or "")
        if not (scope and uid):
            return _err("缺少 scope 或 uid。")
        if uid not in (plugin.profiles.get(scope, {}) or {}):
            return _err("这个人还没有关系，先设置关系再写备注。")
        ok = await plugin.set_note(scope, uid, note)
        return _ok({"saved": bool(ok), "scope": scope, "uid": uid, "note": plugin.note_of(scope, uid)})

    async def set_group_relation(self):
        plugin = self.plugin
        payload = await self._json()
        scope = _text(payload.get("scope", ""), 120)
        umo = _text(payload.get("umo"), 160)
        uid = _text(payload.get("uid"), 64)
        relation = _text(payload.get("relation"), 40)
        if not (scope and umo and uid):
            return _err("缺少 scope、umo 或 uid。")
        plugin.core.group_set(scope, umo, uid, relation)
        ok = await plugin.save_data()
        plugin.core.push_event(
            "group", scope, uid,
            f"{umo} 群内关系改为 {relation or '（跟随全局）'}",
        )
        return _ok({"saved": bool(ok), "umo": umo, "relation": relation})

    async def legacy_copy(self):
        plugin = self.plugin
        payload = await self._json()
        bot = _text(payload.get("bot", ""), 64)
        scope = _text(payload.get("scope", ""), 120)
        uid = _text(payload.get("uid", ""), 64)
        if not bot:
            return _err("缺少 bot。")
        if not scope:
            return _err("缺少目标作用域 scope。")
        copied = await plugin.copy_legacy(bot, scope, uid)
        return _ok({"copied": int(copied), "bot": bot, "scope": scope, "uid": uid})

    async def export_status(self):
        return _ok(self.plugin.exporter.status())

    async def export_preview(self):
        try:
            data = self.plugin.exporter.preview()
        except Exception as exc:
            return _err(f"组装失败：{exc}", 500)
        return _ok({"payload": data, "stale_seconds": CONTRACT_STALE_SECONDS})

    async def export_run(self):
        payload = await self._json()
        force = bool(payload.get("force", False))
        ok = self.plugin.exporter.write(force=force)
        return _ok({"written": bool(ok), "status": self.plugin.exporter.status()})

    # ------------------------------------------------------------------
    # 行装配
    # ------------------------------------------------------------------
    def _scope_options(self) -> List[Dict[str, Any]]:
        plugin = self.plugin
        items = plugin.personas.list_personas()
        known = {item["key"] for item in items}
        for scope in plugin.profiles:
            if scope not in known:
                items.append(plugin.scope_display(scope))
                known.add(scope)
        if "unresolved" not in known:
            items.append(plugin.scope_display("unresolved"))
        return items

    def _decorate_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        out["bot"] = row.get("scope", "")
        out["nickname"] = row.get("note") if row.get("note") and len(str(row.get("note"))) <= 12 else row.get("uid", "")
        out["first_at"] = _int(row.get("first"), 0)
        out["first_text"] = _fmt_time(row.get("first"))
        out["last_at"] = _int(row.get("last"), 0)
        out["last_text"] = _fmt_time(row.get("last"))
        return out

    def _user_row(self, scope: str, uid: str) -> Optional[Dict[str, Any]]:
        plugin = self.plugin
        # 人格桶里查不到时，只读回退到「未解析」桶展示，不迁移。
        for one in (scope, "unresolved"):
            if one != scope and not (
                uid in plugin.profiles.get("unresolved", {})
                or uid in plugin.meta.get("unresolved", {})
            ):
                continue
            for row in plugin.collect_rows(one):
                if row.get("uid") == uid:
                    out = self._decorate_row(row)
                    out["scope"] = scope
                    return out
        return None

    def _hint_preview(self, profile: Any, note: str, scope: str = "", uid: str = "") -> str:
        try:
            if not isinstance(profile, dict) or not profile.get("primary"):
                return ""
            return self.plugin.render_hint(profile, note, scope, uid)
        except Exception:
            return ""

    def _event_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "at": row.get("at", 0),
            "at_text": _fmt_time(row.get("at")),
            "kind": row.get("kind", ""),
            "scope": row.get("bot", ""),
            "uid": row.get("uid", ""),
            "text": row.get("text", ""),
        }

    def _config_snapshot(self) -> Dict[str, Any]:
        plugin = self.plugin
        return {
            "panel_enabled": bool(plugin.config.get("panel_enabled", True)),
            "separate_group_relation": bool(plugin.config.get("separate_group_relation", False)),
            "relation_ttl_days": _int(plugin.config.get("relation_ttl_days", 0), 0),
            "affection_evolve": bool(plugin.config.get("affection_evolve", True)),
            "stat_enabled": bool(plugin.config.get("stat_enabled", True)),
            "rate_limit_per_min": _int(plugin.config.get("rate_limit_per_min", 0), 0),
            "export_to_social": bool(plugin.config.get("export_to_social", False)),
            "notify_admin_on_change": bool(plugin.config.get("notify_admin_on_change", False)),
            "meta_level": _int(plugin.config.get("meta_level", 1), 1),
            "hint_template": str(plugin.config.get("hint_template", "") or ""),
            "default_hint_template": plugin.default_hint_template(),
        }

    async def _json(self) -> Dict[str, Any]:
        try:
            payload = await _body()
        except Exception:
            payload = None
        return payload if isinstance(payload, dict) else {}
