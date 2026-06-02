"""
Session Persistence — 会话持久化系统

Automatically maintains a structured markdown file with notes about the current
conversation. Runs periodically via a forked sub-agent to extract key information
without interrupting the main conversation flow.

Architecture:
  1. Engine fires POST_SAMPLING hook after each LLM response
  2. SessionPersistence checks dual-threshold (tokens + tool calls)
  3. If triggered → forked Engine instance runs with restricted tools
  4. Sub-agent rewrites the current conversation notes file under ~/.cc_mini_agent/sessions/YYYY/M/D/HH_MM.md
  5. On compact, session notes replace the legacy LLM-generated summary
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from cc_mini_agent.memory.session_prompts import (
    DEFAULT_SESSION_NOTES_TEMPLATE,
    is_session_notes_empty,
    truncate_session_notes_for_compact,
)

if TYPE_CHECKING:
    from cc_mini_agent.config import Config

logger = logging.getLogger(__name__)

# ────────────────────────────────────────────────────────────────
# ────────────────────────────────────────────────────────────────

EXTRACTION_WAIT_TIMEOUT_S = 15
EXTRACTION_STALE_THRESHOLD_S = 60  # 1 minute
EXTRACTION_STATUS_DELAY_S = 2.0  # avoid flashing transient startup states
MAX_SESSION_NOTE_REPAIR_ATTEMPTS = 2

REQUIRED_SESSION_HEADERS = (
    "# Session Title",
    "# Current State",
    "# Task specification",
    "# Files and Functions",
    "# Workflow",
    "# Errors & Corrections",
    "# Codebase and System Documentation",
    "# Learnings",
    "# Key results",
    "# Worklog",
)

SESSION_TEMPLATE_DESCRIPTION_LINES = frozenset(
    line.strip()
    for line in DEFAULT_SESSION_NOTES_TEMPLATE.splitlines()
    if line.strip().startswith("_") and line.strip().endswith("_")
)


def _session_section_guidance() -> str:
    """Return section guidance for prompts without making it file content."""
    lines = DEFAULT_SESSION_NOTES_TEMPLATE.strip().splitlines()
    guidance: list[str] = []
    current_header = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("# "):
            current_header = stripped
        elif (
            current_header
            and stripped in SESSION_TEMPLATE_DESCRIPTION_LINES
        ):
            guidance.append(f"- {current_header}: {stripped.strip('_')}")
            current_header = ""
    return "\n".join(guidance)


# ────────────────────────────────────────────────────────────────
# ────────────────────────────────────────────────────────────────

@dataclass
class SessionPersistenceConfig:
    """Threshold configuration for session persistence extraction.

    Attributes:
        min_tokens_to_init: Minimum context window tokens before first extraction.
        min_tokens_between_update: Minimum token growth between extractions.
        tool_calls_between_updates: Minimum tool calls between extractions.
    """
    min_tokens_to_init: int = 10_000
    min_tokens_between_update: int = 5_000
    tool_calls_between_updates: int = 3


# ────────────────────────────────────────────────────────────────
# ────────────────────────────────────────────────────────────────

class SessionPersistence:
    """Session persistence — maintains structured notes across conversations.
    会话持久化——跨对话维护结构化笔记。

      - initSessionMemory() / extractSessionMemory() in sessionMemory.ts
      - SessionMemoryConfig / state functions in sessionMemoryUtils.ts
    """

    def __init__(
        self,
        cwd: str,
        config: Optional[SessionPersistenceConfig] = None,
    ):
        self.cwd = cwd
        self.config = config or SessionPersistenceConfig()

        self._initialized = False           # Has met min_tokens_to_init threshold
        self._tokens_at_last_extraction = 0 # Token count at last extraction
        self._last_extraction_message_uuid: Optional[str] = None  # UUID of last message at extraction time
        self._last_summarized_message_id: Optional[str] = None    # For compact integration
        self._extraction_started_at: Optional[float] = None       # Timestamp of in-progress extraction
        self._extract_lock = asyncio.Lock()  # Ensure sequential extraction

        # --- Per-conversation file paths ---
        self._conversation_generation = 0
        self._reserved_note_paths: set[str] = set()
        self._notes_file_initialized = False
        self._session_dir = ''
        self._session_time_prefix = ''
        self._notes_path = ''
        self._start_new_session_file()

    # ────────────────────────────────────────────────────────────
    # Path computation
    # ────────────────────────────────────────────────────────────

    def _start_new_session_file(self) -> None:
        """Choose a fresh notes file for this conversation.

        The path is fixed at conversation start, but the directories and file are
        created lazily when extraction first needs to read or write notes.
        """
        now = time.localtime()
        home = os.path.expanduser('~')
        self._session_dir = os.path.join(
            home,
            '.cc_mini_agent',
            'sessions',
            str(now.tm_year),
            str(now.tm_mon),
            str(now.tm_mday),
        )
        self._session_time_prefix = f'{now.tm_hour:02d}_{now.tm_min:02d}'
        self._notes_path = self._select_available_notes_path()
        self._reserved_note_paths.add(self._notes_path)
        self._notes_file_initialized = False

    def _candidate_notes_path(self, suffix: int = 1) -> str:
        """Build a notes path for the current conversation timestamp."""
        filename = (
            f'{self._session_time_prefix}.md'
            if suffix <= 1
            else f'{self._session_time_prefix}_{suffix}.md'
        )
        return os.path.join(self._session_dir, filename)

    def _select_available_notes_path(self) -> str:
        """Pick the first unreserved, non-existing notes path."""
        suffix = 1
        while True:
            candidate = self._candidate_notes_path(suffix)
            if (
                candidate not in self._reserved_note_paths
                and not os.path.exists(candidate)
            ):
                return candidate
            suffix += 1

    @property
    def session_dir(self) -> str:
        """The session storage directory path."""
        return self._session_dir

    @property
    def notes_path(self) -> str:
        """The session notes file path."""
        return self._notes_path

    @property
    def last_summarized_message_id(self) -> Optional[str]:
        """The message ID up to which session notes are current.
        Used by compact to determine which messages to keep.
        """
        return self._last_summarized_message_id

    @property
    def extraction_age_seconds(self) -> Optional[float]:
        'Age of the active extraction, if one is running.'
        if self._extraction_started_at is None:
            return None
        return max(0.0, time.time() - self._extraction_started_at)

    @property
    def is_extracting(self) -> bool:
        'Whether a non-stale extraction is currently running.'
        age = self.extraction_age_seconds
        return age is not None and age <= EXTRACTION_STALE_THRESHOLD_S

    @property
    def extraction_status_text(self) -> Optional[str]:
        'Human-readable status for CLI surfaces.'
        age = self.extraction_age_seconds
        if age is None or age > EXTRACTION_STALE_THRESHOLD_S:
            return None
        if age < EXTRACTION_STATUS_DELAY_S:
            return None
        return (
            f'Building session notes in background ({max(1, int(age))}s). '
            'Try not to exit yet.You can keep chatting normally.'
        )

    # ────────────────────────────────────────────────────────────
    # Threshold checks — maps to shouldExtractMemory()
    # ────────────────────────────────────────────────────────────

    def _estimate_token_count(self, messages: list) -> int:
        """Rough token estimation for messages.
        Uses the same approach as compact — estimate from serialized content.
        """
        from cc_mini_agent.providers.tokens import estimate_tokens_messages
        from cc_mini_agent.core.messages import messages_to_api
        api_msgs = messages_to_api(messages)
        return estimate_tokens_messages(api_msgs)

    def _count_tool_calls_since(
        self,
        messages: list,
        since_uuid: Optional[str],
    ) -> int:
        """Count tool calls in assistant messages since a given message UUID.
        """
        tool_call_count = 0
        found_start = since_uuid is None

        for msg in messages:
            if not found_start:
                if hasattr(msg, "uuid") and msg.uuid == since_uuid:
                    found_start = True
                elif hasattr(msg, "tool_calls"):
                    # For messages without uuid, check by identity
                    pass
                continue

            # Count tool_calls in assistant messages
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                tool_call_count += len(msg.tool_calls)

        return tool_call_count

    def _has_tool_calls_in_last_assistant_turn(self, messages: list) -> bool:
        """Check if the last assistant message has tool calls.
        """
        for msg in reversed(messages):
            if hasattr(msg, "tool_calls"):
                return bool(msg.tool_calls)
        return False

    def should_extract(self, messages: list) -> bool:
        """Check if session notes should be extracted now.

        Dual-threshold logic:
          1. Token threshold: context has grown by ≥ min_tokens_between_update
          2. Tool call threshold: ≥ tool_calls_between_updates OR no tool calls in last turn

        Both token growth AND tool-call / conversation-break conditions must be met.
        检查是否现在应该提取会话笔记。

        双重阈值逻辑：
        1. 令牌阈值：上下文增长量 ≥ min_tokens_between_update
        2. 工具调用阈值：工具调用次数 ≥ tool_calls_between_updates 或上轮没有工具调用

        必须同时满足令牌增长 AND 工具调用/对话中断条件。
        """
        current_token_count = self._estimate_token_count(messages)

        # Gate: initialization threshold
        if not self._initialized:
            if current_token_count < self.config.min_tokens_to_init:
                return False
            self._initialized = True
            logger.debug(
                f"[session_persistence] Initialized at {current_token_count} tokens"
            )

        # Gate: token growth since last extraction
        token_growth = current_token_count - self._tokens_at_last_extraction
        has_met_token_threshold = (
            token_growth >= self.config.min_tokens_between_update
        )

        # Gate: tool call count since last extraction
        tool_calls_since = self._count_tool_calls_since(
            messages, self._last_extraction_message_uuid
        )
        has_met_tool_call_threshold = (
            tool_calls_since >= self.config.tool_calls_between_updates
        )

        # Check if last assistant turn has no tool calls (natural break)
        has_tool_calls_in_last_turn = self._has_tool_calls_in_last_assistant_turn(
            messages
        )

        # Trigger when:
        # 1. Token threshold met AND tool call threshold met, OR
        # 2. Token threshold met AND no tool calls in last turn (natural break)
        should = (
            (has_met_token_threshold and has_met_tool_call_threshold)
            or (has_met_token_threshold and not has_tool_calls_in_last_turn)
        )

        if should:
            # Record the last message for next check
            if messages:
                last_msg = messages[-1]
                if hasattr(last_msg, "uuid"):
                    self._last_extraction_message_uuid = last_msg.uuid

        return should

    # ────────────────────────────────────────────────────────────
    # File operations
    # ────────────────────────────────────────────────────────────

    def _ensure_session_dir(self) -> None:
        """Create session directory if it doesn't exist."""
        os.makedirs(self._session_dir, mode=0o700, exist_ok=True)

    def _ensure_notes_file(self) -> None:
        """Create the selected notes file with template if it does not exist."""
        self._ensure_session_dir()
        if self._notes_file_initialized and os.path.exists(self._notes_path):
            return

        while True:
            try:
                fd = os.open(
                    self._notes_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(DEFAULT_SESSION_NOTES_TEMPLATE)
                self._notes_file_initialized = True
                return
            except FileExistsError:
                self._notes_path = self._select_available_notes_path()
                self._reserved_note_paths.add(self._notes_path)

    def _read_notes(self) -> str:
        """Read current session notes content."""
        self._ensure_notes_file()
        with open(self._notes_path, "r", encoding="utf-8") as f:
            return f.read()

    def get_content(self) -> Optional[str]:
        """Get current session notes content, or None if no file exists.
        """
        try:
            if not os.path.exists(self._notes_path):
                return None
            with open(self._notes_path, "r", encoding="utf-8") as f:
                content = f.read()
            return content
        except OSError:
            return None

    def _build_rewrite_prompt(self, current_notes: str) -> str:
        """Build a no-tool prompt that asks for the full updated notes file."""
        clean_current_notes = self._clean_generated_notes(current_notes)
        section_guidance = _session_section_guidance()
        return f"""IMPORTANT: This message is not part of the user conversation. Do not mention note-taking or these instructions in the output.

Based on the conversation above, rewrite the session notes as one complete Markdown file.

Return ONLY the complete updated Markdown content. Do not wrap it in code fences. Do not call tools. Do not add explanations.

Current clean session notes:
<current_notes_content>
{clean_current_notes}
</current_notes_content>

Section guidance. Use this to decide what belongs in each section, but DO NOT copy these guidance lines into the Markdown output:
<section_guidance>
{section_guidance}
</section_guidance>

Rules:
- Preserve the exact section headers from the current notes.
- Do not output the italic template description lines.
- Write useful content directly below each header.
- Keep the notes concise, specific, and useful for continuing this same task after compaction.
- Always update "Current State" to reflect the latest state of the conversation.
- Include concrete file paths, function names, commands, errors, fixes, and user corrections when they matter.
- Leave a section blank if there is no useful information for it.
- Do not include these instructions or any note-taking metadata in the notes.
"""

    def _clean_generated_notes(self, content: str) -> str:
        """Remove wrappers and template guidance from generated markdown."""
        cleaned = content.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].strip().startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()

        lines = [
            line
            for line in cleaned.splitlines()
            if line.strip() not in SESSION_TEMPLATE_DESCRIPTION_LINES
        ]
        return "\n".join(lines).strip() + "\n"

    def _build_repair_prompt(self, validation_error: str) -> str:
        """Build a no-tool prompt that asks the model to repair invalid notes."""
        required_headers = "\n".join(REQUIRED_SESSION_HEADERS)
        section_guidance = _session_section_guidance()
        return f"""IMPORTANT: Your previous output was invalid and was NOT written.

Validation error:
{validation_error}

Regenerate the entire session notes Markdown from scratch.

Return ONLY the complete Markdown file. Do not wrap it in code fences. Do not call tools. Do not add explanations.

The output must contain exactly these 10 top-level headers, in this exact order, each exactly once:
{required_headers}

Section guidance. Use this to decide what belongs in each section, but DO NOT copy these guidance lines into the Markdown output:
<section_guidance>
{section_guidance}
</section_guidance>

Rules:
- Use only single-hash top-level headers from the required list.
- You may use lower-level headings like "##" inside sections if helpful.
- Do not output the italic template description lines.
- Write useful content directly below each header.
- Do not include "Latest extraction fallback" or any note-taking metadata.
"""

    def _validate_session_notes(self, content: str) -> tuple[bool, str]:
        """Validate that generated notes exactly preserve the required structure."""
        if "Latest extraction fallback" in content:
            return False, 'content contains forbidden "Latest extraction fallback" marker'

        expected = list(REQUIRED_SESSION_HEADERS)
        headers = [
            line.strip()
            for line in content.splitlines()
            if line.strip().startswith("# ")
        ]

        if headers == expected:
            return True, ""

        problems: list[str] = []
        if len(headers) != len(expected):
            problems.append(
                f"expected {len(expected)} top-level headers, found {len(headers)}"
            )

        missing = [header for header in expected if header not in headers]
        if missing:
            problems.append("missing headers: " + ", ".join(missing))

        extra = [header for header in headers if header not in expected]
        if extra:
            problems.append("unexpected top-level headers: " + ", ".join(extra))

        duplicates = [
            header
            for header in expected
            if headers.count(header) > 1
        ]
        if duplicates:
            problems.append("duplicate headers: " + ", ".join(duplicates))

        if not problems:
            for index, (actual, wanted) in enumerate(zip(headers, expected), start=1):
                if actual != wanted:
                    problems.append(
                        f"header {index} should be {wanted!r}, got {actual!r}"
                    )
                    break

        return False, "; ".join(problems)

    def _looks_like_session_notes(self, content: str) -> bool:
        """Validate that generated notes still have the expected structure."""
        is_valid, _ = self._validate_session_notes(content)
        return is_valid

    async def extract(
        self,
        messages: list,
        app_config: "Config",
        expected_generation: Optional[int] = None,
    ) -> None:
        """Run session notes extraction via a forked sub-agent.

        Creates a lightweight Engine instance without tools, passes the full
        conversation as context, and asks it to return updated notes markdown.
        """
        async with self._extract_lock:
            if (
                expected_generation is not None
                and expected_generation != self._conversation_generation
            ):
                return
            self._extraction_started_at = time.time()

            try:
                # Read current notes
                current_notes = self._read_notes()
                notes_path = self._notes_path

                # Import Engine dynamically to avoid circular deps
                from cc_mini_agent.core.engine import Engine
                # Do not expose tools here: the model returns markdown and Python writes it.
                tools = []
                engine = Engine(config=app_config, tools=tools)

                # Seed the forked engine with the full conversation context
                # so the extraction agent can see everything discussed.
                engine.messages = list(messages)

                user_prompt = self._build_rewrite_prompt(current_notes)
                updated_notes = ""

                for attempt in range(MAX_SESSION_NOTE_REPAIR_ATTEMPTS + 1):
                    updated_note_chunks: list[str] = []
                    final_note_content: Optional[str] = None

                    async for event in engine.run(user_prompt, max_turns=3):
                        event_type = event.get('type')
                        if event_type == 'error':
                            logger.error(
                                '[session_persistence] Extraction error: '
                                + str(event.get('content'))
                            )
                            return
                        elif event_type == 'assistant_delta':
                            updated_note_chunks.append(event.get('content') or '')
                        elif event_type == 'final_answer':
                            final_note_content = event.get('content') or ''
                        elif event_type == 'partial':
                            updated_note_chunks.append(event.get('content') or '')
                        elif event_type == 'done':
                            content = event.get('content') or ''
                            if content:
                                final_note_content = content
                            break

                    candidate_notes = final_note_content or ''.join(
                        chunk for chunk in updated_note_chunks if chunk
                    )
                    if not candidate_notes:
                        validation_error = "empty model output"
                    else:
                        candidate_notes = self._clean_generated_notes(candidate_notes)
                        is_valid, validation_error = self._validate_session_notes(
                            candidate_notes
                        )
                        if is_valid:
                            updated_notes = candidate_notes
                            break

                    if attempt >= MAX_SESSION_NOTE_REPAIR_ATTEMPTS:
                        logger.error(
                            "[session_persistence] Extraction error: "
                            "generated notes did not preserve required sections: "
                            + validation_error
                        )
                        return

                    logger.debug(
                        "[session_persistence] Extraction output invalid; "
                        "retrying (%s/%s): %s",
                        attempt + 1,
                        MAX_SESSION_NOTE_REPAIR_ATTEMPTS,
                        validation_error,
                    )
                    user_prompt = self._build_repair_prompt(validation_error)

                if (
                    expected_generation is not None
                    and expected_generation != self._conversation_generation
                ):
                    return

                with open(notes_path, "w", encoding="utf-8") as f:
                    f.write(updated_notes)
                os.chmod(notes_path, 0o600)

                # Record extraction state
                current_token_count = self._estimate_token_count(messages)
                self._tokens_at_last_extraction = current_token_count

                # Update last_summarized_message_id if safe
                if not self._has_tool_calls_in_last_assistant_turn(messages):
                    if messages:
                        last_msg = messages[-1]
                        if hasattr(last_msg, "uuid"):
                            self._last_summarized_message_id = last_msg.uuid

                logger.info("[session_persistence] Extraction completed successfully")

            except Exception as e:
                logger.error(f"[session_persistence] Extraction failed: {e}")

            finally:
                self._extraction_started_at = None

    # ────────────────────────────────────────────────────────────
    # Extraction wait — maps to waitForSessionMemoryExtraction()
    # ────────────────────────────────────────────────────────────

    async def wait_for_extraction(self) -> None:
        """Wait for any in-progress extraction to complete (with timeout).

        Returns immediately if no extraction is running or if extraction is stale (>1min).
        """
        start = time.time()
        while self._extraction_started_at is not None:
            age = time.time() - self._extraction_started_at
            if age > EXTRACTION_STALE_THRESHOLD_S:
                # Stale extraction — don't wait
                return

            if time.time() - start > EXTRACTION_WAIT_TIMEOUT_S:
                # Timeout
                return

            await asyncio.sleep(1.0)

    # ────────────────────────────────────────────────────────────
    # Hook integration — called by Engine via POST_SAMPLING hook
    # ────────────────────────────────────────────────────────────

    async def maybe_extract(
        self,
        messages: list,
        app_config: "Config",
    ) -> None:
        """Check thresholds and run extraction if needed.
        Called by the POST_SAMPLING hook (fire-and-forget).
        """
        generation = self._conversation_generation
        if not self.should_extract(messages):
            return
        if generation != self._conversation_generation:
            return

        await self.extract(
            messages,
            app_config,
            expected_generation=generation,
        )

    # ────────────────────────────────────────────────────────────
    # Reset — for testing
    # ────────────────────────────────────────────────────────────

    def reset(self) -> None:
        """Reset state and start a new conversation notes file."""
        self._conversation_generation += 1
        self._initialized = False
        self._tokens_at_last_extraction = 0
        self._last_extraction_message_uuid = None
        self._last_summarized_message_id = None
        self._extraction_started_at = None
        self._start_new_session_file()


# ────────────────────────────────────────────────────────────────
# Hook factory — create HookCallback for Engine registration
# ────────────────────────────────────────────────────────────────

def create_session_persistence_hook(
    session_persistence: SessionPersistence,
    app_config: "Config",
):
    """Create a fire-and-forget hook callback for session persistence extraction.
    创建会话持久化提取的后台钩子回调。

    Registered as POST_SAMPLING event hook with fire_and_forget=True.
    """
    from cc_mini_agent.core.hooks import HookContext, HookResult

    async def _session_persistence_hook(ctx: HookContext) -> Optional[HookResult]:
        await session_persistence.maybe_extract(ctx.messages, app_config)
        return None

    _session_persistence_hook.__name__ = "session_persistence"
    return _session_persistence_hook
