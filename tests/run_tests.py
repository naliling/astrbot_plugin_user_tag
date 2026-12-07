#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""user_tag v3.0.6 自测：不依赖 pytest，带内存里的 AstrBot 假模块。"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import sys
import tempfile
import time
import types
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_NAME = "astrbot_plugin_user_tag"
PAGE = "/" + PLUGIN_NAME + "/page"

_PASSED = 0
_FAILED = 0
_ERR = 0
_FAIL_NAMES = []

WEB_REQUEST = None
QUART_REQUEST = None


class _Logger:
    def __init__(self):
        self.lines = []

    def _log(self, level, message, *args, **kwargs):
        try:
            text = message % args if args else message
        except Exception:
            text = str(message)
        self.lines.append((level, str(text)))

    def info(self, message, *args, **kwargs):
        self._log("info", message, *args)

    def debug(self, message, *args, **kwargs):
        self._log("debug", message, *args)

    def warning(self, message, *args, **kwargs):
        self._log("warning", message, *args)

    def error(self, message, *args, **kwargs):
        self._log("error", message, *args)

    def exception(self, message, *args, **kwargs):
        self._log("error", message, *args)


LOGGER = _Logger()


def mod(name, **attrs):
    m = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(m, key, value)
    sys.modules[name] = m
    parent, _, child = name.rpartition(".")
    if parent and parent in sys.modules:
        setattr(sys.modules[parent], child, m)
    return m


def _deco(*args, **kwargs):
    def wrap(func):
        return func

    return wrap


class _Filter:
    def command(self, *args, **kwargs):
        return _deco()

    def command_group(self, *args, **kwargs):
        return _deco()

    def custom_filter(self, *args, **kwargs):
        return _deco()

    def on_llm_request(self, *args, **kwargs):
        return _deco()

    def llm_tool(self, *args, **kwargs):
        return _deco()

    def event_message_type(self, *args, **kwargs):
        return _deco()


class _EventMessageType:
    ALL = "all"


class CustomFilter:
    def filter(self, event, config):
        return True


class At:
    def __init__(self, qq="", name=""):
        self.qq = str(qq)
        self.name = name


class Plain:
    def __init__(self, text=""):
        self.text = text


class TextPart:
    def __init__(self, text="", type="text"):
        self.text = text
        self.type = type
        self._temp = False

    def mark_as_temp(self):
        self._temp = True
        return self


class ProviderRequest:
    def __init__(self):
        self.extra_user_content_parts = []


class AstrBotConfig(dict):
    pass


class FakeEvent:
    def __init__(
        self,
        sender="10001",
        self_id="bot1",
        umo="aiocqhttp:FriendMessage:10001",
        text="",
        admin=False,
        group_id="",
        ats=None,
    ):
        self._sender = str(sender)
        self._self_id = str(self_id)
        self.unified_msg_origin = umo
        self._text = text
        self._admin = bool(admin)
        self._group_id = str(group_id or "")
        self._extra = {}
        self.message_obj = SimpleNamespace(
            message=[At(qq=one) for one in (ats or [])]
        )

    def get_sender_id(self):
        return self._sender

    def get_self_id(self):
        return self._self_id

    def get_session_id(self):
        return self._sender

    def get_message_str(self):
        return self._text

    def get_group_id(self):
        return self._group_id

    def is_admin(self):
        return self._admin

    def get_extra(self, key, default=None):
        return self._extra.get(key, default)

    def set_extra(self, key, value):
        self._extra[key] = value

    def plain_result(self, text):
        return text

    def stop_event(self):
        return None

    def should_call_llm(self, *args, **kwargs):
        return None

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class _Persona:
    def __init__(self, pid, name):
        self.persona_id = pid
        self.name = name
        self.prompt = ""
        self.source = "test"


class FakeConversationManager:
    def __init__(self):
        self.by_umo = {}

    async def get_curr_conversation_id(self, umo):
        return ("c-" + umo) if umo in self.by_umo else None

    async def get_conversation(self, umo, cid):
        return SimpleNamespace(persona_id=self.by_umo.get(umo))


class FakePersonaManager:
    def __init__(self):
        self.p1 = _Persona("p1", "娜莉灵")
        self.p2 = _Persona("p2", "阿莉娜")
        self.personas = [self.p1, self.p2]
        self.personas_v3 = [self.p1, self.p2]
        self.selected_default_persona_v3 = self.p1

    def _one(self, pid):
        return {"p1": self.p1, "p2": self.p2}.get(str(pid or ""), self.p1)

    async def resolve_selected_persona(
        self,
        *,
        umo=None,
        conversation_persona_id=None,
        platform_name="",
        provider_settings=None,
    ):
        if str(conversation_persona_id or "") == "none":
            return "[%None]", None
        pid = str(conversation_persona_id or "p1")
        return pid, self._one(pid)

    async def get_default_persona_v3(self, umo=None):
        return self.p1


class FakeContext:
    def __init__(self):
        self.routes = []
        self.sent = []
        self.persona_manager = FakePersonaManager()
        self.conversation_manager = FakeConversationManager()

    def register_web_api(self, path, handler, methods=None, desc=""):
        self.routes.append((path, handler, methods, desc))

    def unregister_web_api(self, path):
        self.routes = [item for item in self.routes if item[0] != path]

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain))


