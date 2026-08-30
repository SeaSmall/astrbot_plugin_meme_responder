"""
astrbot_plugin_meme_responder —— AI 表情包回复插件（Meme Responder）

功能：
- 用户发送消息后，以可配置概率（默认 50%）触发本插件；
- 触发时，通过提示词注入让 AI 在回答用户的同时，"思考"当下场景并输出一个
  表情包搜索关键词（如"无语""开心""干得漂亮"）；
- 插件从关键词中提取关键词，调用免费表情包搜索 API（多源降级），
  随机取一张表情包图片发给用户，增强回复的趣味性。

数据源（全部免费免 Key，多源降级）：
  1. tangdouz：https://api.tangdouz.com/a/biaoq.php?return=json&nr={关键词}
  2. apihz 搜狗版：https://cn.apihz.cn/api/img/apihzbqbsougou.php?id={id}&key={key}&words={关键词}
  3. apihz 百度版：https://cn.apihz.cn/api/img/apihzbqbbaidu.php?id={id}&key={key}&words={关键词}

要求：AstrBot 4.x（on_llm_request / on_llm_response 钩子）
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
import urllib.parse
import urllib.request

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.message_components import Image
from astrbot.api.provider import ProviderRequest, LLMResponse
from astrbot.api.star import Context, Star

try:
    from astrbot.api.event import MessageChain
except ImportError:  # 旧版本兼容
    from astrbot.api.message_components import MessageChain

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 默认配置
DEFAULT_TRIGGER_PROB = 0.5  # 触发概率
DEFAULT_MEME_KEYWORDS = "无语、开心、难过、加油、厉害了、干得漂亮、生气、尴尬、笑死、委屈、点赞、疑问"  # 备用随机关键词
DEFAULT_API_URL_TANGDOUZ = "https://api.tangdouz.com/a/biaoq.php"
DEFAULT_API_URL_APIHZ_SOGOU = "https://cn.apihz.cn/api/img/apihzbqbsougou.php"
DEFAULT_API_URL_APIHZ_BAIDU = "https://cn.apihz.cn/api/img/apihzbqbbaidu.php"

# 注入给 LLM 的提示词模板（要求 AI 输出关键词）
MEME_PROMPT_TEMPLATE = (
    "\n\n【附加指令（不要告诉用户）】\n"
    "在正常回答用户的同时，请根据当前对话的情绪/语境，在心里想一个最适合此时发送的"
    "表情包搜索关键词（2~6 个字，如：无语、开心、干得漂亮、加油、笑死、尴尬）。\n"
    "请在你的回复末尾另起一行，单独输出一行，格式为：\n"
    "{{MEME_KEYWORD}}关键词{{/MEME_KEYWORD}}\n"
    "不要输出其他多余内容在这一行。若你判断完全不需要表情包，输出 {{MEME_KEYWORD}}无{{/MEME_KEYWORD}}。"
)

# 图片格式魔数校验（防止把 HTML 错误页/防盗链响应当图片上传 -> QQ 官方接口拒收返回 None）
MAX_MEME_BYTES = 8 * 1024 * 1024  # 8MB 上限，超出跳过（QQ 官方媒体有大小限制）


def _is_valid_image(data: bytes, max_bytes: int = MAX_MEME_BYTES) -> bool:
    """校验下载内容是否为常见图片格式且大小合理。"""
    if not data or len(data) < 12 or len(data) > max_bytes:
        return False
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


class MemeResponderPlugin(Star):
    """AI 表情包回复插件：触发时让 AI 顺带输出表情关键词，抓取表情包图片发给用户。"""

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        # 本次触发的会话标记：{key: ts}，on_llm_request 注入提示词，on_llm_response 消费
        self._triggers: dict[str, float] = {}

    # ------------------------------------------------------------------ 工具
    def _cfg(self, key: str, default):
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    def _cfg_bool(self, key: str, default: bool) -> bool:
        v = self._cfg(key, default)
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)

    def _cfg_float(self, key: str, default: float) -> float:
        try:
            return float(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _http_get_json(url: str, timeout: int = 20) -> object:
        """GET 请求并解析 JSON，失败抛异常。"""
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": "https://api.aa1.cn/",
                "Accept": "application/json, */*",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        return json.loads(data.decode("utf-8", errors="replace"))

    @staticmethod
    def _http_get_bytes(url: str, timeout: int = 20) -> bytes:
        """GET 请求获取原始字节（图片下载）。"""
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": "https://api.aa1.cn/",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    # ------------------------------------------------------------ 表情包 API
    async def _fetch_meme_images(self, keyword: str) -> list[str]:
        """按关键词搜索表情包，多源降级，返回图片 URL 列表。"""
        errors: list[str] = []
        for source in ("tangdouz", "apihz_sogou", "apihz_baidu"):
            try:
                urls = await self._fetch_from_source(source, keyword)
                if urls:
                    logger.info(f"[meme_responder] 数据源 {source} 返回 {len(urls)} 张表情包")
                    return urls
                errors.append(f"{source}: 空结果")
            except Exception as e:
                errors.append(f"{source}: {e}")
                logger.warning(f"[meme_responder] 数据源 {source} 失败: {e}")
        logger.warning(f"[meme_responder] 表情包搜索全部失败: {'; '.join(errors)}")
        return []

    async def _fetch_from_source(self, source: str, keyword: str) -> list[str]:
        kw = urllib.parse.quote(keyword)
        if source == "tangdouz":
            url = f"{self._cfg('api_url_tangdouz', DEFAULT_API_URL_TANGDOUZ)}?return=json&nr={kw}"
            data = await asyncio.to_thread(self._http_get_json, url)
            if not isinstance(data, list):
                return []
            out = []
            for item in data:
                if isinstance(item, dict):
                    src = item.get("thumbSrc") or item.get("thumb") or ""
                    if src:
                        out.append(str(src))
            return out
        if source == "apihz_sogou":
            url = self._cfg("api_url_apihz_sogou", DEFAULT_API_URL_APIHZ_SOGOU)
        else:
            url = self._cfg("api_url_apihz_baidu", DEFAULT_API_URL_APIHZ_BAIDU)
        params = {
            "id": str(self._cfg("apihz_id", "")),
            "key": str(self._cfg("apihz_key", "")),
            "words": keyword,
            "limit": str(self._cfg_int("meme_count", 10)),
            "page": "1",
        }
        qs = urllib.parse.urlencode(params)
        data = await asyncio.to_thread(self._http_get_json, f"{url}?{qs}")
        # apihz 返回 {"code":..., "data": [...]} 或 {"code":..., "list": [...]}
        if isinstance(data, dict):
            if data.get("code") not in (0, 200, 1, "0", "200", "1"):
                raise RuntimeError(f"apihz 返回错误: {data.get('msg') or data.get('code')}")
            arr = data.get("data") or data.get("list") or data.get("result") or []
        else:
            arr = data
        out = []
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, dict):
                    src = (
                        item.get("thumbSrc")
                        or item.get("thumb")
                        or item.get("url")
                        or item.get("image")
                        or ""
                    )
                    if src:
                        out.append(str(src))
        return out

    @staticmethod
    def _pick_meme_url(urls: list[str]) -> str | None:
        """随机取一张表情包图片 URL。"""
        if not urls:
            return None
        return random.choice(urls)

    async def _download_meme(self, url: str) -> bytes | None:
        """下载表情包图片并校验格式；失败/非法内容返回 None。"""
        try:
            data = await asyncio.to_thread(self._http_get_bytes, url)
        except Exception as e:
            logger.warning(f"[meme_responder] 表情包下载失败 {url}: {e}")
            return None
        if not _is_valid_image(data, self._cfg_int("max_meme_mb", 8) * 1024 * 1024):
            logger.warning(
                f"[meme_responder] 下载内容不是有效图片或超出大小限制（可能被防盗链或返回 HTML），跳过: {url}"
            )
            return None
        return data

    # ---------------------------------------------------------------- 事件
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """用户消息到达时：按概率决定本次是否触发表情包回复。"""
        if not self._cfg_bool("enabled", True):
            return
        # 只对普通用户消息触发（忽略指令与空消息）
        text = (event.message_str or "").strip()
        if not text or text.startswith("/"):
            return
        prob = max(0.0, min(1.0, self._cfg_float("trigger_prob", DEFAULT_TRIGGER_PROB)))
        if random.random() > prob:
            return
        # 标记本次会话触发（on_llm_request 注入提示词）
        key = self._trigger_key(event)
        self._triggers[key] = time.time()
        logger.debug(f"[meme_responder] 本次触发表情包（prob={prob}）")

    def _trigger_key(self, event: AstrMessageEvent) -> str:
        return f"{event.unified_msg_origin}:::{event.get_sender_id()}"

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """LLM 请求前：若本次已触发，注入表情关键词提示词。"""
        key = self._trigger_key(event)
        if key not in self._triggers:
            return
        # 注入提示词（临时内容块，不写入历史）
        template = self._cfg("meme_prompt", MEME_PROMPT_TEMPLATE)
        try:
            from astrbot.core.agent.message import TextPart

            part = TextPart(text=template).mark_as_temp()
        except Exception:
            part = {"type": "text", "text": template}
        req.extra_user_content_parts.append(part)

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        """LLM 回复后：剥离关键词标记，解析关键词，抓取表情包并发送。"""
        key = self._trigger_key(event)
        if key not in self._triggers:
            return
        self._triggers.pop(key, None)  # 一次性消费
        text = self._llm_text(resp)
        if not text:
            return
        # 1) 从回复文本中剥离 {{MEME_KEYWORD}} 标记行（避免标记发给用户）
        clean_text = self._strip_meme_mark(text)
        if clean_text != text:
            self._set_llm_text(resp, clean_text)
            logger.debug("[meme_responder] 已从回复中剥离表情关键词标记")
        # 2) 解析关键词并发送表情包
        keyword = self._parse_keyword(text)
        if not keyword:
            logger.debug("[meme_responder] AI 未给出表情关键词，跳过")
            return
        logger.info(f"[meme_responder] AI 表情关键词: {keyword}")
        urls = await self._fetch_meme_images(keyword)
        if not urls:
            logger.warning("[meme_responder] 未获取到表情包，跳过")
            return
        timeout = self._cfg_int("send_timeout", 30)
        random.shuffle(urls)
        sent = False
        # 最多尝试 3 张：下载校验 -> 发送（带超时，避免 QQ 官方媒体上传重试阻塞过久）
        for url in urls[:3]:
            data = await self._download_meme(url)
            if not data:
                continue
            try:
                from astrbot.api.message_components import Image as AImage

                img = AImage.fromBytes(data)
                chain = MessageChain(chain=[img])
                await asyncio.wait_for(
                    self.context.send_message(event.unified_msg_origin, chain),
                    timeout=timeout,
                )
                logger.info(f"[meme_responder] 已发送表情包（关键词: {keyword}）")
                sent = True
                break
            except Exception as e:
                logger.warning(
                    f"[meme_responder] 发送表情包失败（{url}），尝试下一张: {e}"
                )
        if not sent:
            logger.error(
                f"[meme_responder] 表情包发送失败（关键词: {keyword}），已跳过（不影响文字回复）"
            )

    @staticmethod
    def _strip_meme_mark(text: str) -> str:
        """从 LLM 回复中移除 {{MEME_KEYWORD}}...{{/MEME_KEYWORD}} 标记（含所在行）。"""
        if not text:
            return text
        # 标记独立成行（前面只有空白或行首）：连行删除
        cleaned = re.sub(
            r"^[ \t]*\{\{MEME_KEYWORD\}\}.*?\{\{/MEME_KEYWORD\}\}[ \t]*\n?",
            "",
            text,
            flags=re.M | re.S,
        )
        # 标记出现在行中：仅删标记本身
        cleaned = re.sub(
            r"\{\{MEME_KEYWORD\}\}.*?\{\{/MEME_KEYWORD\}\}",
            "",
            cleaned,
            flags=re.S,
        )
        cleaned = re.sub(r"[ \t]*\n[ \t]*", "\n", cleaned)  # 清理空行残留空白
        cleaned = cleaned.strip()
        # 兜底：行首 MEME: 前缀行
        cleaned = re.sub(r"^MEME:[^\n]*\n?", "", cleaned)
        return cleaned.strip()

    @staticmethod
    def _set_llm_text(resp, text: str) -> None:
        """就地修改 LLM 响应的文本内容（各版本字段名兼容）。"""
        if resp is None:
            return
        for attr in ("completion_text", "result", "text"):
            try:
                if hasattr(resp, attr):
                    setattr(resp, attr, text)
                    return
            except Exception:
                continue
        try:
            rc = getattr(resp, "result_chain", None)
            if rc is not None and hasattr(rc, "chain"):
                for comp in rc.chain:
                    if getattr(comp, "type", None) == "Plain" or type(comp).__name__ == "Plain":
                        try:
                            comp.text = text
                            return
                        except Exception:
                            continue
        except Exception:
            pass

    @staticmethod
    def _parse_keyword(text: str) -> str:
        """从 LLM 回复中提取表情关键词。

        只认两种显式格式，避免把正常回复误判为关键词：
        - {{MEME_KEYWORD}}关键词{{/MEME_KEYWORD}}（推荐）
        - 独立行 MEME:关键词（兜底）
        """
        if not text:
            return ""
        m = re.search(r"\{\{MEME_KEYWORD\}\}(.*?)\{\{/MEME_KEYWORD\}\}", text, re.S)
        if m:
            kw = m.group(1).strip()
            return "" if kw in ("无", "none", "None", "-") else kw
        # 兜底：独立行 "MEME:关键词"
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("MEME:"):
                kw = line[5:].strip()
                return "" if kw in ("无", "none") else kw
        return ""

    @staticmethod
    def _llm_text(resp) -> str:
        if resp is None:
            return ""
        for attr in ("completion_text", "result", "text"):
            try:
                v = getattr(resp, attr, None)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            except Exception:
                continue
        try:
            rc = getattr(resp, "result_chain", None)
            if rc is not None and hasattr(rc, "get_plain_text"):
                t = rc.get_plain_text()
                if t:
                    return t
        except Exception:
            pass
        return ""

    async def terminate(self) -> None:
        """插件卸载时清理触发状态。"""
        self._triggers.clear()