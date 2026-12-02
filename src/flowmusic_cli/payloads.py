"""Pure request/recipe builders, dataclasses, and response extractors for Flow Music."""

from __future__ import annotations

import base64
import binascii
import mimetypes
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from flowmusic_cli.errors import ApiError, InputError
from flowmusic_cli.sse import SseEvent

LYRIA_4_MODEL = "Lyria 4"
DEFAULT_FALLBACK_MODEL = "Lyria 3.5"
LYRICS_NAMESPACE = uuid.UUID("b8f9e3a1-7c2d-4f5e-9a8b-1c3d5e7f9a2b")
DEFAULT_UPLOAD_MAX_BYTES = 0x2800000  # 40 MiB (matches app.js Module 18157)
DEFAULT_UPLOAD_MAX_DURATION_S = 240.0

_AUDIO_MIME_BY_EXT: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".wave": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".flac": "audio/flac",
    ".opus": "audio/opus",
    ".webm": "audio/webm",
    ".aif": "audio/aiff",
    ".aiff": "audio/aiff",
}

EditKind = Literal["cover", "extend", "replace"]
_SAFE_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def validate_resource_id(value: str, label: str = "id") -> str:
    """Validate an API resource ID (`clip_id`, `playlist_id`, `conversation_id`) as a safe path segment."""
    cleaned = value.strip()
    if not cleaned:
        raise InputError(f"{label} cannot be empty.")
    if not _SAFE_RESOURCE_ID_RE.fullmatch(cleaned):
        raise InputError(f"Unsafe {label} {value!r}; expected only letters, digits, '-' or '_'.")
    return cleaned


@dataclass(frozen=True, slots=True)
class SongPlanResult:
    """Output of `lyria__write_song_plan`."""

    conversation_id: str | None
    song_plan_id: str
    raw_content: dict[str, Any]


@dataclass(frozen=True, slots=True)
class GenerateResult:
    """Output of `generate_song`, `chat_generate`, or `edit_song`."""

    conversation_id: str | None
    song_plan_id: str | None
    clip_ids: tuple[str, ...]
    title: str | None
    assistant_text: str
    clips: tuple[dict[str, Any], ...]
    recipe_id: str | None = None


@dataclass(frozen=True, slots=True)
class StemsResult:
    """Output of `split_stems`."""

    clip_id: str
    mode: Literal["download", "clips"]
    stems: dict[str, dict[str, Any]]
    stem_clip_ids: tuple[str, ...] = ()
    conversation_id: str | None = None
    out_dir: str | None = None


@dataclass(frozen=True, slots=True)
class UploadAudioResult:
    """Output of `upload_audio`."""

    clip_id: str
    operation_id: str
    url: str | None
    filename: str
    decision: str
    vocals_removed: bool
    check: dict[str, Any]


def _format_length_mmss(length_s: int) -> str:
    return f"{length_s // 60}:{length_s % 60:02d}"


def build_create_song_args(
    prompt: str,
    *,
    lyrics: str | None = None,
    instrumental: bool = False,
    title: str | None = None,
    bpm: int | None = None,
    length_s: int | None = None,
    seed: int | None = None,
    image_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Build `audio__create_song` args and `client_context.lyrics_id_map` for Lyria 3.x."""
    sound_prompt = prompt.strip()
    if bpm:
        sound_prompt = f"{sound_prompt}, {bpm} bpm" if sound_prompt else f"{bpm} bpm"

    lyrics_text = ""
    if instrumental:
        lyrics_text = f"[Instrumental]\n[End - {_format_length_mmss(length_s)}]" if length_s else ""
    elif lyrics and lyrics.strip():
        lyrics_text = lyrics.strip()
        if length_s:
            lyrics_text = f"{lyrics_text}\n[End - {_format_length_mmss(length_s)}]"
    elif length_s:
        lyrics_text = f"[End - {_format_length_mmss(length_s)}]"

    lyrics_id = str(uuid.uuid5(LYRICS_NAMESPACE, lyrics_text)) if lyrics_text else ""
    lyrics_id_map = {lyrics_id: lyrics_text} if lyrics_id else {}
    args: dict[str, Any] = {
        "sound_prompt": sound_prompt,
        "lyrics_id": lyrics_id,
        "title": title.strip() if title and title.strip() else "Untitled",
        "seed": seed,
        "image_id": image_id,
    }
    return args, lyrics_id_map


def is_clip_ready(clip: dict[str, Any]) -> bool:
    """Return True when a clip has finished audio rendering."""
    dur = clip.get("duration")
    dur_done = isinstance(dur, dict) and dur.get("status") == "completed"
    has_audio = bool(clip.get("audio_url") or clip.get("wav_url"))
    return dur_done and has_audio


def extract_clip_duration_s(clip: dict[str, Any]) -> float | None:
    """Parse duration seconds from either Flow Music's `{status, value}` dict or bare number."""
    for key in ("duration", "duration_s"):
        val = clip.get(key)
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, dict):
            raw = val.get("value")
            if isinstance(raw, (int, float)):
                return float(raw)
            if isinstance(raw, str):
                try:
                    return float(raw)
                except ValueError:
                    pass
    return None