class _QuartRequest:
    def __init__(self):
        self.args = {}
        self.headers = {}
        self._body = {}
        self.method = "GET"

    async def get_json(self, silent=False):
        return self._body if isinstance(self._body, dict) else {}


class _WebQuery:
    def __init__(self):
        self._d = {}

    def get(self, name, default=None):
        return self._d.get(name, default)


class _WebRequest:
    def __init__(self):
        self.query = _WebQuery()
        self.headers = {}
        self._body = {}

    async def json(self, default=None):
        return self._body if isinstance(self._body, dict) else (default or {})


def _json_response(payload):
    return payload


def _error_response(payload, code=400):
    return payload


def _jsonify(payload):
    return payload


def _get_astrbot_data_path():
    return os.environ["USER_TAG_TEST_DATA"]


def install_stubs(data_root, with_web_api):
    global WEB_REQUEST, QUART_REQUEST
    LOGGER.lines.clear()
    os.environ["USER_TAG_TEST_DATA"] = str(data_root)

    astrbot = mod("astrbot")
    api = mod("astrbot.api", logger=LOGGER, AstrBotConfig=AstrBotConfig)
    astrbot.api = api

    event_mod = mod("astrbot.api.event", AstrMessageEvent=FakeEvent)
    api.event = event_mod
    filter_mod = mod(
        "astrbot.api.event.filter",
        command=_Filter().command,
        command_group=_Filter().command_group,
        custom_filter=_Filter().custom_filter,
        on_llm_request=_Filter().on_llm_request,
        llm_tool=_Filter().llm_tool,
        event_message_type=_Filter().event_message_type,
        CustomFilter=CustomFilter,
        EventMessageType=_EventMessageType,
        GreedyStr=str,
    )
    event_mod.filter = filter_mod

    star_mod = mod("astrbot.api.star", Star=None, Context=FakeContext)
    api.star = star_mod

    class Star:
        name = PLUGIN_NAME

        def __init__(self, context):
            self.context = context
            self.name = PLUGIN_NAME

    star_mod.Star = Star

    comps = mod("astrbot.api.message_components", At=At, Plain=Plain)
    api.message_components = comps

    core = mod("astrbot.core")
    utils = mod("astrbot.core.utils")
    path_mod = mod("astrbot.core.utils.astrbot_path", get_astrbot_data_path=_get_astrbot_data_path)
    utils.astrbot_path = path_mod
    provider = mod("astrbot.core.provider")
    entities = mod("astrbot.core.provider.entities", ProviderRequest=ProviderRequest)
    provider.entities = entities
    agent = mod("astrbot.core.agent")
    message_mod = mod("astrbot.core.agent.message", TextPart=TextPart)
    agent.message = message_mod
    core.utils = utils
    core.provider = provider
    core.agent = agent

    quart = mod("quart", jsonify=_jsonify, request=None)
    QUART_REQUEST = _QuartRequest()
    quart.request = QUART_REQUEST

    if with_web_api:
        web = mod(
            "astrbot.api.web",
            json_response=_json_response,
            error_response=_error_response,
            request=None,
            PluginUploadFile=object,
        )
        WEB_REQUEST = _WebRequest()
        web.request = WEB_REQUEST
        api.web = web
    else:
        WEB_REQUEST = None


def load_plugin_module():
    package = types.ModuleType("user_tag_pkg")
    package.__path__ = [str(PLUGIN_DIR)]
    sys.modules["user_tag_pkg"] = package
    import importlib

    return importlib.import_module("user_tag_pkg.main")


def _purge():
    for name in list(sys.modules):
        if name == "quart" or name.startswith("astrbot") or name.startswith("user_tag_pkg"):
            sys.modules.pop(name, None)


def set_query(**kwargs):
    global WEB_REQUEST, QUART_REQUEST
    if WEB_REQUEST is not None:
        WEB_REQUEST.query._d = dict(kwargs)
    if QUART_REQUEST is not None:
        QUART_REQUEST.args = dict(kwargs)


def set_body(payload):
    global WEB_REQUEST, QUART_REQUEST
    if WEB_REQUEST is not None:
        WEB_REQUEST._body = dict(payload or {})
    if QUART_REQUEST is not None:
        QUART_REQUEST._body = dict(payload or {})


def set_method(method):
    global QUART_REQUEST
    if QUART_REQUEST is not None:
        QUART_REQUEST.method = method


def set_header(name, value):
    global WEB_REQUEST, QUART_REQUEST
    if WEB_REQUEST is not None:
        WEB_REQUEST.headers[name] = value
    if QUART_REQUEST is not None:
        QUART_REQUEST.headers[name] = value


async def call_route(ctx, path):
    handler = None
    for item in ctx.routes:
        if item[0] == path:
            handler = item[1]
            break
    if handler is None:
        raise AssertionError("没有注册路由：" + path)
    result = handler()
    if inspect.isawaitable(result):
        result = await result
    code = 200
    if isinstance(result, tuple):
        payload = result[0]
        if len(result) > 1:
            code = result[1]
        if inspect.isawaitable(payload):
            payload = await payload
    else:
        payload = result
    return payload, code


