import copy
import inspect
import json
import mimetypes
import re
from contextlib import aclosing
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, ImageContent, TextContent

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message.components import At, Image, Node, Nodes, Plain, Reply
from astrbot.core.pipeline.context_utils import call_handler
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.event_message_type import EventMessageTypeFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.filter.platform_adapter_type import PlatformAdapterTypeFilter
from astrbot.core.star.star_handler import StarHandlerMetadata, star_handlers_registry

QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook"})
QQ_OFFICIAL_TEXT_LIMIT = 3900
COMMAND_EXECUTION_EXTRA_KEY = "llm_executor_command_execution"


class BotIdentityEventWrapper:
    """
    事件包装器，用于覆盖 get_sender_id() / get_sender_name() 方法返回Bot的身份
    """

    def __init__(
        self,
        original_event: AstrMessageEvent,
        bot_user_id: str,
        bot_nickname: str = "珈百璃",
    ):
        """Create an isolated logical Bot identity for command handlers.

        Args:
            original_event: Routable platform event that remains unchanged.
            bot_user_id: Synthetic sender ID exposed to the command handler.
            bot_nickname: Synthetic sender name exposed to the command handler.
        """
        self._original_event = original_event
        self._bot_user_id = bot_user_id
        self._bot_nickname = bot_nickname
        self._message_obj_override = None

        # Some plugins read message_obj.sender/raw_message directly. Expose an
        # identity copy while preserving the original OpenID routing fields.
        message_obj = getattr(original_event, "message_obj", None)
        if message_obj is not None:
            try:
                message_obj_override = copy.copy(message_obj)
                sender = getattr(message_obj, "sender", None)
                if sender is not None:
                    sender_override = copy.copy(sender)
                    if hasattr(sender_override, "user_id"):
                        sender_override.user_id = bot_user_id
                    if hasattr(sender_override, "nickname"):
                        sender_override.nickname = bot_nickname
                    message_obj_override.sender = sender_override

                raw_message = getattr(message_obj, "raw_message", None)
                if isinstance(raw_message, dict):
                    raw_override = copy.deepcopy(raw_message)
                    raw_override["user_id"] = bot_user_id
                    if isinstance(raw_override.get("sender"), dict):
                        raw_override["sender"]["user_id"] = bot_user_id
                        raw_override["sender"]["nickname"] = bot_nickname
                    message_obj_override.raw_message = raw_override
                elif raw_message is not None:
                    raw_override = copy.copy(raw_message)
                    author = getattr(raw_message, "author", None)
                    if author is not None:
                        author_override = copy.copy(author)
                        for attr in ("id", "user_id", "member_openid", "user_openid"):
                            if hasattr(author_override, attr):
                                try:
                                    setattr(author_override, attr, bot_user_id)
                                except Exception:
                                    pass
                        for attr in ("username", "nickname"):
                            if hasattr(author_override, attr):
                                try:
                                    setattr(author_override, attr, bot_nickname)
                                except Exception:
                                    pass
                        try:
                            raw_override.author = author_override
                        except Exception:
                            pass
                    message_obj_override.raw_message = raw_override

                self._message_obj_override = message_obj_override
            except Exception as e:
                logger.debug(f"构建Bot身份消息副本失败，回退到事件方法包装: {e}")

    def get_sender_id(self):
        """返回Bot的ID而不是原始发送者ID"""
        return self._bot_user_id

    def get_sender_name(self):
        """返回Bot的昵称而不是原始发送者昵称"""
        return self._bot_nickname

    def __getattr__(self, name):
        """其他所有属性和方法都委托给原始事件对象"""
        if name == "message_obj" and self._message_obj_override is not None:
            return self._message_obj_override
        return getattr(self._original_event, name)

    def __setattr__(self, name, value):
        """设置属性"""
        if name in (
            "_original_event",
            "_bot_user_id",
            "_bot_nickname",
            "_message_obj_override",
        ):
            object.__setattr__(self, name, value)
        elif name == "message_obj" and self._message_obj_override is not None:
            object.__setattr__(self, "_message_obj_override", value)
        else:
            setattr(self._original_event, name, value)