def build_song_plan_args(
    prompt: str,
    *,
    lyrics: str | None = None,
    instrumental: bool = False,
    title: str | None = None,
    bpm: int | None = None,
    length_s: int | None = None,
) -> dict[str, Any]:
    """Mirror Flow Music's `lyriaAgentGenerationFromCompose` (`writeSongPlanArgs`)."""
    has_lyrics = (not instrumental) and bool(lyrics and lyrics.strip())
    intent_parts = [
        prompt.strip(),
        f"{bpm} bpm" if bpm else "",
        f"length {_format_length_mmss(length_s)}" if length_s else "",
        "instrumental, no vocals" if instrumental else "",
    ]
    user_intent = ", ".join(p for p in intent_parts if p) or (
        "A song with these lyrics" if has_lyrics else "A new song"
    )
    args: dict[str, Any] = {
        "user_intent": user_intent,
        "reference_clip_ids": [],
        "region_edits": [],
    }
    if has_lyrics and lyrics is not None:
        args["lyrics"] = lyrics
    if title and title.strip():
        args["title"] = title.strip()
    return args


def _base_recipe(
    clip_id: str,
    processing_node: dict[str, Any],
    *,
    title: str | None,
    instruction: str | None,
    generate_image: bool,
) -> dict[str, Any]:
    resolved_title = title.strip() if title and title.strip() else "Untitled"
    cleaned_instruction = instruction.strip() if instruction and instruction.strip() else None
    return {
        "nodes": [
            {"node_type": "Input", "clip_id": clip_id, "input_ids": [], "output_ids": ["input"]},
            processing_node,
            {
                "node_type": "Output",
                "input_ids": ["processing"],
                "output_ids": ["output"],
                "title": resolved_title,
                "generate_image": generate_image,
            },
        ],
        "instruction": cleaned_instruction,
    }


def build_cover_recipe(
    clip_id: str,
    *,
    instruction: str | None = None,
    title: str | None = None,
    strength: float = 0.5,
    seed: int | None = None,
    generate_image: bool = True,
) -> dict[str, Any]:
    """Build a Flow Music CoverSong recipe graph (`POST /recipes/create`)."""
    if not 0.0 <= strength <= 1.0:
        raise InputError(f"Cover strength must be between 0.0 and 1.0 (got {strength}).")
    proc = {
        "node_type": "CoverSong",
        "input_ids": ["input"],
        "output_ids": ["processing"],
        "instruction": instruction.strip() if instruction else "",
        "strength": float(strength),
        "seed": seed,
    }
    return _base_recipe(clip_id, proc, title=title, instruction=instruction, generate_image=generate_image)


def build_extend_recipe(
    clip_id: str,
    *,
    extend_s: float,
    extend_from_s: float | None = None,
    instruction: str | None = None,
    title: str | None = None,
    seed: int | None = None,
    generate_image: bool = True,
) -> dict[str, Any]:
    """Build a Flow Music ExtendSection recipe graph (`POST /recipes/create`)."""
    if extend_s <= 0:
        raise InputError(f"extend_s must be positive (got {extend_s}).")
    if extend_from_s is not None and extend_from_s < 0:
        raise InputError(f"extend_from_s cannot be negative (got {extend_from_s}).")
    proc = {
        "node_type": "ExtendSection",
        "input_ids": ["input"],
        "output_ids": ["processing"],
        "instruction": instruction.strip() if instruction else "",
        "extend_s": float(extend_s),
        "extend_from_s": float(extend_from_s) if extend_from_s is not None else None,
        "seed": seed,
    }
    return _base_recipe(clip_id, proc, title=title, instruction=instruction, generate_image=generate_image)


