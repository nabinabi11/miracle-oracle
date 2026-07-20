#!/usr/bin/env python3
"""Shared utilities for the Oracle agent scripts."""

import asyncio
import base64
import glob as _glob
import json
import os
import re
import struct
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

ORACLE_HOME = Path(os.environ.get("ORACLE_HOME", str(Path.home() / ".oracle")))
PERSONAL_DIR = ORACLE_HOME  # back-compat alias
CLAUDE_MD = PERSONAL_DIR / "CLAUDE.md"
DOTENV = Path(os.environ.get("ORACLE_DOTENV", str(ORACLE_HOME / ".env")))
SERVICE_FILE = ORACLE_HOME / "oracle.service"
MEMORY_MD = (
    Path.home()
    / ".claude"
    / "projects"
    / "-home-user-projects-personal"
    / "memory"
    / "MEMORY.md"
)

MSK = timezone(timedelta(hours=3))
DAYS_RU = [
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday",
]

# Paths to skip during audit (not relevant for content analysis)
SKIP_PATHS = {"photos/", "photos/index.md", "inbox/", "scripts/last-reminder.md"}


def load_env() -> dict[str, str]:
    env = {}
    if DOTENV.exists():
        for line in DOTENV.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    if SERVICE_FILE.exists():
        for line in SERVICE_FILE.read_text().splitlines():
            if "PROXY=" in line and line.strip().startswith("Environment="):
                kv = line.split("Environment=", 1)[1]
                k, v = kv.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def setup_proxy(env: dict[str, str]):
    for k in ("HTTPS_PROXY", "HTTP_PROXY"):
        if k in env and k not in os.environ:
            os.environ[k] = env[k]


def now_msk() -> datetime:
    return datetime.now(MSK)


def datetime_context() -> str:
    now = now_msk()
    return f"Current datetime: {now.strftime('%Y-%m-%d %H:%M')} MSK, {DAYS_RU[now.weekday()]}"


def log_msg(log_file: Path, msg: str):
    with open(log_file, "a") as f:
        f.write(f"{datetime.now()}: {msg}\n")


MAX_ARG_LEN = 100_000  # Above this, pass prompt via stdin instead of CLI arg

# Empty usage dict for error/timeout cases
_EMPTY_USAGE = {
    "input_tokens": 0, "output_tokens": 0,
    "cache_read_tokens": 0, "cache_creation_tokens": 0,
    "cost_usd": 0.0, "num_turns": 0, "duration_ms": 0,
}


def call_claude(
    prompt: str,
    *,
    model: str | None = None,
    max_turns: int = 10,
    timeout: int = 120,
    cwd: Path = PERSONAL_DIR,
    log_file: Path | None = None,
    return_usage: bool = False,
) -> str | dict | None:
    """Call Claude CLI.

    If return_usage=False (default): returns text or None.
    If return_usage=True: returns {"text": ..., "input_tokens": ..., ...} or None.
    """
    output_format = "json" if return_usage else "text"
    try:
        base_cmd = [
            "claude", "-p",
            "--output-format", output_format,
            "--dangerously-skip-permissions",
            "--max-turns", str(max_turns),
        ]
        if model:
            base_cmd.extend(["--model", model])
        result = subprocess.run(
            base_cmd, input=prompt,
            capture_output=True, text=True, timeout=timeout,
            cwd=str(cwd),
        )
        stderr_text = result.stderr.strip() if result.stderr else ""
        output = result.stdout.strip()

        if log_file:
            stderr_summary = stderr_text[-500:] if stderr_text else "(empty)"
            log_msg(
                log_file,
                f"claude rc={result.returncode} "
                f"stdout={len(output)}ch "
                f"stderr={len(stderr_text)}ch: {stderr_summary}",
            )

        if result.returncode != 0:
            return None

        if not output:
            return None

        if not return_usage:
            return output

        # Parse JSON for usage data
        try:
            data = json.loads(output)
        except json.JSONDecodeError:
            if log_file:
                log_msg(log_file, f"claude: failed to parse JSON output")
            return {"text": output, **_EMPTY_USAGE}

        usage = data.get("usage", {})
        return {
            "text": data.get("result", ""),
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cache_read_tokens": usage.get("cache_read_input_tokens", 0),
            "cache_creation_tokens": usage.get("cache_creation_input_tokens", 0),
            "cost_usd": data.get("total_cost_usd", 0.0),
            "num_turns": data.get("num_turns", 0),
            "duration_ms": data.get("duration_ms", 0),
        }

    except subprocess.TimeoutExpired:
        if log_file:
            log_msg(log_file, f"claude timed out after {timeout}s")
        return None
    except Exception as e:
        if log_file:
            log_msg(log_file, f"claude exception: {e}")
        return None