@register(
    "astrbot_plugin_llm_executor",
    "珈百璃",
    "让LLM代理执行Bot指令或以Bot自身执行，配合command_query插件使用",
    "1.3.2",
)
class LLMExecutorPlugin(Star):
    """
    AstrBot LLM 指令执行器插件 v1.3

    【核心功能】
    让 LLM 能够代理执行普通插件指令，或以 Bot 自身执行指令，实现自然语言到指令的转换。

    【设计理念】
    - 配合 astrbot_plugin_command_query 使用
    - command_query 负责：查询指令名（LLM 用 search_command 工具查找指令）
    - llm_executor 负责：执行指令（LLM 用 execute_command 工具执行指令）

    【工作流程示例】
    1. 用户说："帮我钓鱼"
    2. LLM 可能先调用 search_command(keyword="钓鱼") 确认指令存在
    3. LLM 调用 execute_command(command="钓鱼") 执行指令
    4. 插件执行指令并返回结果
    5. LLM 组织自然语言回复用户
    """

    def __init__(self, context: Context, config: AstrBotConfig = None):
        """插件初始化"""
        super().__init__(context)
        self.config = config or {}
        self._handler_cache: dict[str, dict] = {}
        self._alias_to_command: dict[str, str] = {}

        # 配置项
        self.enabled = self.config.get("enabled", True)
        self.whitelist: list[str] = self.config.get("whitelist", [])
        self.blacklist: list[str] = self.config.get("blacklist", [])
        self.allow_admin_commands = self.config.get("allow_admin_commands", False)
        self.admin_users: list[str] = self.config.get("admin_users", [])
        self.bot_user_id = self.config.get("bot_user_id", "bot_self")
        bot_user_id_by_platform = self.config.get(
            "bot_user_id_by_platform",
            self.config.get("bot_user_id_map", {}),
        )
        self.bot_user_id_by_platform: dict[str, str] = (
            bot_user_id_by_platform if isinstance(bot_user_id_by_platform, dict) else {}
        )
        self.bot_nickname = self.config.get("bot_nickname", "珈百璃")
        self.enable_forward = self.config.get("enable_forward", True)
        self.forward_threshold = self.config.get("forward_threshold", 1500)
        self.at_position_mode = self.config.get("at_position_mode", "before_args")
        self.command_at_position_map: dict[str, str] = self.config.get(
            "command_at_position_map", {}
        )

        logger.info("LLM指令执行器插件已加载 v1.3.0")
        logger.info(f"  - 启用状态: {self.enabled}")
        logger.info(f"  - 白名单: {self.whitelist if self.whitelist else '无限制'}")
        logger.info(f"  - 黑名单: {self.blacklist if self.blacklist else '无'}")
        logger.info(f"  - 允许管理员指令: {self.allow_admin_commands}")
        logger.info(f"  - 管理员用户: {self.admin_users if self.admin_users else '无'}")
        logger.info(f"  - Bot用户ID: {self.bot_user_id}")
        logger.info(
            f"  - 平台Bot用户ID: "
            f"{self.bot_user_id_by_platform if self.bot_user_id_by_platform else '未配置'}"
        )
        logger.info(f"  - Bot昵称: {self.bot_nickname}")
        logger.info(
            f"  - 合并转发: {'启用' if self.enable_forward else '禁用'} (阈值: {self.forward_threshold}字)"
        )

    async def _initialize(self):
        """异步初始化，构建指令处理器缓存"""
        self._build_handler_cache()
        logger.info(f"已缓存 {len(self._handler_cache)} 个指令处理器")

    def _build_handler_cache(self):
        """构建指令名到处理器的映射 - 优化版 O(N+M)"""
        self._handler_cache.clear()
        self._alias_to_command.clear()

        try:
            # 获取所有已激活的插件
            all_stars = self.context.get_all_stars()
            all_stars = [star for star in all_stars if star.activated]
        except Exception as e:
            logger.error(f"获取插件列表失败: {e}")
            return

        if not all_stars:
            logger.warning("没有找到任何激活的插件")
            return

        # 跳过的插件列表
        skip_plugins = {
            "astrbot",
            "astrbot_plugin_llm_executor",
            "astrbot_plugin_command_query",
            "astrbot-reminder",
        }

        # === 优化关键: O(N) - 预构建 module_path -> (star, plugin_name) 的索引 ===
        module_to_star = {}
        for star in all_stars:
            plugin_name = getattr(star, "name", "未知插件")
            module_path = getattr(star, "module_path", None)

            # 跳过核心插件和自身
            if plugin_name in skip_plugins or not module_path:
                continue

            module_to_star[module_path] = (star, plugin_name)

        # === O(M) - 只遍历一次处理器注册表，使用 O(1) 字典查找 ===
        for handler in star_handlers_registry:
            if not isinstance(handler, StarHandlerMetadata):
                continue
            if not handler.enabled:
                continue

            # O(1) 哈希查找，替代原来的 O(N) 内层循环
            star_info = module_to_star.get(handler.handler_module_path)
            if not star_info:
                continue

            star, plugin_name = star_info

            command_name = None
            aliases = []
            description = handler.desc or "无描述"
            is_admin_command = False

            # 查找命令过滤器和权限过滤器
            for filter_ in handler.event_filters:
                if isinstance(filter_, CommandFilter):
                    complete_names = filter_.get_complete_command_names()
                    if complete_names:
                        command_name = complete_names[0]
                        aliases = complete_names[1:]
                    else:
                        command_name = filter_.command_name
                        aliases = (
                            list(filter_.alias)
                            if getattr(filter_, "alias", None)
                            else []
                        )
                elif isinstance(filter_, CommandGroupFilter):
                    command_name = filter_.group_name
                    aliases = (
                        list(filter_.alias) if getattr(filter_, "alias", None) else []
                    )
                elif isinstance(filter_, PermissionTypeFilter):
                    is_admin_command = filter_.permission_type == PermissionType.ADMIN

            # 如果找到了命令，添加到缓存
            if command_name:
                # 标准化命令名（不带前缀）
                command_name = command_name.lstrip("/")
                aliases = [alias.lstrip("/") for alias in aliases]

                handler_info = {
                    "command": command_name,
                    "description": description,
                    "plugin": plugin_name,
                    "aliases": aliases,
                    "is_admin": is_admin_command,
                    "handler": handler,
                    "module_path": handler.handler_module_path,
                    "reserved": bool(getattr(star, "reserved", False)),
                    "support_platforms": list(
                        getattr(star, "support_platforms", []) or []
                    ),
                }

                self._handler_cache[command_name] = handler_info

                # 为别名建立索引
                for alias in aliases:
                    self._alias_to_command[alias] = command_name

    def _can_execute(
        self, command: str, event: AstrMessageEvent, as_bot: bool = False
    ) -> tuple[bool, str]:
        """
        检查是否可以执行指令

        Args:
            command: 指令名（不含前缀）
            event: 消息事件

        Returns:
            (是否可执行, 原因)
        """
        # 检查插件是否启用
        if not self.enabled:
            return False, "LLM指令执行器已禁用"

        # 标准化命令名
        command = command.lstrip("/~～")

        # 解析别名
        actual_command = self._alias_to_command.get(command, command)

        # 检查指令是否存在
        if actual_command not in self._handler_cache:
            return False, f"未找到指令: {command}"

        handler_info = self._handler_cache[actual_command]

        # Match AstrBot profile/plugin_set filtering so an official Bot cannot
        # invoke plugins enabled only in a different OneBot profile.
        enabled_plugins = getattr(event, "plugins_name", None)
        if (
            enabled_plugins is not None
            and not handler_info.get("reserved", False)
            and handler_info["plugin"] not in enabled_plugins
        ):
            return False, f"指令 {command} 所属插件未在当前 Bot 配置中启用"

        platform_name = event.get_platform_name()
        support_platforms = handler_info.get("support_platforms", [])
        if support_platforms and platform_name not in support_platforms:
            return False, f"指令 {command} 不兼容当前平台 {platform_name}"

        # The listing tool must probe only side-effect-free platform/session
        # filters rather than the full command argument filter chain.
        cfg = self._get_astrbot_config(event)
        for filter_ in handler_info["handler"].event_filters:
            if isinstance(filter_, (PlatformAdapterTypeFilter, EventMessageTypeFilter)):
                try:
                    filter_passed = filter_.filter(event, cfg)
                except Exception as e:
                    logger.debug(f"检查指令 {command} 平台兼容性失败: {e}")
                    return False, f"无法确认指令 {command} 是否兼容当前平台"
                if not filter_passed:
                    return False, f"指令 {command} 不适用于当前平台或会话类型"

        # 检查白名单
        if self.whitelist:
            if actual_command not in self.whitelist and command not in self.whitelist:
                return False, f"指令 {command} 不在白名单中"

        # 检查黑名单
        if self.blacklist:
            if actual_command in self.blacklist or command in self.blacklist:
                return False, f"指令 {command} 在黑名单中"

        # 检查管理员指令权限
        if handler_info.get("is_admin", False):
            # 获取用户 ID
            user_id = str(event.get_sender_id())

            if callable(getattr(event, "is_admin", None)) and event.is_admin():
                return True, "可以执行（当前会话框架管理员）"

            # 检查是否在管理员用户列表中
            if user_id in self.admin_users:
                return True, "可以执行（管理员用户）"

            if as_bot and self._is_bot_framework_admin(
                event,
                self._resolve_bot_user_id(event),
            ):
                return True, "可以执行（Bot框架管理员身份）"

            # 检查全局 allow_admin_commands 配置
            if not self.allow_admin_commands:
                return False, f"指令 {command} 需要管理员权限，你不在管理员列表中"

        return True, "可以执行"

    def _get_plugin_instance(self, module_path: str) -> Star | None:
        """
        获取处理器所属的插件实例

        Args:
            module_path: 处理器的模块路径

        Returns:
            插件实例或None
        """
        try:
            all_stars = self.context.get_all_stars()
            for star in all_stars:
                if getattr(star, "module_path", None) == module_path:
                    return star.star_cls
            return None
        except Exception as e:
            logger.error(f"获取插件实例失败: {e}")
            return None

    def _resolve_at_position_mode(self, command: str) -> str:
        """解析指定指令的 @ 默认位置策略。"""
        command = (command or "").lstrip("/~～")
        mode = self.command_at_position_map.get(command, self.at_position_mode)
        return mode if mode in ("before_args", "after_args") else "before_args"

    def _get_astrbot_config(self, event: AstrMessageEvent | None = None):
        """Return the AstrBot config associated with the current session.

        Args:
            event: Message event used to resolve a profile-specific config.

        Returns:
            The matching AstrBot config, or the plugin config as a fallback.
        """
        get_config = getattr(self.context, "get_config", None)
        if callable(get_config):
            try:
                umo = event.unified_msg_origin if event is not None else None
                return get_config(umo)
            except Exception as e:
                logger.debug(f"获取会话 AstrBot 配置失败，使用回退配置: {e}")
        return getattr(self.context, "astrbot_config", None) or self.config

    def _resolve_bot_user_id(self, event: AstrMessageEvent) -> str:
        """Resolve the synthetic Bot identity for the event platform.

        Args:
            event: Current message event.

        Returns:
            Platform-specific Bot identity used by downstream plugins.
        """
        platform_name = event.get_platform_name()
        platform_user_id = str(
            self.bot_user_id_by_platform.get(platform_name, "") or ""
        ).strip()
        if platform_user_id:
            return platform_user_id

        bot_user_id = str(self.bot_user_id or "").strip()
        if bot_user_id and bot_user_id != "bot_self":
            return bot_user_id

        if platform_name in QQ_OFFICIAL_PLATFORMS:
            platform_id = str(event.get_platform_id() or "").strip()
            if platform_id:
                return f"{platform_name}:{platform_id}"
        return bot_user_id or "bot_self"

    def _unwrap_message_event(self, event_or_context: Any) -> AstrMessageEvent | None:
        """兼容新版工具链传入的 ContextWrapper，取出真实消息事件。"""
        candidates = [event_or_context]
        seen = set()

        while candidates:
            candidate = candidates.pop(0)
            if candidate is None:
                continue

            marker = id(candidate)
            if marker in seen:
                continue
            seen.add(marker)

            if callable(getattr(candidate, "get_sender_id", None)) and callable(
                getattr(candidate, "get_platform_name", None)
            ):
                return candidate

            inner_context = getattr(candidate, "context", None)
            if inner_context is not None:
                candidates.append(getattr(inner_context, "event", None))
                candidates.append(inner_context)

            candidates.append(getattr(candidate, "event", None))

        return None

    def _describe_event_like(self, event_or_context: Any) -> str:
        if event_or_context is None:
            return "None"

        type_name = (
            f"{type(event_or_context).__module__}.{type(event_or_context).__qualname__}"
        )
        inner_context = getattr(event_or_context, "context", None)
        if inner_context is None:
            return type_name

        return f"{type_name}(context={type(inner_context).__module__}.{type(inner_context).__qualname__})"

    def _is_configured_admin(self, event: AstrMessageEvent) -> bool:
        user_id = str(event.get_sender_id())
        is_framework_admin = (
            callable(getattr(event, "is_admin", None)) and event.is_admin()
        )
        return (
            is_framework_admin
            or user_id in self.admin_users
            or self.allow_admin_commands
        )

    def _is_bot_framework_admin(
        self,
        event: AstrMessageEvent,
        bot_user_id: str | None = None,
    ) -> bool:
        """Check whether the synthetic Bot identity is a profile administrator.

        Args:
            event: Current message event used to resolve its profile config.
            bot_user_id: Already resolved Bot identity, if available.

        Returns:
            Whether the identity appears in the profile's administrator list.
        """
        cfg = self._get_astrbot_config(event)
        admins_id = cfg.get("admins_id", []) if hasattr(cfg, "get") else []
        identity = bot_user_id or self._resolve_bot_user_id(event)
        return str(identity) in {str(admin_id) for admin_id in admins_id}

    def _snapshot_event_state(self, event: AstrMessageEvent) -> dict[str, Any]:
        message_obj = getattr(event, "message_obj", None)
        sender = getattr(message_obj, "sender", None) if message_obj else None
        raw_message = getattr(message_obj, "raw_message", None) if message_obj else None
        return {
            "message_str": event.message_str,
            "message_obj": message_obj,
            "message_obj_message": copy.copy(getattr(message_obj, "message", None))
            if message_obj
            else None,
            "message_obj_message_str": getattr(message_obj, "message_str", None)
            if message_obj
            else None,
            "sender": sender,
            "sender_state": copy.copy(getattr(sender, "__dict__", {}))
            if sender
            else None,
            "raw_message": raw_message,
            "raw_message_state": copy.deepcopy(raw_message)
            if isinstance(raw_message, dict)
            else None,
            "is_wake": getattr(event, "is_wake", None),
            "is_at_or_wake_command": getattr(event, "is_at_or_wake_command", None),
            "_force_stopped": getattr(event, "_force_stopped", None),
            "role": getattr(event, "role", None),
        }

    def _restore_event_state(
        self, event: AstrMessageEvent, state: dict[str, Any]
    ) -> None:
        event.message_str = state["message_str"]
        event.message_obj = state["message_obj"]
        message_obj = state["message_obj"]
        if message_obj is not None:
            if state["message_obj_message"] is not None:
                message_obj.message = state["message_obj_message"]
            if state["message_obj_message_str"] is not None:
                message_obj.message_str = state["message_obj_message_str"]
        sender = state["sender"]
        sender_state = state["sender_state"]
        if sender is not None and sender_state is not None:
            sender.__dict__.clear()
            sender.__dict__.update(sender_state)
        raw_message = state["raw_message"]
        raw_message_state = state["raw_message_state"]
        if isinstance(raw_message, dict) and raw_message_state is not None:
            raw_message.clear()
            raw_message.update(raw_message_state)
        if state["is_wake"] is not None:
            event.is_wake = state["is_wake"]
        if state["is_at_or_wake_command"] is not None:
            event.is_at_or_wake_command = state["is_at_or_wake_command"]
        if state["_force_stopped"] is not None:
            event._force_stopped = state["_force_stopped"]
        if state["role"] is not None:
            event.role = state["role"]
        if hasattr(event, "_extras"):
            event._extras.pop("parsed_params", None)

    def _apply_bot_identity(self, event: AstrMessageEvent, bot_user_id: str) -> None:
        """Apply role-only identity state to the original routable event.

        Args:
            event: Original AstrBot message event.
            bot_user_id: Resolved synthetic Bot identity.
        """
        if self._is_bot_framework_admin(event, bot_user_id):
            event.role = "admin"

    def _validate_handler_filters(
        self, handler: StarHandlerMetadata, event: AstrMessageEvent
    ) -> tuple[bool, str, dict[str, Any]]:
        """Validate a requested command separately from incoming activation.

        Args:
            handler: Target command handler whose policy has already been checked.
            event: Event exposing the requested execution identity.

        Returns:
            Filter decision, failure reason, and parsed command parameters.
        """
        cfg = self._get_astrbot_config(event)
        original_message_str = event.message_str
        event.message_str = original_message_str.lstrip("/")
        if hasattr(event, "message_obj") and hasattr(event.message_obj, "message_str"):
            event.message_obj.message_str = event.message_str
        event.is_wake = True
        event.is_at_or_wake_command = True
        command_execution_state = None
        if hasattr(event, "_extras"):
            event._extras.pop("parsed_params", None)
            command_execution_state = (
                COMMAND_EXECUTION_EXTRA_KEY in event._extras,
                event._extras.get(COMMAND_EXECUTION_EXTRA_KEY),
            )
            event._extras[COMMAND_EXECUTION_EXTRA_KEY] = True

        try:
            for filter_ in handler.event_filters:
                try:
                    if isinstance(filter_, PermissionTypeFilter):
                        if filter_.filter(event, cfg):
                            continue
                        if (
                            filter_.permission_type == PermissionType.ADMIN
                            and self._is_configured_admin(event)
                        ):
                            continue
                        return False, f"指令 {handler.handler_name} 权限校验未通过", {}

                    if not filter_.filter(event, cfg):
                        if isinstance(filter_, PlatformAdapterTypeFilter):
                            return (
                                False,
                                f"当前平台 {event.get_platform_name()} 不支持指令 {handler.handler_name}",
                                {},
                            )
                        if isinstance(filter_, EventMessageTypeFilter):
                            return (
                                False,
                                f"当前会话类型不支持指令 {handler.handler_name}",
                                {},
                            )
                        return (
                            False,
                            f"指令 {handler.handler_name} 的过滤器校验未通过",
                            {},
                        )
                except Exception as e:
                    return False, f"指令参数或过滤器校验失败: {e}", {}

            params = (
                event.get_extra("parsed_params", {})
                if hasattr(event, "get_extra")
                else {}
            )
            return True, "可以执行", params or {}
        finally:
            event.message_str = original_message_str
            if hasattr(event, "message_obj") and hasattr(
                event.message_obj, "message_str"
            ):
                event.message_obj.message_str = original_message_str
            if hasattr(event, "_extras"):
                event._extras.pop("parsed_params", None)
                if command_execution_state is not None:
                    existed, value = command_execution_state
                    if existed:
                        event._extras[COMMAND_EXECUTION_EXTRA_KEY] = value
                    else:
                        event._extras.pop(COMMAND_EXECUTION_EXTRA_KEY, None)

    def _normalize_image_output(self, image_value: Any) -> str:
        """将图片输出归一化为可回传给上游的稳定地址格式"""
        if image_value is None:
            return ""

        image_str = str(image_value).strip()
        if not image_str:
            return ""

        lower_str = image_str.lower()
        if lower_str.startswith(("http://", "https://", "data:")):
            return image_str

        if lower_str.startswith("file://"):
            try:
                raw_path = image_str[7:]
                while (
                    raw_path.startswith("/")
                    and len(raw_path) > 2
                    and raw_path[2] == ":"
                ):
                    raw_path = raw_path[1:]
                file_uri = Path(raw_path.replace("/", "\\")).resolve().as_uri()
                return file_uri
            except Exception as e:
                logger.debug(f"规范化 file URI 失败，保留原值: {e}")
                return image_str.replace("\\", "/")

        try:
            return Path(image_str).resolve().as_uri()
        except Exception as e:
            logger.debug(f"规范化本地图片路径失败，保留原值: {e}")
            return image_str.replace("\\", "/")

    def _extract_content_from_result(self, result: Any) -> dict[str, Any]:
        """
        从执行结果中提取内容（文本和图片）

        Args:
            result: 执行结果（可能是MessageEventResult或其他类型）

        Returns:
            包含 texts、images 和 image_components 的字典
        """
        texts = []
        images = []
        image_components = []

        try:
            # Process nested forward nodes as ordinary content so official Bot
            # responses and LLM tool results see the same payload.
            if hasattr(result, "chain") and result.chain:
                pending_components = list(result.chain)
                while pending_components:
                    comp = pending_components.pop(0)
                    if isinstance(comp, Node):
                        pending_components[0:0] = list(comp.content or [])
                        continue
                    if isinstance(comp, Nodes):
                        nested_components = []
                        for node in comp.nodes or []:
                            nested_components.extend(node.content or [])
                        pending_components[0:0] = nested_components
                        continue

                    if isinstance(comp, Plain) and comp.text:
                        texts.append(str(comp.text))
                    elif hasattr(comp, "type") and comp.type == "Plain":
                        if hasattr(comp, "text"):
                            texts.append(str(comp.text))
                    elif isinstance(comp, Image) or (
                        hasattr(comp, "type") and comp.type == "Image"
                    ):
                        image_components.append(comp)
                        if hasattr(comp, "url") and comp.url:
                            normalized = self._normalize_image_output(comp.url)
                            if normalized:
                                images.append(normalized)
                        elif hasattr(comp, "file") and comp.file:
                            normalized = self._normalize_image_output(comp.file)
                            if normalized:
                                images.append(normalized)
            # 处理字符串结果
            elif isinstance(result, str):
                texts.append(result)
            # 处理有 result_message 属性的对象
            elif hasattr(result, "result_message") and result.result_message:
                texts.append(str(result.result_message))
        except Exception as e:
            logger.debug(f"提取内容时出错: {e}")

        return {"texts": texts, "images": images, "image_components": image_components}

    def _prepare_results_for_platform(
        self,
        results: list[Any],
        platform_name: str,
    ) -> list[Any]:
        """Normalize unsupported result components for the target platform.

        Args:
            results: Results produced by the target command handler.
            platform_name: AstrBot platform adapter name.

        Returns:
            Message results safe to pass to the platform event's send method.
        """
        normalized_results = [
            MessageEventResult(chain=[Plain(text=result)])
            if isinstance(result, str)
            else result
            for result in results
        ]
        if platform_name not in QQ_OFFICIAL_PLATFORMS:
            return normalized_results

        prepared_results = []
        for result in normalized_results:
            chain = getattr(result, "chain", None)
            if chain is None:
                prepared_results.append(result)
                continue

            flattened_components = []
            for comp in chain:
                if isinstance(comp, Reply):
                    continue
                if isinstance(comp, Node):
                    if comp.name:
                        flattened_components.append(Plain(text=f"{comp.name}:\n"))
                    flattened_components.extend(comp.content or [])
                    continue
                if isinstance(comp, Nodes):
                    for index, node in enumerate(comp.nodes or []):
                        if index > 0 and flattened_components:
                            flattened_components.append(Plain(text="\n"))
                        if node.name:
                            flattened_components.append(Plain(text=f"{node.name}:\n"))
                        flattened_components.extend(node.content or [])
                    continue
                flattened_components.append(comp)

            current_components = []
            current_text_length = 0
            chunks = []

            def flush_current() -> None:
                nonlocal current_components, current_text_length
                if current_components:
                    chunks.append(current_components)
                    current_components = []
                    current_text_length = 0

            for comp in flattened_components:
                if not isinstance(comp, Plain):
                    current_components.append(comp)
                    continue

                remaining_text = comp.text or ""
                while remaining_text:
                    available = QQ_OFFICIAL_TEXT_LIMIT - current_text_length
                    if available <= 0:
                        flush_current()
                        available = QQ_OFFICIAL_TEXT_LIMIT

                    if len(remaining_text) <= available:
                        current_components.append(Plain(text=remaining_text))
                        current_text_length += len(remaining_text)
                        remaining_text = ""
                        continue

                    split_at = remaining_text.rfind("\n", 0, available + 1)
                    if split_at < max(1, available // 2):
                        split_at = available
                    else:
                        split_at += 1
                    current_components.append(Plain(text=remaining_text[:split_at]))
                    current_text_length += split_at
                    remaining_text = remaining_text[split_at:]
                    flush_current()

            flush_current()
            derive = getattr(result, "derive", None)
            for components in chunks:
                if callable(derive):
                    prepared_results.append(derive(components))
                else:
                    prepared_results.append(MessageEventResult(chain=components))

        return prepared_results

    async def _build_llm_tool_result(
        self, response: dict[str, Any], image_components: list[Any]
    ) -> CallToolResult:
        """构建可回传给 LLM 的工具结果，包含文本和图片内容。"""
        contents = [
            TextContent(type="text", text=json.dumps(response, ensure_ascii=False))
        ]

        for idx, comp in enumerate(image_components):
            try:
                image_base64 = await comp.convert_to_base64()
                image_file = (
                    getattr(comp, "file", "")
                    or getattr(comp, "url", "")
                    or getattr(comp, "path", "")
                    or ""
                )
                mime_type, _ = mimetypes.guess_type(str(image_file))
                if not mime_type or not mime_type.startswith("image/"):
                    mime_type = "image/png"
                contents.append(
                    ImageContent(
                        type="image",
                        data=image_base64,
                        mimeType=mime_type,
                    )
                )
            except Exception as e:
                logger.warning(f"转换指令返回图片给LLM失败 (index={idx}): {e}")

        return CallToolResult(content=contents)

    def _build_message_components(
        self,
        command: str,
        args: str = "",
        at_qq_list: list[str] = None,
        reply_image_url: str = None,
    ) -> list:
        """
        构建消息组件列表，用于设置 event.message_obj

        支持两种 @ 位置模式：
        1. 如果 args 中包含占位符（如 @0, @1），则在对应位置插入 At 组件
        2. 否则，在指令后、参数前插入所有 At 组件（传统模式）

        Args:
            command: 指令名
            args: 指令参数，可以包含 @0, @1 等占位符指定 At 位置
            at_qq_list: 需要@的平台用户 ID 列表（QQ 官方 Bot 使用 OpenID）
            reply_image_url: 需要引用的图片URL

        Returns:
            消息组件列表
        """
        components = []

        # 如果有图片引用，添加 Reply 组件（包含图片）
        if reply_image_url:
            # reply_image_url 实际上可能是远程 URL，也可能是本地临时文件路径
            image_source = str(reply_image_url).strip()
            try:
                if image_source.startswith(("http://", "https://")):
                    img_comp = Image.fromURL(image_source)
                else:
                    img_comp = Image(file=image_source)
            except Exception as e:
                logger.warning(f"按首选方式构建图片组件失败，尝试回退: {e}")
                try:
                    img_comp = Image(file=image_source)
                except Exception:
                    img_comp = Image.fromURL(image_source)
            reply_chain = [img_comp]
            reply_comp = Reply(id=0, sender_id=0, chain=reply_chain)
            components.append(reply_comp)

        # 构建消息内容
        if at_qq_list and args:
            # 检查 args 中是否包含占位符 @0, @1, @2 等
            has_placeholders = False
            for i in range(len(at_qq_list)):
                if f"@{i}" in args:
                    has_placeholders = True
                    break

            if has_placeholders:
                # 模式1: 使用占位符精确控制 @ 位置
                # 例如: args = "@0 100" 会在第一个位置插入 At 组件
                # 先添加指令
                components.append(Plain(text=f"/{command}"))

                # 按空格分割参数并逐个处理
                arg_parts = args.split()
                text_buffer = []  # 用于累积非占位符的文本

                for part in arg_parts:
                    # 检查是否是占位符
                    if part.startswith("@") and len(part) > 1 and part[1:].isdigit():
                        idx = int(part[1:])
                        if 0 <= idx < len(at_qq_list):
                            try:
                                # 先输出累积的文本（如果有）
                                if text_buffer:
                                    components.append(
                                        Plain(text=" " + " ".join(text_buffer))
                                    )
                                    text_buffer = []
                                # 添加 At 组件
                                components.append(At(qq=str(at_qq_list[idx])))
                            except Exception as e:
                                logger.warning(
                                    f"添加 At 组件失败 (QQ: {at_qq_list[idx]}): {e}"
                                )
                                text_buffer.append(part)  # 失败则当作普通文本
                        else:
                            text_buffer.append(part)
                    else:
                        text_buffer.append(part)

                # 添加剩余的文本
                if text_buffer:
                    components.append(Plain(text=" " + " ".join(text_buffer)))
            else:
                # 模式2: 默认模式 - 由配置决定 @ 组件在参数前还是参数后
                # before_args: /命令 @用户 参数
                # after_args:  /命令 参数 @用户
                components.append(Plain(text=f"/{command}"))
                at_position_mode = self._resolve_at_position_mode(command)
                if at_position_mode == "after_args":
                    if args:
                        components.append(Plain(text=f" {args}"))
                    for qq in at_qq_list:
                        try:
                            components.append(At(qq=str(qq)))
                        except Exception as e:
                            logger.warning(f"添加 At 组件失败 (QQ: {qq}): {e}")
                else:
                    for qq in at_qq_list:
                        try:
                            components.append(At(qq=str(qq)))
                        except Exception as e:
                            logger.warning(f"添加 At 组件失败 (QQ: {qq}): {e}")
                    if args:
                        components.append(Plain(text=f" {args}"))
        else:
            # 没有 @ 或没有参数，简单构建
            command_text = f"/{command}"
            if args:
                command_text += f" {args}"
            components.append(Plain(text=command_text))

            # 添加 @ 组件（如果有）
            if at_qq_list:
                for qq in at_qq_list:
                    try:
                        components.append(At(qq=str(qq)))
                    except Exception as e:
                        logger.warning(f"添加 At 组件失败 (QQ: {qq}): {e}")

        return components

    def _build_handler_call(self, handler: Any, event: Any, args_str: str):
        """根据 handler(event, ...) 的签名，把 args_str 尽量解析成真正的形参。

        规则（偏保守）：
        - event 后面的每个参数：
          - 标注为 int/float/bool：吃 1 个 token 并做类型转换
          - 其他（含 str/Union/未标注）：默认把“剩余 token”合并成一个字符串（更符合改名/公告这类指令）
        """
        try:
            sig = inspect.signature(handler)
            params = list(sig.parameters.values())
            # handler 一般是绑定方法：params[0] 为 event
            if not params:
                return [event], {}

            tokens = args_str.split() if args_str else []
            pos_args = [event]
            kw_args = {}

            # 从第 1 个参数开始处理（跳过 event）
            i = 1
            t = 0
            while i < len(params):
                p = params[i]

                # VAR_POSITIONAL / VAR_KEYWORD 直接把剩余当字符串塞进去（防炸）
                if p.kind in (
                    inspect.Parameter.VAR_POSITIONAL,
                    inspect.Parameter.VAR_KEYWORD,
                ):
                    if t < len(tokens):
                        pos_args.append(" ".join(tokens[t:]))
                    break

                ann = p.annotation
                ann_s = str(ann)

                def is_int_ann():
                    return ann is int or (
                        "int" in ann_s
                        and "float" not in ann_s
                        and "bool" not in ann_s
                        and "str" not in ann_s
                    )

                def is_float_ann():
                    return ann is float or ("float" in ann_s and "str" not in ann_s)

                def is_bool_ann():
                    return ann is bool or ("bool" in ann_s and "str" not in ann_s)

                # 没 token 了：用默认值/None
                if t >= len(tokens):
                    # 不传参，让 python 用默认值
                    break

                tok = tokens[t]

                if is_int_ann():
                    if re.fullmatch(r"[+-]?\d+", tok):
                        pos_args.append(int(tok))
                        t += 1
                    else:
                        # 类型不匹配就不硬塞，交给默认值
                        break
                elif is_float_ann():
                    if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", tok):
                        pos_args.append(float(tok))
                        t += 1
                    else:
                        break
                elif is_bool_ann():
                    vv = tok.strip().lower()
                    mapping = {
                        "true": True,
                        "false": False,
                        "1": True,
                        "0": False,
                        "yes": True,
                        "no": False,
                        "on": True,
                        "off": False,
                        "开启": True,
                        "关闭": False,
                        "开": True,
                        "关": False,
                        "是": True,
                        "否": False,
                    }
                    if vv in mapping:
                        pos_args.append(mapping[vv])
                        t += 1
                    else:
                        break
                else:
                    # 其他类型：把剩余 token 合并成一个字符串
                    pos_args.append(" ".join(tokens[t:]))
                    t = len(tokens)

                i += 1

            return pos_args, kw_args
        except Exception:
            return [event], {}

    def _coerce_first_arg_by_annotation(self, handler: Any, args: str) -> str:
        """把 args 的第一个 token 按 handler 签名尽量转成 int/float/bool。

        解决执行器只传字符串，导致下游用 isinstance(x, int/float/bool) 判断失败的问题。
        """
        try:
            if not args:
                return args
            tokens = args.split()
            if not tokens:
                return args

            sig = inspect.signature(handler)
            params = list(sig.parameters.values())
            if len(params) < 2:
                return args

            ann = params[1].annotation
            if ann is inspect._empty:
                return args

            s = str(ann)
            kind = None
            if ann is int or (
                "int" in s and "float" not in s and "bool" not in s and "str" not in s
            ):
                kind = "int"
            elif ann is float or ("float" in s and "str" not in s):
                kind = "float"
            elif ann is bool or ("bool" in s and "str" not in s):
                kind = "bool"
            else:
                return args

            v = tokens[0]
            if kind == "int":
                if not re.fullmatch(r"[+-]?\d+", v):
                    return args
                tokens[0] = str(int(v))
            elif kind == "float":
                if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", v):
                    return args
                tokens[0] = str(float(v))
            elif kind == "bool":
                vv = v.strip().lower()
                mapping = {
                    "true": True,
                    "false": False,
                    "1": True,
                    "0": False,
                    "yes": True,
                    "no": False,
                    "on": True,
                    "off": False,
                    "开启": True,
                    "关闭": False,
                    "开": True,
                    "关": False,
                    "是": True,
                    "否": False,
                }
                if vv not in mapping:
                    return args
                tokens[0] = "true" if mapping[vv] else "false"

            return " ".join(tokens)
        except Exception:
            return args

    @filter.llm_tool(name="execute_command")
    async def execute_command(
        self, event: AstrMessageEvent, **kwargs
    ) -> CallToolResult:
        """执行当前可用插件的指令，根据用户或 Bot 自己的意图找到并执行对应插件指令；不清楚指令或参数时，用 search_command 查询。将输出发送到当前会话。默认以当前用户身份执行；as_bot=true 时以 Bot 自己的身份执行，支持执行 AstrBot 管理员指令。

        Args:
            command(string): 指令名，不含前缀。
            args(string): 空格分隔的参数；用 @0、@1 等指定 at_user_id_list 中用户的位置（可选）。
            at_user_id_list(array[string]): 需要 @ 的用户 ID：OneBot 用 QQ 号，QQ 官方 Bot 用 member/user OpenID（可选）。
            at_qq_list(array[string]): at_user_id_list 的兼容别名（可选）。
            reply_image_url(string): 引用图片的 URL 或本地路径（可选）。
            as_bot(boolean): false=代理用户，true=Bot 自己执行（可选，默认 false）。

        Returns:
            执行状态、文本/图片或错误；指令输出同时发送到当前会话。
        """
        original_event = event
        event = self._unwrap_message_event(event)
        if event is None:
            logger.warning(
                f"execute_command 无法从工具上下文提取消息事件: {self._describe_event_like(original_event)}"
            )
            return json.dumps(
                {
                    "success": False,
                    "error": f"无法从工具上下文识别消息事件，收到对象类型: {self._describe_event_like(original_event)}",
                },
                ensure_ascii=False,
            )

        command = kwargs.get("command", "").strip()
        args = kwargs.get("args", "").strip()
        at_qq_list = kwargs.get("at_user_id_list")
        if at_qq_list is None:
            at_qq_list = kwargs.get("at_qq_list", [])
        if isinstance(at_qq_list, (str, int)):
            at_qq_list = [str(at_qq_list)]
        else:
            at_qq_list = [str(user_id) for user_id in (at_qq_list or [])]
        reply_image_url = kwargs.get("reply_image_url", "").strip()
        as_bot = kwargs.get("as_bot", False)

        # 记录执行日志
        log_parts = [f"LLM请求执行指令: {command}"]
        if args:
            log_parts.append(f"参数: {args}")
        if at_qq_list:
            log_parts.append(f"@用户: {at_qq_list}")
        if reply_image_url:
            log_parts.append(f"引用图片: {reply_image_url}")
        if as_bot:
            log_parts.append("身份: Bot自己")
        else:
            log_parts.append("身份: 代理用户")
        logger.info(" | ".join(log_parts))

        # 参数检查
        if not command:
            return json.dumps(
                {"success": False, "error": "缺少必需参数: command"}, ensure_ascii=False
            )

        # 刷新缓存（确保获取最新的处理器信息）
        if not self._handler_cache:
            self._build_handler_cache()

        # 1. 检查是否可以执行
        can_exec, reason = self._can_execute(command, event, as_bot=as_bot)
        if not can_exec:
            logger.warning(f"指令执行被拒绝: {command} - {reason}")
            return json.dumps({"success": False, "error": reason}, ensure_ascii=False)

        # 2. 标准化命令名并获取处理器信息
        command = command.lstrip("/~～")
        actual_command = self._alias_to_command.get(command, command)
        handler_info = self._handler_cache.get(actual_command)

        if not handler_info:
            return json.dumps(
                {"success": False, "error": f"未找到指令: {command}"},
                ensure_ascii=False,
            )

        # 3. 获取插件实例
        plugin_instance = self._get_plugin_instance(handler_info["module_path"])
        if not plugin_instance:
            return json.dumps(
                {"success": False, "error": f"无法获取指令 {command} 所属插件的实例"},
                ensure_ascii=False,
            )

        # 4. 执行处理器
        base_event = event
        event_state = self._snapshot_event_state(base_event)
        original_result = (
            base_event.get_result() if hasattr(base_event, "get_result") else None
        )
        result_texts = []
        result_images = []
        result_image_components = []
        handler: StarHandlerMetadata = handler_info["handler"]
        exec_event = base_event

        try:
            if at_qq_list:
                rendered_args = args or ""
                has_placeholders = any(
                    f"@{i}" in rendered_args for i in range(len(at_qq_list))
                )
                if has_placeholders:
                    for i, qq in enumerate(at_qq_list):
                        rendered_args = rendered_args.replace(f"@{i}", f"@{qq}")
                    base_event.message_str = f"/{actual_command}" + (
                        f" {rendered_args}" if rendered_args else ""
                    )
                else:
                    at_text = " ".join(f"@{qq}" for qq in at_qq_list)
                    at_position_mode = self._resolve_at_position_mode(actual_command)
                    if at_position_mode == "after_args":
                        base_event.message_str = (
                            f"/{actual_command}"
                            + (f" {args}" if args else "")
                            + f" {at_text}"
                        )
                    else:
                        base_event.message_str = f"/{actual_command} {at_text}" + (
                            f" {args}" if args else ""
                        )
            else:
                base_event.message_str = f"/{actual_command}" + (
                    f" {args}" if args else ""
                )

            if at_qq_list or reply_image_url:
                components = self._build_message_components(
                    actual_command, args, at_qq_list, reply_image_url
                )
                if hasattr(base_event, "message_obj") and hasattr(
                    base_event.message_obj, "message"
                ):
                    base_event.message_obj.message = components
                    base_event.message_obj.message_str = base_event.message_str
                    logger.debug(
                        f"已构建特殊消息组件: At={len(at_qq_list) if at_qq_list else 0}, Image={bool(reply_image_url)}"
                    )
                else:
                    logger.warning("无法修改 message_obj，可能不支持此操作")
            elif hasattr(base_event, "message_obj") and hasattr(
                base_event.message_obj, "message_str"
            ):
                base_event.message_obj.message_str = base_event.message_str

            if as_bot:
                original_sender_id = base_event.get_sender_id()
                effective_bot_user_id = self._resolve_bot_user_id(base_event)
                self._apply_bot_identity(base_event, effective_bot_user_id)
                exec_event = BotIdentityEventWrapper(
                    base_event,
                    effective_bot_user_id,
                    self.bot_nickname,
                )
                logger.debug(
                    f"已应用Bot身份，原始ID: {original_sender_id}, "
                    f"Bot ID: {effective_bot_user_id}, Bot昵称: {self.bot_nickname}"
                )

            logger.debug(f"执行指令，消息设置为: {base_event.message_str}")

            # Filters must not mutate the caller's result or inherit its stop flag.
            exec_event.clear_result()
            exec_event.continue_event()
            filters_ok, filter_reason, parsed_params = self._validate_handler_filters(
                handler, exec_event
            )
            if not filters_ok:
                logger.warning(f"指令执行被过滤器拒绝: {command} - {filter_reason}")
                return json.dumps(
                    {
                        "success": False,
                        "command": actual_command,
                        "error": filter_reason,
                    },
                    ensure_ascii=False,
                )

            # Discard transient filter results before starting the command handler.
            exec_event.clear_result()
            platform_name = exec_event.get_platform_name()
            sent_count = 0
            send_errors = []
            handler_result = handler.handler(exec_event, **parsed_params)
            try:
                async with aclosing(
                    call_handler(
                        exec_event,
                        lambda *_args, **_kwargs: handler_result,
                        **parsed_params,
                    )
                ) as command_results:
                    async for result in command_results:
                        current_result = exec_event.get_result()
                        if current_result is not None:
                            result = current_result
                            exec_event.clear_result()
                        elif result is None:
                            continue

                        extracted = self._extract_content_from_result(result)
                        result_texts.extend(extracted["texts"])
                        result_images.extend(extracted["images"])
                        result_image_components.extend(extracted["image_components"])
                        prepared_results = self._prepare_results_for_platform(
                            [result], platform_name
                        )
                        use_forward = (
                            self.enable_forward
                            and sum(len(text) for text in extracted["texts"])
                            > self.forward_threshold
                            and platform_name == "aiocqhttp"
                        )

                        # Send before resuming handlers that wait for a user selection.
                        if use_forward and getattr(result, "chain", None):
                            try:
                                node = Node(
                                    uin=exec_event.get_self_id(),
                                    name="珈百璃",
                                    content=result.chain,
                                )
                                await exec_event.send(exec_event.chain_result([node]))
                                sent_count += 1
                                logger.debug("Command result sent as a forward message")
                                continue
                            except Exception as forward_err:
                                logger.warning(
                                    f"Forward message failed; sending normally: {forward_err}"
                                )
                                send_errors.append(str(forward_err))

                        previous_sent_count = sent_count
                        for command_result in prepared_results:
                            try:
                                await exec_event.send(command_result)
                                sent_count += 1
                                logger.debug("Command result sent to user")
                            except Exception as send_err:
                                send_errors.append(str(send_err))
                                logger.warning(
                                    f"Command result send failed: {send_err}"
                                )

                        if prepared_results and sent_count == previous_sent_count:
                            return json.dumps(
                                {
                                    "success": False,
                                    "command": actual_command,
                                    "error": f"指令已执行，但结果发送失败: {'; '.join(send_errors)}",
                                },
                                ensure_ascii=False,
                            )

            finally:
                # Older AstrBot adapters do not close the inner command generator.
                # Finish its cleanup before restoring the caller's event state.
                if inspect.isasyncgen(handler_result):
                    await handler_result.aclose()

            response = {
                "success": True,
                "command": actual_command,
                "args": args if args else None,
            }
            if result_texts:
                response["result"] = "\n".join(result_texts)
            if result_images:
                response["images"] = result_images
                if not result_texts:
                    response["result"] = f"指令返回了 {len(result_images)} 张图片"
            if not result_texts and not result_images:
                response["result"] = "指令执行完成（无输出内容）"
            response["executed_as"] = "bot" if as_bot else "user"
            if send_errors:
                response["send_warning"] = "; ".join(send_errors)

            logger.info(
                f"指令执行成功: {command} (身份: {'Bot' if as_bot else '用户'}), 文本: {len(result_texts)}, 图片: {len(result_images)}"
            )
            return await self._build_llm_tool_result(response, result_image_components)
        except Exception as e:
            logger.error(f"执行指令 {command} 时发生错误: {e}", exc_info=True)
            return json.dumps(
                {
                    "success": False,
                    "command": actual_command,
                    "error": f"执行失败: {str(e)}",
                },
                ensure_ascii=False,
            )
        finally:
            try:
                self._restore_event_state(base_event, event_state)
                if original_result is not None:
                    base_event.set_result(original_result)
                elif hasattr(base_event, "clear_result"):
                    base_event.clear_result()
            except Exception as restore_err:
                logger.warning(f"恢复事件状态失败: {restore_err}")

    @filter.llm_tool(name="list_executable_commands")
    async def list_executable_commands(self, event: AstrMessageEvent, **kwargs) -> str:
        """列出当前用户身份下通过执行器配置和平台检查的指令，按插件分组。

        查找功能或查看可用指令时调用；管理员指令可能对普通用户不可见。
        最终能否执行仍由 execute_command 校验，列入列表不代表可自动执行高影响管理员操作。

        Args:
            category(string): 按插件名筛选，支持部分匹配；留空查询全部（可选）。

        Returns:
            JSON 指令列表，包含总数及按插件分组的名称、描述和别名。
        """
        original_event = event
        event = self._unwrap_message_event(event)
        if event is None:
            logger.warning(
                f"list_executable_commands 无法从工具上下文提取消息事件: {self._describe_event_like(original_event)}"
            )
            return json.dumps(
                {
                    "success": False,
                    "error": f"无法从工具上下文识别消息事件，收到对象类型: {self._describe_event_like(original_event)}",
                },
                ensure_ascii=False,
            )

        category = kwargs.get("category", "").strip()

        logger.info(f"LLM请求列出可执行指令，分类: {category or '全部'}")

        # 刷新缓存
        if not self._handler_cache:
            self._build_handler_cache()

        # 收集可执行的指令
        executable_commands = []

        for cmd_name, handler_info in self._handler_cache.items():
            # 检查是否可执行
            can_exec, _ = self._can_execute(cmd_name, event)
            if not can_exec:
                continue

            # 按分类筛选
            if category and category.lower() not in handler_info["plugin"].lower():
                continue

            executable_commands.append(
                {
                    "command": cmd_name,
                    "description": handler_info["description"],
                    "plugin": handler_info["plugin"],
                    "aliases": handler_info["aliases"],
                }
            )

        # 按插件分组
        plugins_dict = {}
        for cmd in executable_commands:
            plugin = cmd["plugin"]
            if plugin not in plugins_dict:
                plugins_dict[plugin] = []
            plugins_dict[plugin].append(
                {
                    "command": cmd["command"],
                    "description": cmd["description"],
                    "aliases": cmd["aliases"],
                }
            )

        return json.dumps(
            {
                "success": True,
                "total_count": len(executable_commands),
                "plugins": plugins_dict,
            },
            ensure_ascii=False,
            indent=2,
        )

    @filter.command("测试bot身份")
    async def test_bot_identity(self, event: AstrMessageEvent):
        """测试Bot身份切换功能 - 使用包装器方法"""
        original_id = event.get_sender_id()
        test_id = "test_bot_12345"

        try:
            # 使用包装器测试
            wrapped_event = BotIdentityEventWrapper(event, test_id, self.bot_nickname)
            wrapped_id = wrapped_event.get_sender_id()

            # 测试包装器是否能正常访问其他属性
            can_access_message_str = hasattr(wrapped_event, "message_str")
            can_access_send = hasattr(wrapped_event, "send")

            result = f"""🔍 Bot身份测试结果（包装器方法）：
原始ID: {original_id}
测试ID: {test_id}
包装器返回的ID: {wrapped_id}
修改是否成功: {"✅ 是" if str(wrapped_id) == str(test_id) else "❌ 否"}

包装器功能测试:
- 可以访问 message_str: {"✅" if can_access_message_str else "❌"}
- 可以访问 send 方法: {"✅" if can_access_send else "❌"}

Bot配置的ID: {self.bot_user_id}

💡 新方法说明：
现在使用包装器来覆盖 get_sender_id() 方法，
而不是直接修改事件对象的属性。
这样可以确保无论事件对象内部如何实现，
都能正确返回Bot的ID。
"""
            yield event.plain_result(result)
        except Exception as e:
            yield event.plain_result(f"❌ 测试失败: {e}\n{type(e).__name__}: {str(e)}")

    @filter.command("刷新指令缓存", alias={"refresh_commands"})
    async def refresh_cache(self, event: AstrMessageEvent):
        """手动刷新指令处理器缓存"""
        self._build_handler_cache()
        yield event.plain_result(
            f"✅ 指令缓存已刷新，共缓存 {len(self._handler_cache)} 个指令"
        )

    @filter.command("执行器状态", alias={"executor_status"})
    async def executor_status(self, event: AstrMessageEvent):
        """查看LLM指令执行器状态"""
        enabled_str = "✅ 已启用" if self.enabled else "❌ 已禁用"
        whitelist_str = ", ".join(self.whitelist) if self.whitelist else "无限制"
        blacklist_str = ", ".join(self.blacklist) if self.blacklist else "无"
        admin_str = "是" if self.allow_admin_commands else "否"
        admin_users_str = ", ".join(self.admin_users) if self.admin_users else "无"

        status_text = f"""=== LLM 指令执行器状态 ===
🔌 启用状态: {enabled_str}
📝 缓存指令数: {len(self._handler_cache)}
📋 白名单: {whitelist_str}
🚫 黑名单: {blacklist_str}
👑 允许管理员指令: {admin_str}
👤 管理员用户: {admin_users_str}

【可执行指令统计】"""

        # 统计各插件的指令数
        plugin_counts = {}
        for handler_info in self._handler_cache.values():
            plugin = handler_info["plugin"]
            if plugin not in plugin_counts:
                plugin_counts[plugin] = 0
            plugin_counts[plugin] += 1

        for plugin, count in sorted(plugin_counts.items()):
            status_text += f"\n  • {plugin}: {count} 个指令"

        yield event.plain_result(status_text)

    async def terminate(self) -> None:
        """插件卸载时调用"""
        logger.info("LLM指令执行器插件已卸载")