def parse_replace_mask(spec: str) -> dict[str, float]:
    """Parse `start:end` or `start-end` seconds string into `{"start_s", "end_s"}`."""
    cleaned = spec.strip()
    sep = ":" if ":" in cleaned else "-"
    if sep not in cleaned:
        raise InputError(f"Invalid region {spec!r}; expected 'start:end' in seconds (e.g. '12.5:28.0').")
    raw_start, _, raw_end = cleaned.partition(sep)
    try:
        start_s = float(raw_start.strip())
        end_s = float(raw_end.strip())
    except ValueError as exc:
        raise InputError(f"Invalid region numbers in {spec!r}: {exc}") from exc
    if start_s < 0 or end_s <= start_s:
        raise InputError(f"Region must satisfy 0 <= start < end (got {start_s}..{end_s}).")
    return {"start_s": start_s, "end_s": end_s}


def build_replace_recipe(
    clip_id: str,
    *,
    masks: list[dict[str, float]],
    instruction: str | None = None,
    title: str | None = None,
    seed: int | None = None,
    generate_image: bool = True,
) -> dict[str, Any]:
    """Build a Flow Music ReplaceSection recipe graph (`POST /recipes/create`)."""
    if not masks:
        raise InputError("Replace requires at least one time region mask ({start_s, end_s}).")
    normalized: list[dict[str, float]] = []
    for mask in masks:
        start_s = float(mask["start_s"])
        end_s = float(mask["end_s"])
        if start_s < 0 or end_s <= start_s:
            raise InputError(f"Mask must satisfy 0 <= start_s < end_s (got {mask}).")
        normalized.append({"start_s": start_s, "end_s": end_s})
    proc = {
        "node_type": "ReplaceSection",
        "input_ids": ["input"],
        "output_ids": ["processing"],
        "instruction": instruction.strip() if instruction else "",
        "masks": normalized,
        "seed": seed,
    }
    return _base_recipe(clip_id, proc, title=title, instruction=instruction, generate_image=generate_image)


def build_lyria4_edit_plan(
    clip_id: str,
    *,
    kind: EditKind,
    instruction: str | None = None,
    title: str | None = None,
    strength: float = 0.5,
    extend_s: float | None = None,
    extend_from_s: float | None = None,
    clip_duration_s: float | None = None,
    masks: list[dict[str, float]] | None = None,
    seed: int | None = None,
) -> tuple[dict[str, Any], float]:
    """Build `lyria__write_song_plan` args and `prompt_strength` for Lyria 4 edits."""
    defaults = {"cover": "Cover song", "extend": "Extend audio", "replace": "Replace section"}
    cleaned_instruction = instruction.strip() if instruction and instruction.strip() else None

    if kind == "cover":
        if not 0.0 <= strength <= 1.0:
            raise InputError(f"Cover strength must be between 0.0 and 1.0 (got {strength}).")
        region_edits: list[dict[str, float]] = []
        prompt_strength = max(float(strength), 0.01)
    elif kind == "extend":
        if extend_s is None or extend_s <= 0:
            raise InputError("extend_s must be positive for extend.")
        start_s = extend_from_s
        if start_s is None:
            if clip_duration_s is None:
                raise ApiError("Cannot extend without clip duration or explicit --from seconds.", route="/clips")
            start_s = max(0.0, clip_duration_s - 2.0)
        region_edits = [{"start_s": float(start_s), "end_s": float(start_s) + float(extend_s)}]
        prompt_strength = 1.0
    else:
        if not masks:
            raise InputError("Replace requires at least one mask region.")
        region_edits = [{"start_s": float(m["start_s"]), "end_s": float(m["end_s"])} for m in masks]
        prompt_strength = 1.0

    plan_args: dict[str, Any] = {
        "user_intent": cleaned_instruction or defaults[kind],
        "reference_clip_ids": [clip_id],
        "region_edits": region_edits,
    }
    if title and title.strip():
        plan_args["title"] = title.strip()
    if seed is not None:
        plan_args["seed"] = seed
    return plan_args, prompt_strength