TG_MSG_LIMIT = 4096

# Valid Telegram HTML tags for sanitization
_TG_TAG_NAMES = r"b|strong|i|em|u|ins|s|strike|del|code|pre|a|blockquote|tg-spoiler"
_SAFE_OPEN_TAG = re.compile(rf"<(?=/?(?:{_TG_TAG_NAMES})[\s>/])", re.IGNORECASE)


def _sanitize_tg_html(text: str) -> str:
    """Escape < and & that are NOT part of valid Telegram HTML tags/entities."""
    # Escape & not part of valid HTML entities
    text = re.sub(r"&(?!amp;|lt;|gt;|quot;|#\d+;)", "&amp;", text)
    # Escape < not part of valid TG HTML tags (open or close)
    # Strategy: replace ALL < with &lt;, then restore valid tags
    parts = []
    last = 0
    for m in re.finditer(r"<", text):
        pos = m.start()
        # Check if this < starts a valid TG tag
        rest = text[pos:]
        if re.match(rf"</?(?:{_TG_TAG_NAMES})[\s>/]", rest, re.IGNORECASE):
            parts.append(text[last:pos + 1])  # keep the <
        else:
            parts.append(text[last:pos] + "&lt;")
        last = pos + 1
    parts.append(text[last:])
    return "".join(parts)


def _split_text(text: str, limit: int = TG_MSG_LIMIT) -> list[str]:
    """Split text into chunks respecting TG limit, breaking on paragraph boundaries.

    After splitting, repairs HTML tags: closes unclosed tags at the end of each
    chunk and reopens them at the start of the next chunk.
    """
    if len(text) <= limit:
        return [text]

    chunks = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        # Try to split on double newline
        cut = remaining[:limit].rfind("\n\n")
        if cut < limit // 3:
            # No good paragraph break — try single newline
            cut = remaining[:limit].rfind("\n")
        if cut < limit // 3:
            # No good line break — hard cut
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")

    return _repair_html_chunks(chunks)


# Tags supported by Telegram's HTML parse mode
_TG_OPEN_RE = re.compile(r"<(b|strong|i|em|u|ins|s|strike|del|code|pre|a|blockquote|tg-spoiler)(?:\s[^>]*)?>", re.IGNORECASE)
_TG_CLOSE_RE = re.compile(r"</(b|strong|i|em|u|ins|s|strike|del|code|pre|a|blockquote|tg-spoiler)>", re.IGNORECASE)

# Map aliases to canonical tag names for matching
_TAG_CANONICAL = {
    "strong": "b", "em": "i", "ins": "u", "strike": "s", "del": "s",
}


def _repair_html_chunks(chunks: list[str]) -> list[str]:
    """Close unclosed HTML tags at chunk end, reopen at next chunk start."""
    if len(chunks) <= 1:
        return chunks

    result = []
    carry_tags: list[str] = []  # full opening tags to prepend to next chunk

    for idx, chunk in enumerate(chunks):
        if carry_tags:
            chunk = "".join(carry_tags) + chunk
            carry_tags = []

        # Track open tags as a stack: (canonical_name, full_open_tag)
        stack: list[tuple[str, str]] = []
        for m in _TG_OPEN_RE.finditer(chunk):
            tag = m.group(1).lower()
            canon = _TAG_CANONICAL.get(tag, tag)
            stack.append((canon, m.group(0)))

        for m in _TG_CLOSE_RE.finditer(chunk):
            tag = m.group(1).lower()
            canon = _TAG_CANONICAL.get(tag, tag)
            # Pop the last matching open tag
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == canon:
                    stack.pop(i)
                    break

        # stack now contains unclosed tags
        if stack and idx < len(chunks) - 1:
            # Close tags in reverse order at end of chunk
            closing = "".join(f"</{name}>" for name, _ in reversed(stack))
            chunk = chunk + closing
            # Carry opening tags to next chunk
            carry_tags = [full_tag for _, full_tag in stack]

        result.append(chunk)

    return result


