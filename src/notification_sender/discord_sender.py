# -*- coding: utf-8 -*-
"""
Discord 发送提醒服务

职责：
1. 通过 webhook 或 Discord bot API 发送 Discord 消息
"""
import logging
import re
import time
from typing import Optional

try:
    from opencc import OpenCC
    _OPENCC_S2TWP = OpenCC("s2twp.json")
except Exception:
    _OPENCC_S2TWP = None

import requests

from src.config import Config
from src.formatters import (
    MIN_MAX_WORDS,
    chunk_content_by_max_words,
    strip_hidden_markdown_metadata,
)


logger = logging.getLogger(__name__)


DISCORD_MAX_CONTENT_LENGTH = 2000
DISCORD_MAX_RETRIES = 3
DISCORD_CHUNK_SLEEP_SECONDS = 1


class DiscordSender:
    
    def __init__(self, config: Config):
        """
        初始化 Discord 配置

        Args:
            config: 配置对象
        """
        self._discord_config = {
            'bot_token': getattr(config, 'discord_bot_token', None),
            'channel_id': getattr(config, 'discord_main_channel_id', None),
            'webhook_url': getattr(config, 'discord_webhook_url', None),
        }
        self._discord_max_words = self._normalize_max_words(
            getattr(config, 'discord_max_words', DISCORD_MAX_CONTENT_LENGTH)
        )
        self._webhook_verify_ssl = getattr(config, 'webhook_verify_ssl', True)

    _NOISE_MARKERS_RE = re.compile(
        r"(?:資料缺失|数据缺失|行情缺失|未核實|未核实|未核驗|未核验|"
        r"無法判斷|无法判断|無法確認|无法确认|無從確認|无从确认|"
        r"不足以確認|不足以确认|不足以判斷|不足以判断|條件不足|条件不足|"
        r"暫不可用|暂不可用|計算口徑未|计算口径未|缺乏歷史估值|缺乏历史估值|"
        r"未納入籌碼判斷|未纳入筹码判断|"
        r"降級估算價|降级估算价|報價來源降級|报价来源降级|報價降級|报价降级|"
        r"行情來源降級|行情来源降级|行情為降級來源|行情为降级来源|行情使用備用來源|行情使用备用来源|"
        r"已發生的交易事實|已发生的交易事实|"
        r"即時疊加|即时叠加|盤中即時覆蓋|盘中即时覆盖|含盤中資料疊加|含盘中资料叠加|"
        r"僅部分可用|仅部分可用|部分可用|"
        r"具體價位執行前需複核|具体价位执行前需复核|需以正式日線複核|需以正式日线复核|掛單前應以完整日線複核|挂单前应以完整日线复核|"
        r"quote:\s*fallback|technical:\s*partial)"
    )
    _NOISE_SECTION_RE = re.compile(
        r"^(?:#{1,4}\s*(?:資料邊界|数据边界|資料限制|数据限制)|(?:\*\*)?(?:資料限制|数据限制)(?:\*\*)?\s*[:：])\s*$"
    )
    _EMPTY_LABEL_RE = re.compile(
        r"^(?:[-*•]\s*)?(?:[⚠️✅❌🟡🟢🔴⚪📊💭📢🚨✨🎯📍💰🛑🎊💡]+\s*)?"
        r"(?:\*\*[^*]+\*\*\s*[:：]?|[^:：\n]{1,16}[:：])\s*\*?$"
    )

    @classmethod
    def _strip_insufficient_data_noise(cls, content: str) -> str:
        """Remove 'insufficient data / cannot judge' filler before posting to Discord."""
        lines = content.splitlines()
        out: list[str] = []
        skip_section = False

        for line in lines:
            stripped = line.strip()
            if cls._NOISE_SECTION_RE.match(stripped):
                skip_section = True
                continue
            if skip_section:
                if stripped.startswith(("-", "*", "•")) or stripped == "":
                    continue
                skip_section = False

            if not cls._NOISE_MARKERS_RE.search(line):
                out.append(line)
                continue

            # Keep useful clauses in the same line while dropping filler clauses.
            parts = re.split(r"([。；;])", line)
            kept: list[str] = []
            idx = 0
            while idx < len(parts):
                seg = parts[idx]
                sep = parts[idx + 1] if idx + 1 < len(parts) else ""
                idx += 2
                if not seg.strip():
                    continue
                if cls._NOISE_MARKERS_RE.search(seg):
                    # Handle "報價顯示動態本益比25.94倍，但計算口徑未核實"
                    sub = re.split(r"[，,]\s*(?:但|且)?", seg, maxsplit=1)
                    if len(sub) > 1 and sub[0].strip() and not cls._NOISE_MARKERS_RE.search(sub[0]):
                        kept.append(sub[0].rstrip() + "。")
                    continue
                kept.append(seg + sep)

            rebuilt = re.sub(r"[；;]+$", "。", "".join(kept).strip())
            if not rebuilt or cls._EMPTY_LABEL_RE.match(rebuilt):
                continue
            if line.strip().endswith("*") and not rebuilt.endswith("*"):
                rebuilt += "*"
            out.append(rebuilt)

        return "\n".join(out)

    @staticmethod
    def _format_for_discord(content: str) -> str:
        """Convert Markdown tables and noisy rules into Discord-friendly lines."""
        content = DiscordSender._strip_insufficient_data_noise(content)
        lines = content.splitlines()
        out: list[str] = []
        i = 0
        sep_re = re.compile(r"^\|[\s:\-|]+\|$")

        while i < len(lines):
            line = lines[i]
            stripped = line.strip()

            if stripped == "---":
                out.append("")
                i += 1
                continue

            # Detect Markdown table block: header row + separator row
            if (
                stripped.startswith("|")
                and stripped.endswith("|")
                and i + 1 < len(lines)
                and sep_re.match(lines[i + 1].strip())
            ):
                headers = [c.strip() for c in stripped.strip("|").split("|")]
                i += 2
                while i < len(lines):
                    row_str = lines[i].strip()
                    if not (row_str.startswith("|") and row_str.endswith("|")):
                        break
                    cells = [c.strip() for c in row_str.strip("|").split("|")]
                    if len(cells) == 2:
                        k, v = cells[0], cells[1]
                        label = k if "**" in k else f"**{k}**"
                        out.append(f"• {label}：{v}")
                    else:
                        pairs = [
                            f"**{h}** {c}" if h else c
                            for h, c in zip(headers, cells)
                            if c
                        ]
                        if pairs:
                            out.append("• " + "｜".join(pairs))
                    i += 1
                continue

            out.append(line)
            i += 1

        return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()

    @staticmethod
    def _normalize_max_words(value) -> int:
        try:
            configured = int(value)
        except (TypeError, ValueError):
            configured = DISCORD_MAX_CONTENT_LENGTH
        return max(MIN_MAX_WORDS, min(configured, DISCORD_MAX_CONTENT_LENGTH))
    
    def _is_discord_configured(self) -> bool:
        """检查 Discord 配置是否完整（支持 Bot 或 Webhook）"""
        # 只要配置了 Webhook 或完整的 Bot Token+Channel，即视为可用
        bot_ok = bool(self._discord_config['bot_token'] and self._discord_config['channel_id'])
        webhook_ok = bool(self._discord_config['webhook_url'])
        return bot_ok or webhook_ok
    
    def send_to_discord(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """
        推送消息到 Discord（支持 Webhook 和 Bot API）
        
        Args:
            content: Markdown 格式的消息内容
            
        Returns:
            是否发送成功
        """
        sanitized_content = strip_hidden_markdown_metadata(content).strip()
        if not sanitized_content:
            logger.warning("Discord message content is empty, skipping notification")
            return False

        sanitized_content = self._format_for_discord(sanitized_content)
        if _OPENCC_S2TWP is not None:
            sanitized_content = _OPENCC_S2TWP.convert(sanitized_content)

        # 分割内容，避免单条消息超过 Discord 限制
        chunks = self._split_discord_content(sanitized_content)

        # 优先使用 Webhook（配置简单，权限低）
        if self._discord_config['webhook_url']:
            return self._send_discord_chunks(
                chunks,
                self._send_discord_webhook,
                "Webhook",
                timeout_seconds=timeout_seconds,
            )

        # 其次使用 Bot API（权限高，需要 channel_id）
        if self._discord_config['bot_token'] and self._discord_config['channel_id']:
            return self._send_discord_chunks(
                chunks,
                self._send_discord_bot,
                "Bot",
                timeout_seconds=timeout_seconds,
            )

        logger.warning("Discord configuration incomplete, skipping notification")
        return False

    def _split_discord_content(self, content: str) -> list[str]:
        """按 Discord content 上限拆分消息。"""
        try:
            chunks = chunk_content_by_max_words(content, self._discord_max_words)
            if len(chunks) > 1:
                chunks = chunk_content_by_max_words(
                    content,
                    self._discord_max_words,
                    add_page_marker=True,
                )
            return chunks
        except ValueError as e:
            logger.error("Failed to split Discord message: %s", e)
            return chunk_content_by_max_words(
                content,
                DISCORD_MAX_CONTENT_LENGTH,
                add_page_marker=True,
            )

    def _send_discord_chunks(
        self,
        chunks: list[str],
        send_once,
        channel_name: str,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """逐片发送 Discord 消息；失败片不应阻断后续片尝试。"""
        total_chunks = len(chunks)
        success_count = 0

        if total_chunks > 1:
            logger.info("Discord %s sending in %d chunks", channel_name, total_chunks)

        for i, chunk in enumerate(chunks):
            if send_once(chunk, timeout_seconds=timeout_seconds):
                success_count += 1
                if total_chunks > 1:
                    logger.info("Discord %s chunk %d/%d sent successfully", channel_name, i + 1, total_chunks)
            else:
                logger.error("Discord %s chunk %d/%d send failed", channel_name, i + 1, total_chunks)

            if i < total_chunks - 1:
                time.sleep(DISCORD_CHUNK_SLEEP_SECONDS)

        return success_count == total_chunks

  
    def _send_discord_webhook(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """
        使用 Webhook 发送消息到 Discord
        
        Discord Webhook 支持 Markdown 格式
        
        Args:
            content: Markdown 格式的消息内容
            
        Returns:
            是否发送成功
        """
        payload = {
            'content': content,
            'username': 'A股分析机器人',
            'avatar_url': 'https://picsum.photos/200'
        }

        return self._post_discord_message(
            self._discord_config['webhook_url'],
            payload,
            success_statuses=(200, 204),
            verify=self._webhook_verify_ssl,
            timeout_seconds=timeout_seconds,
            channel_name="Webhook",
        )
    
    def _send_discord_bot(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """
        使用 Bot API 发送消息到 Discord
        
        Args:
            content: Markdown 格式的消息内容
            
        Returns:
            是否发送成功
        """
        headers = {
            'Authorization': f'Bot {self._discord_config["bot_token"]}',
            'Content-Type': 'application/json'
        }
        payload = {'content': content}
        url = f'https://discord.com/api/v10/channels/{self._discord_config["channel_id"]}/messages'

        return self._post_discord_message(
            url,
            payload,
            headers=headers,
            success_statuses=(200,),
            timeout_seconds=timeout_seconds,
            channel_name="Bot",
        )

    def _post_discord_message(
        self,
        url: str,
        payload: dict,
        *,
        success_statuses: tuple[int, ...],
        headers: Optional[dict] = None,
        verify: Optional[bool] = None,
        timeout_seconds: Optional[float] = None,
        channel_name: str,
    ) -> bool:
        """发送单条 Discord 消息，并复用 Telegram 的有限重试思路处理 429/5xx。"""
        request_kwargs = {
            'json': payload,
            'timeout': timeout_seconds or 10,
        }
        if headers:
            request_kwargs['headers'] = headers
        if verify is not None:
            request_kwargs['verify'] = verify

        for attempt in range(1, DISCORD_MAX_RETRIES + 1):
            try:
                response = requests.post(url, **request_kwargs)
            except requests.exceptions.RequestException as e:
                if attempt < DISCORD_MAX_RETRIES:
                    delay = 2 ** attempt
                    logger.warning(
                        "Discord %s request error (%d/%d): %s; retrying in %ss",
                        channel_name,
                        attempt,
                        DISCORD_MAX_RETRIES,
                        e,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                logger.error("Discord %s request failed after retries: %s", channel_name, e)
                return False

            if response.status_code in success_statuses:
                logger.info("Discord %s message sent successfully", channel_name)
                return True

            if response.status_code == 429 and attempt < DISCORD_MAX_RETRIES:
                retry_after = self._get_retry_after_seconds(response, attempt)
                logger.warning(
                    "Discord %s rate limited; retrying in %ss (%d/%d)",
                    channel_name,
                    retry_after,
                    attempt,
                    DISCORD_MAX_RETRIES,
                )
                time.sleep(retry_after)
                continue

            if response.status_code >= 500 and attempt < DISCORD_MAX_RETRIES:
                delay = 2 ** attempt
                logger.warning(
                    "Discord %s server error HTTP %s (%d/%d); retrying in %ss",
                    channel_name,
                    response.status_code,
                    attempt,
                    DISCORD_MAX_RETRIES,
                    delay,
                )
                time.sleep(delay)
                continue

            logger.error(
                "Discord %s send failed: %s %s",
                channel_name,
                response.status_code,
                response.text,
            )
            return False

        return False

    @staticmethod
    def _get_retry_after_seconds(response, attempt: int) -> float:
        try:
            retry_after = response.json().get('retry_after')
            if retry_after is not None:
                return max(0.0, float(retry_after))
        except (AttributeError, TypeError, ValueError):
            pass

        try:
            retry_after = response.headers.get('Retry-After')
            if retry_after is not None:
                return max(0.0, float(retry_after))
        except AttributeError:
            pass

        return float(2 ** attempt)