def extract_clip_ids_from_value(node: Any) -> list[str]:
    """Recursively collect generated clip IDs from tool-return or message payloads."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str) and len(val) >= 8 and val not in seen:
            seen.add(val)
            found.append(val)

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for key in ("clip_id", "result_clip_id", "primary_clip_id", "audio_clip_id"):
                if key in obj:
                    _add(obj[key])
            for key in ("clip_ids", "all_clip_ids", "generated_clip_ids"):
                vals = obj.get(key)
                if isinstance(vals, list):
                    for item in vals:
                        _add(item)
            for list_key in ("clip_outputs", "clips"):
                items = obj.get(list_key)
                if isinstance(items, list):
                    for entry in items:
                        if isinstance(entry, dict):
                            for id_key in ("clip_id", "id"):
                                if id_key in entry:
                                    _add(entry[id_key])
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(node)
    return found


def extract_edit_clip_ids(tool_return: dict[str, Any] | None, events: list[SseEvent]) -> list[str]:
    """Extract output clip IDs from `audio__render_edit` or fallback SSE events."""
    clip_ids = extract_clip_ids_from_value(tool_return)
    if not clip_ids:
        for ev in events:
            if not ev.data:
                continue
            try:
                clip_ids.extend(extract_clip_ids_from_value(ev.json()))
            except ValueError:
                pass
    return list(dict.fromkeys(clip_ids))


_SAFE_STEM_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def decode_stems_map(payload: Any) -> dict[str, bytes]:
    """Decode `GET /stems/clip/{id}` base64 `.m4a` map into `{stem_name: raw_bytes}`."""
    if not isinstance(payload, dict) or not isinstance(payload.get("stems"), dict) or not payload["stems"]:
        raise ApiError("Stems response missing non-empty 'stems' dictionary.", route="/stems/clip")

    decoded: dict[str, bytes] = {}
    for name, b64_val in payload["stems"].items():
        if not isinstance(name, str) or not _SAFE_STEM_NAME_RE.match(name):
            raise ApiError(f"Unsafe or invalid stem name {name!r}.", route="/stems/clip")
        if not isinstance(b64_val, str) or not b64_val:
            raise ApiError(f"Invalid stem payload for key {name!r}.", route="/stems/clip")
        try:
            raw = base64.b64decode(b64_val, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ApiError(f"Stem {name!r} returned invalid base64: {exc}", route="/stems/clip") from exc
        if not raw:
            raise ApiError(f"Stem {name!r} decoded to 0 bytes.", route="/stems/clip")
        decoded[name] = raw
    return decoded


def extract_stem_clip_entries(tool_return: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Extract `(stem_type, clip_id)` pairs from `audio__split_stems` tool return."""
    content = tool_return.get("content") if isinstance(tool_return, dict) else None
    if not isinstance(content, dict) or not isinstance(content.get("stems"), list) or not content["stems"]:
        raise ApiError("audio__split_stems returned no stems list.", route="/producer/tool-call:audio__split_stems")
    entries: list[tuple[str, str]] = []
    for item in content["stems"]:
        if isinstance(item, dict) and isinstance(item.get("clip_id"), str):
            stem_type = str(item.get("stem_type") or "stem")
            if not _SAFE_STEM_NAME_RE.match(stem_type):
                raise ApiError(f"Unsafe stem_type {stem_type!r}.", route="/producer/tool-call:audio__split_stems")
            entries.append((stem_type, item["clip_id"]))
    if not entries:
        raise ApiError("audio__split_stems stems contained no clip_id entries.", route="/producer/tool-call:audio__split_stems")
    return entries


def infer_audio_mime_type(path: Path) -> str:
    """Determine MIME type for an audio file path, rejecting images/videos."""
    ext = path.suffix.lower()
    if ext in _AUDIO_MIME_BY_EXT:
        return _AUDIO_MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed:
        if guessed.startswith("image/") or guessed.startswith("video/"):
            raise InputError(f"Expected an audio file, got {guessed} ({path.name}).")
        if guessed.startswith("audio/"):
            return guessed
    raise InputError(
        f"Unsupported audio file extension {ext or '(none)'} for {path.name}; "
        f"supported: {', '.join(sorted(_AUDIO_MIME_BY_EXT))}."
    )