async def _send_one(
    session: aiohttp.ClientSession,
    url: str,
    chat_id: str,
    text: str,
) -> bool:
    """Send a single message chunk, fallback to plain text on HTML parse error."""
    try:
        async with session.post(url, data={
            "chat_id": chat_id, "text": text, "parse_mode": "HTML"
        }) as resp:
            result = await resp.json()
            if result.get("ok"):
                return True
        # HTML parse failed — retry without parse_mode
        async with session.post(url, data={
            "chat_id": chat_id, "text": text
        }) as resp2:
            return (await resp2.json()).get("ok", False)
    except Exception:
        return False


async def send_text(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    retries: int = 3,
    delays: tuple[int, ...] = (10, 30, 60),
) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    timeout = aiohttp.ClientTimeout(total=30)
    text = _sanitize_tg_html(text)
    chunks = _split_text(text)

    for attempt in range(retries):
        try:
            all_ok = True
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                for chunk in chunks:
                    ok = await _send_one(session, url, chat_id, chunk)
                    if not ok:
                        all_ok = False
                        break
                    if len(chunks) > 1:
                        await asyncio.sleep(0.5)
            if all_ok:
                return True
        except Exception:
            pass

        if attempt < retries - 1:
            delay = delays[min(attempt, len(delays) - 1)]
            await asyncio.sleep(delay)

    return False


# ---------------------------------------------------------------------------
# Gemini API — text generation + TTS
# ---------------------------------------------------------------------------

GEMINI_TTS_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-preview-tts:generateContent"

TTS_PROFILE = (
    "# AUDIO PROFILE: Confident personal assistant\n"
    "## Style: Confident, sharp male voice — serious but with drive and energy\n"
    "## Language: Russian\n"
    "## Pace: Steady and purposeful — not rushed, not slow. Accelerate slightly on key points.\n"
    "## Notes: You are a sharp, competent assistant. Think ex-military turned business partner. "
    "You speak with authority and confidence. No sweetness, no fake cheerfulness. "
    "Your energy comes from COMPETENCE and CLARITY, not from excitement. "
    "You lay out the plan like a man who knows what needs to be done. "
    "Tone: firm, grounded, direct. A bit of dry humor is okay. "
    "Think news anchor meets personal coach — engaging but never silly. "
    "Natural Russian speech, no theatrical intonation.\n\n"
)


async def call_gemini(
    prompt: str,
    api_key: str,
    *,
    model: str = "gemini-2.5-flash",
    timeout: int = 60,
    log_file: Path | None = None,
) -> str | None:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url, json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout),
                proxy=proxy,
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    if log_file:
                        log_msg(log_file, f"gemini error {resp.status}: {body[:300]}")
                    return None
                data = await resp.json()

        candidates = data.get("candidates", [])
        if not candidates:
            if log_file:
                log_msg(log_file, "gemini: no candidates")
            return None

        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts)
        return text.strip() if text.strip() else None
    except Exception as e:
        if log_file:
            log_msg(log_file, f"gemini exception: {e}")
        return None


def pcm_to_wav(pcm_data: bytes, channels=1, rate=24000, sample_width=2) -> bytes:
    data_size = len(pcm_data)
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + data_size, b'WAVE', b'fmt ', 16, 1,
        channels, rate, rate * channels * sample_width,
        channels * sample_width, sample_width * 8, b'data', data_size,
    )
    return header + pcm_data


async def wav_to_ogg(wav_data: bytes, *, log_file: Path | None = None) -> bytes | None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-f", "wav", "-i", "pipe:0",
        "-c:a", "libopus", "-b:a", "48k", "-f", "ogg", "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(input=wav_data), timeout=30)
    if proc.returncode != 0:
        if log_file:
            log_msg(log_file, f"ffmpeg error: {stderr.decode()[:200]}")
        return None
    return stdout


async def gemini_tts(text: str, api_key: str, *, log_file: Path | None = None) -> bytes | None:
    prompt = f"{TTS_PROFILE}Say the following:\n\n{text}"

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "response_modalities": ["AUDIO"],
            "speech_config": {
                "voice_config": {
                    "prebuilt_voice_config": {"voice_name": "Sadachbia"}
                }
            }
        }
    }

    url = f"{GEMINI_TTS_URL}?key={api_key}"
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=60), proxy=proxy) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    if log_file:
                        log_msg(log_file, f"TTS error {resp.status}: {body[:300]}")
                    return None
                data = await resp.json()

        candidates = data.get("candidates", [])
        if not candidates:
            if log_file:
                log_msg(log_file, "TTS: no candidates")
            return None

        parts = candidates[0].get("content", {}).get("parts", [])
        for part in parts:
            inline_data = part.get("inlineData") or part.get("inline_data")
            if inline_data and inline_data.get("data"):
                pcm_data = base64.b64decode(inline_data["data"])
                wav_data = pcm_to_wav(pcm_data)
                return await wav_to_ogg(wav_data, log_file=log_file)

        if log_file:
            log_msg(log_file, "TTS: no audio in response")
        return None
    except Exception as e:
        if log_file:
            log_msg(log_file, f"TTS exception: {e}")
        return None


