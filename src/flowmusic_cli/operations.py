"""High-level song generation, chat, editing, stem separation, upload, and download workflows."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from flowmusic_cli.errors import ApiError, IndeterminateSubmitError, InputError
from flowmusic_cli.payloads import (
    DEFAULT_UPLOAD_MAX_BYTES,
    LYRIA_4_MODEL,
    EditKind,
    GenerateResult,
    StemsResult,
    UploadAudioResult,
    build_cover_recipe,
    build_create_song_args,
    build_extend_recipe,
    build_lyria4_edit_plan,
    build_replace_recipe,
    build_song_plan_args,
    decode_stems_map,
    extract_clip_duration_s,
    extract_clip_ids_from_value,
    extract_edit_clip_ids,
    extract_stem_clip_entries,
    infer_audio_mime_type,
    validate_resource_id,
)
from flowmusic_cli.sse import SseEvent
from flowmusic_cli.submit_policy import SubmitAttempt

_DOWNLOAD_RETRY_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError)


def _atomic_write_bytes(target: Path, data: bytes) -> int:
    """Write raw bytes atomically via a temporary sibling file and os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".fm-", suffix=".part", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return len(data)


class FlowMusicOperationsMixin:
    """Workflow methods mixed into FlowMusicClient."""

    async def _collect_clips_metadata(
        self, clip_ids: list[str], *, wait: bool, wait_timeout_s: float
    ) -> list[dict[str, Any]]:
        if not clip_ids:
            return []
        if wait:
            return await self.wait_for_clips(clip_ids, timeout_s=wait_timeout_s)
        try:
            fetched = await self.get_clips(clip_ids)
            clips_map = fetched.get("clips") if isinstance(fetched, dict) else None
            if isinstance(clips_map, dict):
                return [clips_map[cid] for cid in clip_ids if cid in clips_map]
            if isinstance(clips_map, list):
                return [c for c in clips_map if isinstance(c, dict)]
        except Exception:
            pass
        return []

    async def _lookup_clip_info(self, clip_id: str) -> tuple[str | None, float | None]:
        """Fetch existing clip's title and duration seconds best-effort."""
        try:
            fetched = await self.get_clips([clip_id])
        except Exception:
            return None, None
        clips_map = fetched.get("clips") if isinstance(fetched, dict) else None
        clip: dict[str, Any] | None = None
        if isinstance(clips_map, dict):
            val = clips_map.get(clip_id)
            if isinstance(val, dict):
                clip = val
        elif isinstance(clips_map, list):
            clip = next((c for c in clips_map if isinstance(c, dict) and c.get("id") == clip_id), None)
        if clip is None:
            return None, None
        raw_title = clip.get("title")
        title = str(raw_title).strip() if isinstance(raw_title, str) and raw_title.strip() else None
        return title, extract_clip_duration_s(clip)

    async def _generate_lyria4(
        self,
        plan_args: dict[str, Any],
        *,
        selected_model: str,
        prompt_strength: float,
        seed: int | None,
        instruction: str | None = None,
        image_id: str | None = None,
        conversation_id: str | None = None,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> tuple[str | None, str, str | None, dict[str, Any] | None, list[SseEvent]]:
        ctx = {"selected_model": selected_model, "client_platform": "web"}
        conv_id, plan_return, plan_events = await self._submit_tool_call(
            tool_name="lyria__write_song_plan",
            args=plan_args,
            conversation_id=conversation_id,
            client_context=ctx,
            on_event=on_event,
        )
        plan_content = plan_return.get("content") if isinstance(plan_return, dict) else None
        if not isinstance(plan_content, dict) or not plan_content.get("song_plan_id"):
            raise ApiError(
                "lyria__write_song_plan did not return a song_plan_id.",
                route="/producer/tool-call:lyria__write_song_plan",
                hint=f"Observed {len(plan_events)} SSE events.",
            )
        song_plan_id = str(plan_content["song_plan_id"])
        gen_args: dict[str, Any] = {
            "song_plan_id": song_plan_id,
            "prompt_strength": prompt_strength,
        }
        if seed is not None:
            gen_args["seed"] = seed
        if instruction:
            gen_args["instruction"] = instruction
        if image_id:
            gen_args["image_id"] = image_id
        conv_id, gen_return, gen_events = await self._submit_tool_call(
            tool_name="lyria__generate_song",
            args=gen_args,
            conversation_id=conv_id,
            client_context=ctx,
            on_event=on_event,
        )
        plan_title = plan_content.get("title")
        return conv_id, song_plan_id, str(plan_title) if plan_title else None, gen_return, gen_events

    async def generate_song(
        self,
        prompt: str,
        *,
        lyrics: str | None = None,
        instrumental: bool = False,
        title: str | None = None,
        bpm: int | None = None,
        length_s: int | None = None,
        seed: int | None = None,
        prompt_strength: float = 1.0,
        model_name: str | None = None,
        conversation_id: str | None = None,
        wait: bool = True,
        wait_timeout_s: float = 180.0,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> GenerateResult:
        """Generate a song using `audio__create_song` (Lyria 3.x) or 2-step Lyria 4 agent."""
        selected_model = await self._resolve_selected_model(model_name)
        song_plan_id: str | None = None
        fallback_title = title

        if selected_model == LYRIA_4_MODEL:
            plan_args = build_song_plan_args(
                prompt, lyrics=lyrics, instrumental=instrumental, title=title, bpm=bpm, length_s=length_s
            )
            conv_id, song_plan_id, plan_title, gen_return, gen_events = await self._generate_lyria4(
                plan_args,
                selected_model=selected_model,
                prompt_strength=prompt_strength,
                seed=seed,
                conversation_id=conversation_id,
                on_event=on_event,
            )
            fallback_title = plan_title or title
        else:
            create_args, lyrics_id_map = build_create_song_args(
                prompt, lyrics=lyrics, instrumental=instrumental, title=title, bpm=bpm, length_s=length_s, seed=seed
            )
            ctx = {
                "selected_model": selected_model,
                "lyrics_id_map": lyrics_id_map,
                "ghostwriter_version": "standard",
                "client_platform": "web",
            }
            conv_id, gen_return, gen_events = await self._submit_tool_call(
                tool_name="audio__create_song",
                args=create_args,
                conversation_id=conversation_id,
                client_context=ctx,
                on_event=on_event,
            )

        clip_ids = extract_edit_clip_ids(gen_return, gen_events)
        clips_meta = await self._collect_clips_metadata(clip_ids, wait=wait, wait_timeout_s=wait_timeout_s)
        content_title = (
            gen_return.get("content", {}).get("title")
            if isinstance(gen_return, dict) and isinstance(gen_return.get("content"), dict)
            else None
        )
        resolved_title = (
            (clips_meta[0].get("title") if clips_meta else None) or content_title or fallback_title
        )
        return GenerateResult(
            conversation_id=conv_id,
            song_plan_id=song_plan_id,
            clip_ids=tuple(clip_ids),
            title=str(resolved_title) if resolved_title else None,
            assistant_text="",
            clips=tuple(clips_meta),
        )

    async def chat_generate(
        self,
        message: str,
        *,
        conversation_id: str | None = None,
        model_name: str | None = None,
        mode: str | None = None,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> GenerateResult:
        """Send a conversational prompt to the Gemini Producer agent and stream its response."""
        session = await self.ensure_session()
        payload: dict[str, Any] = {
            "conversation_id": conversation_id,
            "parts": [{"content": message, "part_kind": "user-prompt"}],
            "client_context": {},
        }
        if model_name:
            payload["model_name"] = model_name
        if mode:
            payload["mode"] = mode

        url = f"{self.settings.api_base_url}/conversation"
        request = self.http.build_request(
            "POST",
            url,
            headers={**self._base_headers(session.access_token), "content-type": "application/json"},
            json=payload,
        )

        async with SubmitAttempt("POST /conversation") as attempt:
            resp = await attempt.send(self.http, request)
            body = resp.json()
            job_id = body.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise IndeterminateSubmitError("POST /conversation returned no job_id.", route="/conversation")
            events = await self._stream_job(job_id, tool_progress=True, on_event=on_event)

        resolved_conv_id = conversation_id
        title: str | None = None
        text_chunks: list[str] = []
        clip_ids: list[str] = []

        for ev in events:
            if not ev.data:
                continue
            try:
                data = ev.json()
            except ValueError:
                continue
            if ev.event == "error":
                raise ApiError(
                    f"Flow Music chat error: {data.get('message') if isinstance(data, dict) else ev.data}",
                    route="/conversation",
                    charged="maybe",
                    next_action="reconcile",
                )
            if ev.event == "conversation_id" and isinstance(data, dict) and data.get("id"):
                resolved_conv_id = str(data["id"])
            elif ev.event == "generated-title" and isinstance(data, dict) and data.get("title"):
                title = str(data["title"])
            elif ev.event == "part" and isinstance(data, dict):
                delta = data.get("delta") or data.get("part") or {}
                if isinstance(delta, dict) and delta.get("part_kind") == "text":
                    content = delta.get("content") or delta.get("content_delta")
                    if isinstance(content, str):
                        text_chunks.append(content)
                clip_ids.extend(extract_clip_ids_from_value(data))

        return GenerateResult(
            conversation_id=resolved_conv_id,
            song_plan_id=None,
            clip_ids=tuple(dict.fromkeys(clip_ids)),
            title=title,
            assistant_text="".join(text_chunks).strip(),
            clips=(),
        )

    async def split_stems(
        self,
        clip_id: str,
        *,
        out_dir: Path | None = None,
        create_clips: bool = False,
        model_name: str | None = None,
        conversation_id: str | None = None,
        wait: bool = True,
        wait_timeout_s: float = 180.0,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> StemsResult:
        """Separate stems via `GET /stems/clip/{id}` (.m4a files) or `audio__split_stems` (clips)."""
        clip_id = validate_resource_id(clip_id, "clip_id")
        if not create_clips and out_dir is None:
            raise InputError("out_dir is required when create_clips=False so decoded stems are saved locally.")

        if create_clips:
            selected_model = await self._resolve_selected_model(model_name)
            conv_id, tool_return, _ = await self._submit_tool_call(
                tool_name="audio__split_stems",
                args={"clip_id": clip_id},
                conversation_id=conversation_id,
                client_context={"selected_model": selected_model, "client_platform": "web"},
                on_event=on_event,
            )
            entries = extract_stem_clip_entries(tool_return)
            stem_clip_ids = [cid for _, cid in entries]
            if wait:
                await self.wait_for_clips(stem_clip_ids, timeout_s=wait_timeout_s)
            stems_summary: dict[str, dict[str, Any]] = {}
            for stem_type, stem_cid in entries:
                info: dict[str, Any] = {"clip_id": stem_cid}
                if out_dir is not None:
                    dl = await self.download_audio(stem_cid, out_dir / f"{stem_type}.m4a", audio_format="m4a")
                    info.update({"path": dl["path"], "bytes": dl["bytes"]})
                stems_summary[stem_type] = info
            return StemsResult(
                clip_id=clip_id,
                mode="clips",
                stems=stems_summary,
                stem_clip_ids=tuple(stem_clip_ids),
                conversation_id=conv_id,
                out_dir=str(out_dir.resolve()) if out_dir is not None else None,
            )

        timeout_s = max(self.settings.download_timeout_s, 180.0)
        payload = await self._request_json("GET", f"/stems/clip/{clip_id}", timeout_s=timeout_s)
        decoded = decode_stems_map(payload)
        stems_info: dict[str, dict[str, Any]] = {}
        for stem_name, raw_bytes in decoded.items():
            entry: dict[str, Any] = {"bytes": len(raw_bytes), "format": "m4a"}
            if out_dir is not None:
                target = out_dir / f"{stem_name}.m4a"
                _atomic_write_bytes(target, raw_bytes)
                entry["path"] = str(target.resolve())
            stems_info[stem_name] = entry
        return StemsResult(
            clip_id=clip_id,
            mode="download",
            stems=stems_info,
            out_dir=str(out_dir.resolve()) if out_dir is not None else None,
        )

    async def edit_song(
        self,
        clip_id: str,
        kind: EditKind,
        *,
        instruction: str | None = None,
        title: str | None = None,
        strength: float = 0.5,
        extend_s: float | None = None,
        extend_from_s: float | None = None,
        masks: list[dict[str, float]] | None = None,
        seed: int | None = None,
        generate_image: bool = True,
        image_id: str | None = None,
        model_name: str | None = None,
        conversation_id: str | None = None,
        wait: bool = True,
        wait_timeout_s: float = 180.0,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> GenerateResult:
        """Edit an existing clip (`cover`, `extend`, or `replace`) via recipes or Lyria 4."""
        clip_id = validate_resource_id(clip_id, "clip_id")

        selected_model = await self._resolve_selected_model(model_name)
        need_clip_lookup = (title is None or not title.strip()) or (
            selected_model == LYRIA_4_MODEL and kind == "extend" and extend_from_s is None
        )
        source_title, source_duration_s = await self._lookup_clip_info(clip_id) if need_clip_lookup else (None, None)
        resolved_title = (
            title.strip()
            if title and title.strip()
            else (source_title or f"Untitled {kind.title()}")
        )

        song_plan_id: str | None = None
        recipe_id: str | None = None
        if selected_model == LYRIA_4_MODEL:
            plan_args, prompt_strength = build_lyria4_edit_plan(
                clip_id,
                kind=kind,
                instruction=instruction,
                title=resolved_title,
                strength=strength,
                extend_s=extend_s,
                extend_from_s=extend_from_s,
                clip_duration_s=source_duration_s,
                masks=masks,
                seed=seed,
            )
            conv_id, song_plan_id, _, gen_return, gen_events = await self._generate_lyria4(
                plan_args,
                selected_model=selected_model,
                prompt_strength=prompt_strength,
                seed=seed,
                instruction=instruction.strip() if instruction and instruction.strip() else None,
                image_id=image_id,
                conversation_id=conversation_id,
                on_event=on_event,
            )
        else:
            if kind == "cover":
                recipe = build_cover_recipe(
                    clip_id,
                    instruction=instruction,
                    title=resolved_title,
                    strength=strength,
                    seed=seed,
                    generate_image=generate_image,
                )
            elif kind == "extend":
                if extend_s is None:
                    raise InputError("extend_s is required for extend.")
                recipe = build_extend_recipe(
                    clip_id,
                    extend_s=extend_s,
                    extend_from_s=extend_from_s,
                    instruction=instruction,
                    title=resolved_title,
                    seed=seed,
                    generate_image=generate_image,
                )
            else:
                recipe = build_replace_recipe(
                    clip_id,
                    masks=masks or [],
                    instruction=instruction,
                    title=resolved_title,
                    seed=seed,
                    generate_image=generate_image,
                )

            created = await self._request_json("POST", "/recipes/create", json_body={"recipe": recipe})
            raw_recipe_id = created.get("recipe_id") if isinstance(created, dict) else None
            if not isinstance(raw_recipe_id, str) or not raw_recipe_id:
                raise ApiError("POST /recipes/create did not return a recipe_id.", route="/recipes/create")
            recipe_id = raw_recipe_id
            conv_id, gen_return, gen_events = await self._submit_tool_call(
                tool_name="audio__render_edit",
                args={"recipe_id": recipe_id, "title": resolved_title, "image_id": image_id},
                conversation_id=conversation_id,
                client_context={"selected_model": selected_model, "client_platform": "web"},
                on_event=on_event,
            )

        clip_ids = extract_edit_clip_ids(gen_return, gen_events)
        clips_meta = await self._collect_clips_metadata(clip_ids, wait=wait, wait_timeout_s=wait_timeout_s)
        final_title = (clips_meta[0].get("title") if clips_meta else None) or resolved_title
        return GenerateResult(
            conversation_id=conv_id,
            song_plan_id=song_plan_id,
            clip_ids=tuple(clip_ids),
            title=str(final_title) if final_title else None,
            assistant_text="",
            clips=tuple(clips_meta),
            recipe_id=recipe_id,
        )

    async def cover(self, clip_id: str, **kwargs: Any) -> GenerateResult:
        """Create a style/vocal cover variation of an existing clip."""
        return await self.edit_song(clip_id, "cover", **kwargs)

    async def extend(self, clip_id: str, *, extend_s: float, **kwargs: Any) -> GenerateResult:
        """Extend an existing clip by `extend_s` seconds."""
        return await self.edit_song(clip_id, "extend", extend_s=extend_s, **kwargs)

    async def replace(self, clip_id: str, *, masks: list[dict[str, float]], **kwargs: Any) -> GenerateResult:
        """Inpaint / replace one or more time regions (`[{start_s, end_s}]`) in a clip."""
        return await self.edit_song(clip_id, "replace", masks=masks, **kwargs)

    async def upload_audio(
        self,
        file_path: Path,
        *,
        filename: str | None = None,
        model_name: str | None = None,
        remove_vocals: bool = False,
        poll_timeout_s: float = 300.0,
        poll_interval_s: float = 2.0,
    ) -> UploadAudioResult:
        """Upload local audio via `/producer/upload-audio`, wait for check, and confirm."""
        if not file_path.exists() or not file_path.is_file():
            raise InputError(f"Audio file not found: {file_path}")
        raw_bytes = file_path.read_bytes()
        if not raw_bytes:
            raise InputError(f"Audio file is empty: {file_path}")
        if len(raw_bytes) > DEFAULT_UPLOAD_MAX_BYTES:
            limit_mb = round(DEFAULT_UPLOAD_MAX_BYTES / 1048576)
            raise InputError(f"Audio file size ({len(raw_bytes)} bytes) exceeds {limit_mb}MB limit.")

        mime_type = infer_audio_mime_type(file_path)
        upload_name = filename.strip() if filename and filename.strip() else file_path.name
        selected_model = await self._resolve_selected_model(model_name)

        form_data: dict[str, str] = {"file_type": mime_type, "filename": upload_name}
        if selected_model:
            form_data["selected_model"] = selected_model

        uploaded = await self._request_multipart(
            "/producer/upload-audio",
            files={"file": (upload_name, raw_bytes, mime_type)},
            data=form_data,
            timeout_s=max(self.settings.download_timeout_s, 120.0),
        )
        clip_id = str(uploaded.get("clip_id") or "")
        operation_id = str(uploaded.get("operation_id") or "")
        if not clip_id or not operation_id:
            raise ApiError("Upload did not return clip_id and operation_id.", route="/producer/upload-audio")

        check = await self._poll_upload_check(
            clip_id, operation_id, timeout_s=poll_timeout_s, interval_s=poll_interval_s
        )
        decision = str(check.get("decision") or "")
        reason = check.get("reason")
        vocals_removed = False

        if decision == "allowed":
            confirmed = await self._request_json(
                "POST", f"/producer/upload-audio/{clip_id}/confirm", json_body={"operation_id": operation_id}
            )
        elif decision == "requires_vocal_removal":
            if not remove_vocals:
                raise ApiError(
                    str(reason or "Track requires vocal removal before upload can complete."),
                    route=f"/producer/upload-audio/{clip_id}/upload-check-status",
                    hint="Re-run with `--remove-vocals` to strip vocals and complete upload.",
                )
            confirmed = await self._request_json(
                "POST", f"/producer/upload-audio/{clip_id}/remove-vocals", json_body={"operation_id": operation_id}
            )
            vocals_removed = True
        else:
            raise ApiError(
                f"Upload rejected (decision={decision or 'unknown'}): {reason or 'Audio failed upload checks.'}",
                route=f"/producer/upload-audio/{clip_id}/upload-check-status",
            )

        return UploadAudioResult(
            clip_id=str(confirmed.get("clip_id") or clip_id),
            operation_id=operation_id,
            url=confirmed.get("url"),
            filename=upload_name,
            decision=decision,
            vocals_removed=vocals_removed,
            check=check,
        )

    async def _poll_upload_check(
        self, clip_id: str, operation_id: str, *, timeout_s: float, interval_s: float
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        last: dict[str, Any] | None = None
        while True:
            last = await self._request_json(
                "GET", f"/producer/upload-audio/{clip_id}/upload-check-status", params={"operation_id": operation_id}
            )
            status = last.get("status") if isinstance(last, dict) else None
            if status != "pending":
                break
            if time.monotonic() >= deadline:
                raise ApiError(
                    f"Timed out waiting for upload analysis on {clip_id}.",
                    route=f"/producer/upload-audio/{clip_id}/upload-check-status",
                )
            await asyncio.sleep(interval_s)

        if not isinstance(last, dict) or last.get("status") != "complete":
            raise ApiError(
                f"Upload analysis failed with status={last.get('status') if isinstance(last, dict) else None}.",
                route=f"/producer/upload-audio/{clip_id}/upload-check-status",
            )
        return last

    async def download_audio(
        self,
        clip_id: str,
        out_path: Path,
        *,
        audio_format: str = "mp3",
    ) -> dict[str, Any]:
        """Download clip audio (`GET /__api/download/audio/{clip_id}?format=...`) atomically."""
        clip_id = validate_resource_id(clip_id, "clip_id")
        fmt = audio_format.lower().strip()
        if fmt not in ("mp3", "wav", "m4a"):
            raise InputError(f"Unsupported audio format {audio_format!r}; use mp3, wav, or m4a.")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        url = f"{self.settings.api_base_url}/download/audio/{clip_id}"
        timeout = httpx.Timeout(self.settings.download_timeout_s, connect=15.0)

        need_refresh = False
        for attempt in range(3):
            session = await self.ensure_session(force_refresh=need_refresh)
            need_refresh = False
            headers = self._base_headers(session.access_token)
            headers["accept"] = "*/*"

            try:
                async with self.http.stream(
                    "GET", url, params={"format": fmt}, headers=headers, timeout=timeout
                ) as resp:
                    if resp.status_code == 401 and attempt == 0:
                        need_refresh = True
                        continue
                    self._check_response_errors(resp, f"/download/audio/{clip_id}")

                    fd, tmp_name = tempfile.mkstemp(prefix=".dl-", suffix=".part", dir=out_path.parent)
                    tmp_path = Path(tmp_name)
                    total_bytes = 0
                    try:
                        with os.fdopen(fd, "wb") as fh:
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                fh.write(chunk)
                                total_bytes += len(chunk)
                        os.replace(tmp_path, out_path)
                    except BaseException:
                        tmp_path.unlink(missing_ok=True)
                        raise

                    return {
                        "clip_id": clip_id,
                        "format": fmt,
                        "path": str(out_path.resolve()),
                        "bytes": total_bytes,
                        "content_type": resp.headers.get("content-type", ""),
                    }
            except _DOWNLOAD_RETRY_ERRORS:
                if attempt >= 2:
                    raise
                await asyncio.sleep(0.3 * (attempt + 1))
        raise AssertionError("unreachable")