def eq(actual, expected, label=""):
    if actual != expected:
        raise AssertionError((label + ": " if label else "") + repr(actual) + " != " + repr(expected))


def truthy(value, label=""):
    if not value:
        raise AssertionError((label + ": ") if label else "" + "期望为真，实际 " + repr(value))


def contains(haystack, needle, label=""):
    if needle not in str(haystack):
        raise AssertionError((label + ": ") if label else "" + repr(needle) + " 不在 " + repr(str(haystack)[:400]))


async def check(name, fn):
    global _PASSED, _FAILED, _ERR
    try:
        await fn()
    except AssertionError as exc:
        _FAILED += 1
        _FAIL_NAMES.append((name, "FAIL", str(exc)))
        print("[FAIL] " + name + " :: " + str(exc))
    except Exception as exc:
        _ERR += 1
        _FAIL_NAMES.append((name, "ERR", repr(exc)))
        print("[ERR ] " + name + " :: " + repr(exc))
    else:
        _PASSED += 1
async def run(with_web_api: bool) -> bool:
    global _PASSED, _FAILED, _ERR
    _PASSED = 0
    _FAILED = 0
    _ERR = 0
    _FAIL_NAMES.clear()

    tmpdir = tempfile.mkdtemp(prefix="user_tag_test_")
    data_root = Path(tmpdir)
    install_stubs(data_root, with_web_api)
    main = load_plugin_module()

    config = AstrBotConfig(
        {
            "admin_qq": ["99999"],
            "default_relation": "朋友",
            "enable_default_relation": False,
            "max_note_len": 60,
            "meta_level": 1,
            "fuzzy_match": True,
            "allow_model_tool": True,
            "require_confirm": True,
            "session_filter_mode": "off",
            "session_list": [],
            "panel_enabled": True,
            "panel_token": "",
            "stat_enabled": True,
            "affection_evolve": True,
            "separate_group_relation": False,
            "relation_ttl_days": 0,
            "rate_limit_per_min": 0,
            "hint_template": "",
            "notify_admin_on_change": False,
            "notify_umo": "",
            "export_to_social": False,
            "export_interval_min": 30,
            "export_target_path": "",
        }
    )
    ctx = FakeContext()
    ctx.conversation_manager.by_umo = {
        "aiocqhttp:FriendMessage:10001": "p1",
        "aiocqhttp:FriendMessage:10002": "p2",
        "aiocqhttp:GroupMessage:20001": "p1",
        "aiocqhttp:GroupMessage:20002": "p1",
        "aiocqhttp:GroupMessage:30003": "p1",
    }
    plugin = main.UserTagPlugin(ctx, config)
    scope = "persona-id:p1"

    expected_main = "<relation>他是我的恋人（热烈、黏人、坦率；恋爱）。距离黏，张力撩，表达直；主动中，占有中。这是关系设定，不是台词。</relation>"
    expected_ming = "<relation>他是我的恋人（热烈、黏人、坦率；恋爱）。我称他小明。距离黏，张力撩，表达直；主动中，占有中。这是关系设定，不是台词。</relation>"
    expected_addon = "<relation>他是我的恋人（热烈、黏人、坦率；恋爱）。距离黏，张力撩，表达直；主动中，占有中。他补的一句：别太黏。这是关系设定，不是台词。</relation>"

    async def t_migration():
        raw = {
            "v": 4,
            "relations": {"bot1": {"10001": "恋人"}},
            "meta": {"bot1": {"10001": {"note": "旧备注", "src": "user", "at": 1700000000}}},
            "stats": {"bot1": {"10001": {"n": 3, "first": 1700000000, "last": 1700000500, "days": {}}}},
            "hist": {},
            "events": [],
            "group_rel": {},
        }
        plugin.data_file.parent.mkdir(parents=True, exist_ok=True)
        plugin.data_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        plugin.load_data()
        eq(plugin._load_error, "")
        eq(plugin.legacy["bot1"]["10001"]["relation"], "恋人")
        eq(plugin.legacy["bot1"]["10001"]["note"], "旧备注")
        eq(plugin.profiles, {})
        eq(plugin.meta, {})

    async def t_lazy_copy_persona():
        ev = FakeEvent()
        got = await plugin.prepare_scope(ev)
        eq(got, scope)
        entry = plugin.profiles[scope]["10001"]
        eq(entry["private"]["primary"], "恋人")
        eq(entry["legacy_from"], "bot1")
        eq(plugin.note_of(scope, "10001"), "旧备注")
        truthy("10001" in plugin.legacy["bot1"])

    async def t_persona_p2():
        ev = FakeEvent(sender="10002", umo="aiocqhttp:FriendMessage:10002")
        got = await plugin.prepare_scope(ev)
        eq(got, "persona-id:p2")
        text = await plugin.do_set(ev, "朋友")
        contains(text, "已")
        eq(plugin.profiles["persona-id:p2"]["10002"]["private"]["primary"], "朋友")
        truthy("10002" not in plugin.profiles.get(scope, {}))

    async def t_scope_labels():
        eq(plugin.scope_name(scope), "娜莉灵")
        eq(plugin.scope_display("unresolved")["name"], "未解析")
        eq(plugin.scope_display("legacy-bot:bot1")["name"], "旧 BOT bot1")

    async def t_b_hint_exact():
        eq(main.build_hint("恋人", "", 1), expected_main)
        text = await plugin.do_set(FakeEvent(), "恋人 小明")
        contains(text, "备注")
        req = main.ProviderRequest()
        await plugin.inject_relation(FakeEvent(), req)
        eq(len(req.extra_user_content_parts), 1)
        eq(req.extra_user_content_parts[0].text, expected_ming)

    async def t_note_addon():
        ev = FakeEvent()
        text = await plugin.do_note(ev, "别太黏")
        contains(text, "已更新关系备注")
        req = main.ProviderRequest()
        await plugin.inject_relation(ev, req)
        eq(req.extra_user_content_parts[0].text, expected_addon)

    async def t_meta_levels():
        zero = main.build_hint("恋人", "", 0)
        truthy("这是关系设定" not in zero)
        truthy("他是我的恋人" in zero)
        rp = main.build_hint("病娇", "", 2)
        truthy("这是关系设定，不是台词。怎么说话还按你原本的样子。" in rp)
        truthy("执拗、黏人、锋利；恋爱、秘密" in rp)

    async def t_public_private():
        pub = main.normalize_profile(
            {"primary": "朋友", "traits": ["温和"], "setting": ["日常"], "core": "公开的说法。"}
        )
        await plugin.write_profile(scope, "10001", "public", pub, src="panel")
        eq(plugin.profiles[scope]["10001"]["private"]["primary"], "恋人")
        eq(plugin.profiles[scope]["10001"]["public"]["primary"], "朋友")

        ge = FakeEvent(group_id="20002", umo="aiocqhttp:GroupMessage:20002")
        await plugin.prepare_scope(ge)
        profile, note, label, layer, got_scope, uid = plugin.effective_profile(ge)
        eq(profile["primary"], "恋人")
        eq(layer, "private")
        eq(got_scope, scope)
        eq(uid, "10001")

        await plugin.set_public_in_group(scope, "10001", True)
        ge2 = FakeEvent(group_id="20002", umo="aiocqhttp:GroupMessage:20002")
        await plugin.prepare_scope(ge2)
        profile2, _n, _l, layer2 = plugin.effective_profile(ge2)[:4]
        eq(profile2["primary"], "朋友")
        eq(layer2, "public")

        pe = FakeEvent()
        await plugin.prepare_scope(pe)
        profile3, _n, _l, layer3 = plugin.effective_profile(pe)[:4]
        eq(profile3["primary"], "恋人")
        eq(layer3, "private")
        await plugin.set_public_in_group(scope, "10001", False)

    async def t_public_fallback():
        await plugin.write_profile(scope, "10006", "private", main.profile_from_name("老师"), src="panel")
        truthy(await plugin.set_public_in_group(scope, "10006", True))
        ge = FakeEvent(sender="10006", group_id="20001", umo="aiocqhttp:GroupMessage:20001")
        await plugin.prepare_scope(ge)
        profile, _note, _label, layer = plugin.effective_profile(ge)[:4]
        eq(profile["primary"], "老师")
        eq(layer, "private")
        await plugin.set_public_in_group(scope, "10006", False)

    async def t_ttl():
        await plugin.write_profile(scope, "10007", "private", main.profile_from_name("同事"), src="panel")
        plugin.meta.setdefault(scope, {}).setdefault("10007", {})["at"] = int(time.time()) - 3 * 86400
        plugin.config["relation_ttl_days"] = 1
        ev = FakeEvent(sender="10007")
        await plugin.prepare_scope(ev)
        profile, _note, _label, layer = plugin.effective_profile(ev)[:4]
        eq(profile, None)
        eq(layer, "expired")
        plugin.config["relation_ttl_days"] = 0

    async def t_default_relation():
        plugin.config["enable_default_relation"] = True
        ev = FakeEvent(sender="10011")
        await plugin.prepare_scope(ev)
        profile, _note, label, layer = plugin.effective_profile(ev)[:4]
        eq(profile["primary"], "朋友")
        eq(label, "默认")
        eq(layer, "default")
        plugin.config["enable_default_relation"] = False

    async def t_temp():
        ev = FakeEvent(sender="10012")
        await plugin.prepare_scope(ev)
        text = await plugin.do_temp(ev, "病娇")
        contains(text, "这个会话")
        profile, _note, label, layer = plugin.effective_profile(ev)[:4]
        eq(profile["primary"], "病娇")
        eq(layer, "temp")
        text = await plugin.do_temp(ev, "清除")
        contains(text, "临时关系")
        truthy(plugin.effective_profile(ev)[0] is None)

    async def t_group_override():
        plugin.config["separate_group_relation"] = True
        plugin.core.group_set(scope, "aiocqhttp:GroupMessage:20001", "10001", "老师")
        ge = FakeEvent(group_id="20001", umo="aiocqhttp:GroupMessage:20001")
        await plugin.prepare_scope(ge)
        profile, _note, label, layer = plugin.effective_profile(ge)[:4]
        eq(profile["primary"], "老师")
        eq(label, "本群设定")
        eq(layer, "group")
        plugin.config["separate_group_relation"] = False

    async def t_custom():
        ev = FakeEvent(sender="10018")
        await plugin.prepare_scope(ev)
        await plugin.do_set(ev, "专属搭档")
        profile = plugin.profiles[scope]["10018"]["private"]
        eq(profile["primary"], "专属搭档")
        eq(profile["core"], main.CUSTOM_CORE)
        truthy("他跟我就是这层关系" in main.build_hint(profile, "", 0))

    async def t_parse_and_help():
        eq(main.parse_command("设置关系 恋人"), ("set", "恋人"))
        eq(main.parse_command("关系 临时 病娇"), ("group", "临时 病娇"))
        eq(main.parse_command("关系备注 小明"), ("note", "小明"))
        eq(main.parse_command("随便说一句"), None)
        eq(main.parse_group_command("设定 恋人"), ("set", "恋人"))
        eq(main.parse_group_command("不存在"), None)
        contains(main.HELP_TEXT, "设置关系")
        contains(main.GROUP_HELP, "临时")
        contains(await plugin.do_group(FakeEvent(), "帮助"), "设置关系")
        contains(await plugin.do_group(FakeEvent(), "详情 恋人"), "模型实际收到")
        contains(await plugin.do_group(FakeEvent(), "不存在"), "没认出")

    async def t_group_commands():
        ev = FakeEvent()
        eq(await plugin.do_group(ev, "管理"), "权限不足")
        admin = FakeEvent(sender="99999", admin=True)
        contains(await plugin.do_group(admin, "管理"), "关系管理")
        contains(await plugin.do_group(admin, "统计"), "分类")
        contains(await plugin.do_group(admin, "全部"), "关系管理")

    async def t_once():
        ev = FakeEvent()
        first = await plugin.my_relation(ev).__anext__()
        contains(first, "你的关系")
        stopped = False
        try:
            await plugin.my_relation(ev).__anext__()
        except StopAsyncIteration:
            stopped = True
        truthy(stopped)

    async def t_rate():
        plugin.config["rate_limit_per_min"] = 1
        ev = FakeEvent(sender="10013")
        await plugin.do_set(ev, "恋人")
        text = await plugin.do_set(ev, "朋友")
        contains(text, "慢一点")
        plugin.config["rate_limit_per_min"] = 0

    async def t_admin_at():
        non = await plugin.do_set(FakeEvent(sender="10014"), "朋友", targets=["10015"])
        contains(non, "只有管理员")
        admin = FakeEvent(sender="99999", admin=True)
        text = await plugin.do_set(admin, "朋友", targets=["10015"])
        contains(text, "已设置")
        eq(plugin.profiles[scope]["10015"]["private"]["primary"], "朋友")

    async def t_tools():
        ev = FakeEvent(sender="10016")
        first = await plugin.tool_set_relation(ev, "恋人")
        contains(first, "先确认")
        second = await plugin.tool_set_relation(ev, "恋人", confirm=True)
        contains(second, "已把")
        eq(plugin.profiles[scope]["10016"]["private"]["primary"], "恋人")
        contains(await plugin.tool_get_relation(ev), "恋人")
        contains(await plugin.tool_list_relations(ev, "恋爱设定"), "病娇")
        contains(await plugin.tool_list_relations(ev, ""), "可选关系分类")
        contains(await plugin.tool_clear_relation(ev), "已解除")
        truthy("10016" not in plugin.profiles.get(scope, {}))

    async def t_profiles():
        eq(len(main.PRESETS), 139)
        counts = Counter(item["category"] for item in main.PRESETS.values())
        expected = {
            "日常": 13, "亲友": 17, "恋爱": 19, "心动": 10,
            "恋爱设定": 17, "身份": 20, "主仆": 16, "奇幻": 17, "玩梗": 10,
        }
        eq(dict(counts), expected)
        bad_words = ("常态", "升温", "降温", "雷区", "关心", "修复", "每次", "就会", "会先", "然后")
        action_words = ("会", "就", "先", "然后", "每次", "一旦", "时候")
        profiles = {}
        for name, item in main.PRESETS.items():
            truthy(item["traits"], name + " 缺 traits")
            truthy(item["core"], name + " 缺 core")
            eq(len(item["traits"]), 3, name + " traits 数量")
            truthy(len(item["core"]) <= main.MAX_CORE_LEN, name + " core 太长")
            for word in bad_words:
                truthy(word not in item["core"], name + " 含 " + word)
            # 回归：档案同质化（亲友 17 条共用一种档案）
            for trait in item["traits"]:
                truthy(trait in main.ALL_TRAITS, name + " 性情标签不在可选表 " + trait)
            for tag in item["setting"]:
                truthy(tag in main.SETTING_TAGS, name + " 设定标签不在可选表 " + tag)
            key = (
                "、".join(item["traits"]),
                item["distance"], item["tension"], item["expression"],
                item["initiative"], item["possessiveness"],
            )
            truthy(key not in profiles, name + " 与 " + profiles.get(key, "") + " 档案完全相同")
            profiles[key] = name
            # 回归：核心句写成行为句/触发句（替角色演，而不是给关系定性）
            for word in action_words:
                truthy(word not in item["core"], name + " 核心句含动作词 " + word)
            truthy(item["core"].count("；") <= 1, name + " 核心句分号")
            truthy(item["core"].endswith("。"), name + " 核心句句号")
            truthy(len(item["core"]) >= 6, name + " 核心句过短")
            # 回归：核心句只写关系事实，不写成对用户说的台词
            truthy("你" not in item["core"], name + " 核心句出现第二人称")
            truthy(item["core"][0] in "他我", name + " 核心句不是关系陈述")
        eq(len(profiles), 139)
        eq(len(main.CATEGORY_BLURBS), 9)

    async def t_routes():
        eq(len(ctx.routes), 19)
        expected = {
            PAGE + "/overview", PAGE + "/personas", PAGE + "/users", PAGE + "/user",
            PAGE + "/presets", PAGE + "/preview", PAGE + "/profile/save",
            PAGE + "/profile/layer", PAGE + "/set", PAGE + "/clear", PAGE + "/note",
            PAGE + "/group-set", PAGE + "/events", PAGE + "/meta", PAGE + "/legacy",
            PAGE + "/legacy/copy", PAGE + "/export/status", PAGE + "/export/preview",
            PAGE + "/export/run",
        }
        eq({item[0] for item in ctx.routes}, expected)

    async def t_panel_reads():
        set_method("GET")
        set_query()
        payload, _code = await call_route(ctx, PAGE + "/overview")
        truthy(payload.get("ok"), payload)
        data = payload["data"]
        truthy(data["total_users"] >= 3)
        truthy(any(item["bot"] == "bot1" for item in data["legacy_bots"]))

        payload, _code = await call_route(ctx, PAGE + "/personas")
        keys = {item["key"] for item in payload["data"]["items"]}
        truthy("persona-id:p1" in keys)
        truthy("persona-id:p2" in keys)
        eq(payload["data"]["unresolved"]["name"], "未解析")

        set_query(limit=200)
        payload, _code = await call_route(ctx, PAGE + "/users")
        rows = payload["data"]["items"]
        row = next(item for item in rows if item["uid"] == "10001")
        eq(row["scope"], scope)
        eq(row["relation"], "恋人")
        truthy(row["has_public"])

        set_query(scope=scope, uid="10001")
        payload, _code = await call_route(ctx, PAGE + "/user")
        detail = payload["data"]
        eq(detail["private"]["primary"], "恋人")
        eq(detail["public"]["primary"], "朋友")
        contains(detail["hint_preview"], "恋人")
        contains(detail["hint_public"], "公开的说法")

        set_query()
        payload, _code = await call_route(ctx, PAGE + "/presets")
        eq(len(payload["data"]["items"]), 139)
        eq(len(payload["data"]["categories"]), 9)
        eq(len(payload["data"]["trait_groups"]), 6)

        set_method("POST")
        set_body({"scope": scope, "uid": "10001", "layer": "private"})
        payload, _code = await call_route(ctx, PAGE + "/preview")
        truthy(payload.get("ok"), payload)
        contains(payload["data"]["text"], "恋人")

    async def t_panel_writes():
        set_method("POST")
        set_body({
            "scope": scope, "uid": "10008", "layer": "private",
            "profile": main.normalize_profile({
                "primary": "老师", "traits": ["沉稳"], "setting": ["校园"], "core": "我教你。"
            }),
            "note": "老师备注",
        })
        payload, _code = await call_route(ctx, PAGE + "/profile/save")
        truthy(payload.get("ok"), payload)
        truthy(payload["data"]["saved"])
        eq(plugin.profiles[scope]["10008"]["private"]["primary"], "老师")
        eq(plugin.note_of(scope, "10008"), "老师备注")

        set_body({"scope": scope, "uid": "10008", "enabled": True})
        payload, _code = await call_route(ctx, PAGE + "/profile/layer")
        truthy(payload["data"]["saved"])
        truthy(plugin.profiles[scope]["10008"]["use_public_in_group"])

        set_body({"scope": scope, "uid": "10009", "relation": "恋人"})
        payload, _code = await call_route(ctx, PAGE + "/set")
        truthy(payload["data"]["saved"])
        eq(plugin.profiles[scope]["10009"]["private"]["primary"], "恋人")

        set_body({"scope": scope, "uid": "10009", "note": "面板备注"})
        payload, _code = await call_route(ctx, PAGE + "/note")
        eq(payload["data"]["note"], "面板备注")

        umo = "aiocqhttp:GroupMessage:30003"
        set_body({"scope": scope, "umo": umo, "uid": "10009", "relation": "朋友"})
        payload, _code = await call_route(ctx, PAGE + "/group-set")
        truthy(payload["data"]["saved"])
        eq(plugin.core.group_get(scope, umo, "10009"), "朋友")

        set_body({"scope": scope, "uid": "10009"})
        payload, _code = await call_route(ctx, PAGE + "/clear")
        truthy(payload["data"]["had"])
        truthy("10009" not in plugin.profiles.get(scope, {}))

        set_body({"bot": "bot1", "scope": "persona-id:p2", "uid": "10001"})
        payload, _code = await call_route(ctx, PAGE + "/legacy/copy")
        truthy(payload["data"]["copied"] >= 1)
        eq(plugin.profiles["persona-id:p2"]["10001"]["private"]["primary"], "恋人")
        truthy("10001" in plugin.legacy["bot1"])

    async def t_panel_meta_events():
        set_method("GET")
        set_query()
        payload, _code = await call_route(ctx, PAGE + "/meta")
        eq(payload["data"]["plugin_version"], "3.0.6")
        eq(payload["data"]["data_version"], 5)
        eq(payload["data"]["load_error"], "")
        payload, _code = await call_route(ctx, PAGE + "/events")
        truthy(isinstance(payload["data"]["items"], list))

    async def t_legacy_switch():
        set_method("GET")
        set_query()
        payload, _code = await call_route(ctx, PAGE + "/meta")
        eq(payload["data"]["show_legacy_page"], True)
        payload, _code = await call_route(ctx, PAGE + "/legacy")
        truthy(not payload["data"].get("disabled"))
        plugin.config["show_legacy_page"] = False
        payload, _code = await call_route(ctx, PAGE + "/meta")
        eq(payload["data"]["show_legacy_page"], False)
        payload, _code = await call_route(ctx, PAGE + "/legacy")
        eq(payload["data"]["disabled"], True)
        eq(payload["data"]["items"], [])
        plugin.config["show_legacy_page"] = True
        payload, _code = await call_route(ctx, PAGE + "/meta")
        eq(payload["data"]["show_legacy_page"], True)

    async def t_export():
        out = data_root / "out" / "state.json"
        plugin.config["export_to_social"] = True
        plugin.config["export_target_path"] = str(out)
        set_method("GET")
        payload, _code = await call_route(ctx, PAGE + "/export/status")
        truthy(payload["data"]["enabled"])
        payload, _code = await call_route(ctx, PAGE + "/export/preview")
        truthy(payload.get("ok"), payload)
        contract = payload["data"]["payload"]
        eq(contract["schema"], "humanoid.contract/1")
        truthy(scope in contract["roles"])
        set_method("POST")
        set_body({"force": True})
        payload, _code = await call_route(ctx, PAGE + "/export/run")
        truthy(payload["data"]["written"])
        truthy(out.exists())

    async def t_guard():
        plugin.config["panel_token"] = "tok"
        set_header("X-Rel-Token", "")
        set_method("GET")
        set_query()
        payload, _code = await call_route(ctx, PAGE + "/overview")
        eq(payload["code"], 403)
        set_header("X-Rel-Token", "tok")
        payload, _code = await call_route(ctx, PAGE + "/overview")
        truthy(payload.get("ok"))
        plugin.config["panel_token"] = ""
        set_header("X-Rel-Token", "")
        plugin.config["panel_enabled"] = False
        payload, _code = await call_route(ctx, PAGE + "/overview")
        eq(payload["code"], 404)
        plugin.config["panel_enabled"] = True

    async def t_save_payload():
        payload = json.loads(plugin.data_file.read_text(encoding="utf-8"))
        eq(payload["v"], 5)
        truthy("profiles" in payload)
        truthy("legacy" in payload)
        truthy("meta" in payload)
        eq(payload["profiles"][scope]["10001"]["private"]["primary"], "恋人")
        truthy("10001" in payload["legacy"]["bot1"])

    async def t_reload():
        plugin.load_data()
        eq(plugin._load_error, "")
        eq(plugin.profiles[scope]["10001"]["private"]["primary"], "恋人")
        eq(plugin.legacy["bot1"]["10001"]["relation"], "恋人")
        eq(plugin.data[scope]["10001"], "恋人")

    async def t_frontend():
        html = (PLUGIN_DIR / "views" / "关系面板" / "index.html").read_text(encoding="utf-8")
        truthy("bridge-sdk" not in html.lower())
        truthy('id="intro"' in html)
        truthy("关系识别" in html)
        js = (PLUGIN_DIR / "views" / "关系面板" / "app.js").read_text(encoding="utf-8")
        truthy("INTRO_HOLD = 3600" in js)
        truthy("INTRO_FADE = 400" in js)
        for nav in ("overview", "personas", "users", "library", "legacy"):
            truthy('id: "' + nav + '"' in js, nav)
        truthy("id: \"rules\"" not in js)
        truthy("localStorage" not in js)
        truthy("legacyEnabled" in js)
        truthy('item.id === "legacy" && !legacyEnabled()' in js)
        truthy('state.view === "legacy" && !legacyEnabled()' in js)
        boot = js.split("function applyBootstrap(data) {", 1)[1].split("function applyBootstrapError", 1)[0]
        truthy("renderNav();" in boot, "meta 到达后要重绘导航")
        truthy(boot.index("state.meta = data.meta;") < boot.index("renderNav();"), "重绘必须在拿到 meta 之后")

    async def t_version():
        eq(main.DATA_VERSION, 5)
        eq(plugin.DATA_VERSION_LABEL, 5)
        eq(plugin.version, "3.0.6")

    async def t_no_backup():
        folder = plugin.data_file.parent
        before = sorted(item.name for item in folder.iterdir())
        plugin.data_file.write_text("{bad json", encoding="utf-8")
        plugin.load_data()
        truthy(plugin._load_error)
        truthy(plugin.data_file.exists())
        after = sorted(item.name for item in folder.iterdir())
        eq(after, before)
        truthy(not any(name.endswith(".bad.json") or name.endswith(".unknown.json") for name in after))
        truthy(not any(name.endswith(".tmp") for name in after))

    async def t_read_only():
        original = plugin.data_file.read_text(encoding="utf-8")
        plugin.data_file.write_text("{bad json", encoding="utf-8")
        plugin.load_data()
        truthy(plugin.read_only)
        truthy(plugin._load_error)
        eq(await plugin.save_data(), False)
        eq(plugin.data_file.read_text(encoding="utf-8"), "{bad json")
        eq(plugin.saved_note(False), plugin.READ_ONLY)
        set_method("GET")
        set_query()
        payload, _code = await call_route(ctx, PAGE + "/meta")
        truthy(payload["data"]["read_only"])
        plugin.data_file.write_text(original, encoding="utf-8")
        plugin.load_data()
        eq(plugin.read_only, False)
        eq(plugin._load_error, "")

    async def t_debounce():
        # 前面的 inject 用例可能已排了一个 5 秒防抖任务，先清掉再测独立落盘。
        pending = plugin._save_task
        if pending is not None and not pending.done():
            pending.cancel()
            try:
                await pending
            except asyncio.CancelledError:
                pass
        plugin._save_task = None
        plugin.schedule_save(0.01)
        truthy(plugin._save_task is not None)
        await asyncio.sleep(0.2)
        truthy(plugin._save_task.done())
        running = plugin._save_task
        plugin.read_only = True
        plugin.schedule_save(0.01)
        eq(plugin._save_task, running)
        plugin.read_only = False

    async def t_unresolved_fallback():
        plugin.profiles.setdefault("unresolved", {})["77701"] = {
            "private": {"primary": "恋人"},
            "public": None,
            "use_public_in_group": False,
        }
        plugin.meta.setdefault("unresolved", {})["77701"] = {"note": "未解析备注"}
        eq(plugin.read_scope("persona-id:x", "77701"), "unresolved")
        eq(plugin.note_of("persona-id:x", "77701"), "未解析备注")
        ev = FakeEvent(sender="77701")
        ev.set_extra("user_tag_scope", "persona-id:x")
        profile, note, _label, _layer, _scope, _uid = plugin.effective_profile(ev)
        truthy(profile is not None)
        eq(profile.get("primary"), "恋人")
        eq(note, "未解析备注")
        plugin.profiles["persona-id:x"] = {
            "77701": {"private": {"primary": "朋友"}, "public": None, "use_public_in_group": False}
        }
        eq(plugin.read_scope("persona-id:x", "77701"), "persona-id:x")
        plugin.profiles.pop("persona-id:x", None)
        plugin.profiles["unresolved"].pop("77701", None)
        plugin.meta["unresolved"].pop("77701", None)

    checks = [
        ("migration v4 -> v5 keeps legacy", t_migration),
        ("lazy copy to persona scope", t_lazy_copy_persona),
        ("persona p2 separate ledger", t_persona_p2),
        ("scope labels", t_scope_labels),
        ("B hint exact / note name", t_b_hint_exact),
        ("note addon", t_note_addon),
        ("meta levels", t_meta_levels),
        ("public/private layers", t_public_private),
        ("public missing falls back private", t_public_fallback),
        ("ttl expired", t_ttl),
        ("default relation", t_default_relation),
        ("temp relation", t_temp),
        ("group override", t_group_override),
        ("custom relation", t_custom),
        ("parse/help/detail", t_parse_and_help),
        ("group commands admin", t_group_commands),
        ("once per message", t_once),
        ("rate limit", t_rate),
        ("admin set for others", t_admin_at),
        ("llm tools", t_tools),
        ("139 presets structure", t_profiles),
        ("panel routes", t_routes),
        ("panel reads", t_panel_reads),
        ("panel writes", t_panel_writes),
        ("panel meta/events", t_panel_meta_events),
        ("legacy page switch", t_legacy_switch),
        ("export contract", t_export),
        ("panel guard", t_guard),
        ("save payload v5", t_save_payload),
        ("reload", t_reload),
        ("read-only on corrupt data", t_read_only),
        ("debounced save", t_debounce),
        ("unresolved read fallback", t_unresolved_fallback),
        ("frontend intro/nav", t_frontend),
        ("version constants", t_version),
        ("corrupt file keeps original, no backup", t_no_backup),
    ]

    try:
        for name, fn in checks:
            await check(name, fn)
    finally:
        try:
            plugin.config["export_to_social"] = False
        except Exception:
            pass
        shutil.rmtree(tmpdir, ignore_errors=True)
        _purge()

    total = _PASSED + _FAILED + _ERR
    print("")
    print("通过 %d / %d（FAIL %d / ERR %d）" % (_PASSED, total, _FAILED, _ERR))
    for name, kind, detail in _FAIL_NAMES:
        print("  " + kind + "  " + name + " :: " + detail)
    return _FAILED == 0 and _ERR == 0


def main_entry():
    ok1 = asyncio.run(run(True))
    ok2 = asyncio.run(run(False))
    return 0 if (ok1 and ok2) else 1


if __name__ == "__main__":
    raise SystemExit(main_entry())