async def send_voice(bot_token: str, chat_id: str, ogg_data: bytes, *, filename: str = "voice.ogg") -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/sendVoice"
    from aiohttp import FormData
    form = FormData()
    form.add_field("chat_id", chat_id)
    form.add_field("voice", ogg_data, filename=filename, content_type="audio/ogg")
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")

    async with aiohttp.ClientSession() as session:
        async with session.post(url, data=form, proxy=proxy, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            result = await resp.json()
            return result.get("ok", False)


# ---------------------------------------------------------------------------
# Dynamic file discovery — parses CLAUDE.md structure table
# ---------------------------------------------------------------------------

def discover_files() -> dict[str, list[Path]]:
    """Parse CLAUDE.md structure table, return categorized file paths."""
    if not CLAUDE_MD.exists():
        return {}

    text = CLAUDE_MD.read_text(encoding="utf-8")

    # Find the structure table (lines starting with | `path` |)
    pattern = re.compile(r"^\|\s*`([^`]+)`\s*\|", re.MULTILINE)
    raw_paths = pattern.findall(text)

    now = now_msk()
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    current_month = now.strftime("%Y-%m")

    result: dict[str, list[Path]] = {}

    for raw in raw_paths:
        # Skip non-relevant paths
        if raw in SKIP_PATHS or raw.rstrip("/") + "/" in SKIP_PATHS:
            continue

        # Determine category from first path segment
        category = raw.split("/")[0] if "/" in raw else "root"

        if category not in result:
            result[category] = []

        if "YYYY-MM-DD" in raw:
            # Date-templated logs — today and yesterday
            for date_str in (today, yesterday):
                p = PERSONAL_DIR / raw.replace("YYYY-MM-DD", date_str)
                if p.exists():
                    result[category].append(p)
        elif "YYYY-MM" in raw:
            # Month-templated journal
            p = PERSONAL_DIR / raw.replace("YYYY-MM", current_month)
            if p.exists():
                result[category].append(p)
        elif "*" in raw:
            # Glob pattern
            matched = sorted(_glob.glob(str(PERSONAL_DIR / raw)))
            result[category].extend(Path(m) for m in matched if Path(m).is_file())
        else:
            p = PERSONAL_DIR / raw
            if p.exists() and p.is_file():
                result[category].append(p)

    # Always include MEMORY.md
    if MEMORY_MD.exists():
        result.setdefault("memory", []).append(MEMORY_MD)

    return result


def pre_read_files(file_map: dict[str, list[Path]], *, skip_logs: bool = False) -> str:
    """Read all files, return formatted content for prompt injection."""
    parts = []
    for category, paths in sorted(file_map.items()):
        if skip_logs and category == "logs":
            continue
        for p in paths:
            try:
                content = p.read_text(encoding="utf-8").strip()
                if content:
                    rel = p.relative_to(PERSONAL_DIR) if str(p).startswith(str(PERSONAL_DIR)) else p
                    parts.append(f'<file path="{rel}">\n{content}\n</file>')
            except Exception:
                continue
    return "\n\n".join(parts)


def extract_log_digest(file_map: dict[str, list[Path]], claude_lines: int = 3) -> str:
    """Extract user messages + Claude summary (first N lines) from log files."""
    log_paths = file_map.get("logs", [])
    if not log_paths:
        return ""

    digest_parts = []
    for p in sorted(log_paths):
        out = []
        try:
            raw_lines = p.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue

        in_claude = False
        claude_count = 0

        for line in raw_lines:
            if line.startswith("# ") or line.startswith("## "):
                out.append(line)
                in_claude = False
            elif line.startswith("**User:**"):
                out.append(line)
                in_claude = False
            elif line.startswith("**Claude:**"):
                out.append(line)
                in_claude = True
                claude_count = 1
            elif in_claude:
                if line.strip() == "---":
                    out.append(line)
                    in_claude = False
                elif claude_count < claude_lines:
                    out.append(line)
                    claude_count += 1
                elif claude_count == claude_lines:
                    out.append("  [...]")
                    claude_count += 1

        if out:
            digest_parts.append("\n".join(out))

    return "\n\n".join(digest_parts)
