import asyncio
import base64
import io
import hashlib
import logging
import os
import random
import re
import struct
import time
import uuid
import wave
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("sonivox")

app = FastAPI(title="SONIVOX Voice Platform")

TTS_API = os.getenv(
    "TTS_API_URL",
    "https://michsethowusuwfp3--africa-tts-api-api.us-east.modal.run",
).rstrip("/")
API_SECRET = os.getenv("ULTRON_VOICE_SECRET", "")

HF_TTS_INFERENCE_TOKEN = os.getenv("HF_TTS_INFERENCE_TOKEN", "").strip()
HF_TTS_SPACE_ID = os.getenv("HF_TTS_SPACE_ID", "phoenix1406/sonivox-vocal-studio").strip()
SUPPORTED_LANGUAGES = {
    "eng": "English",
    "yor": "Yoruba",
    "hau": "Hausa",
    "ibo": "Igbo",
}


async def synthesize_hf_model_audio(
    client: httpx.AsyncClient, text: str, lang: str, reference_audio: bytes
) -> bytes:
    """Generate cloned speech through the private SONIVOX Gradio Space."""
    if not HF_TTS_INFERENCE_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="Hugging Face is not configured. Add HF_TTS_INFERENCE_TOKEN to the Render environment.",
        )
    language = SUPPORTED_LANGUAGES.get(lang)
    if not language:
        raise HTTPException(
            status_code=400,
            detail="This voice service supports English, Yoruba, Hausa, and Igbo. Nigerian Pidgin is not available in the connected Space.",
        )
    if not reference_audio:
        raise HTTPException(status_code=400, detail="The selected voice sample is empty.")

    def _run_gradio_inference() -> bytes:
        import os
        import tempfile
        from gradio_client import Client, handle_file

        temp_input_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_input:
                temp_input.write(reference_audio)
                temp_input_path = temp_input.name

            gradio = Client(HF_TTS_SPACE_ID, hf_token=HF_TTS_INFERENCE_TOKEN, verbose=False)
            result = gradio.predict(
                audio=handle_file(temp_input_path),
                message=text,
                lang=language,
                api_name="/lambda",
            )
            if not isinstance(result, (tuple, list)) or not result:
                raise RuntimeError("Gradio returned an unexpected response")
            output = result[0]
            if isinstance(output, dict):
                output = output.get("path") or output.get("url")
            if not isinstance(output, str) or not output:
                raise RuntimeError("Gradio did not return an audio file path")
            if os.path.isfile(output):
                with open(output, "rb") as generated:
                    audio_bytes = generated.read()
            elif output.startswith(("http://", "https://")):
                import httpx as sync_httpx
                response = sync_httpx.get(output, timeout=30.0)
                response.raise_for_status()
                audio_bytes = response.content
            else:
                raise RuntimeError("Gradio returned an inaccessible audio file")
            if not audio_bytes:
                raise RuntimeError("Gradio returned an empty audio file")
            return audio_bytes
        finally:
            if temp_input_path and os.path.exists(temp_input_path):
                os.unlink(temp_input_path)

    try:
        return await asyncio.wait_for(asyncio.to_thread(_run_gradio_inference), timeout=120.0)
    except asyncio.TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Hugging Face voice generation timed out. Please retry.") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Hugging Face Gradio inference failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail="Could not generate audio from the Hugging Face voice Space. Check the Space status and HF token.",
        ) from exc

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_PUBLISHABLE_KEY = os.getenv("SUPABASE_PUBLISHABLE_KEY", "")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY", "")
VOICE_BUCKET = "sonivox-voices"


class SpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    voice_id: str | None = None
    lang: str = "yor"


class LegacySpeechRequest(BaseModel):
    text: str
    lang: str = "eng"





VOCALISATION_TAG_PATTERN = re.compile(r"\[(laugh|cough|sigh|sneeze|groan)\]", re.IGNORECASE)
VOCALISATION_DIR = os.path.join(os.path.dirname(__file__), "assets", "vocalisations")
VOCAL_AUDIO_RATE = 24000


def parse_sonivox_text(text: str) -> list[dict]:
    """Split supported bracket tags from speech while preserving their order."""
    segments = []
    cursor = 0
    for match in VOCALISATION_TAG_PATTERN.finditer(text):
        speech = text[cursor:match.start()]
        if speech.strip():
            segments.append({"type": "speech", "text": speech.strip()})
        segments.append({"type": "vocalisation", "event": match.group(1).lower()})
        cursor = match.end()
    tail = text[cursor:]
    if tail.strip():
        segments.append({"type": "speech", "text": tail.strip()})
    return segments


def _wav_to_mono_16k_samples(audio: bytes) -> tuple[list[int], int]:
    """Decode uncompressed PCM WAV to mono signed 16-bit samples."""
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            channels = wav.getnchannels()
            rate = wav.getframerate()
            width = wav.getsampwidth()
            frames = wav.readframes(wav.getnframes())
            if wav.getcomptype() != "NONE" or channels not in (1, 2) or width not in (1, 2, 3, 4):
                raise wave.Error("Unsupported PCM format")
            if not rate or len(frames) % (channels * width):
                raise wave.Error("Invalid PCM frame data")
    except (wave.Error, EOFError, OSError) as exc:
        raise HTTPException(status_code=502, detail="A speech or vocalisation WAV could not be decoded") from exc

    samples = []
    frame_size = channels * width
    for offset in range(0, len(frames), frame_size):
        total = 0
        for channel in range(channels):
            start = offset + channel * width
            raw = frames[start:start + width]
            if width == 1:
                value = raw[0] - 128
                value = int(value * 256)
            else:
                value = int.from_bytes(raw, "little", signed=True)
                value = int(value / (1 << (width * 8 - 16)))
            total += value
        mono = int(total / channels)
        samples.append(max(-32768, min(32767, mono)))
    return samples, rate


def _resample_mono(samples: list[int], source_rate: int, target_rate: int) -> list[int]:
    if source_rate == target_rate or not samples:
        return samples
    output_length = max(1, round(len(samples) * target_rate / source_rate))
    result = []
    scale = source_rate / target_rate
    last = len(samples) - 1
    for index in range(output_length):
        position = index * scale
        left = min(int(position), last)
        right = min(left + 1, last)
        fraction = position - left
        value = round(samples[left] * (1.0 - fraction) + samples[right] * fraction)
        result.append(max(-32768, min(32767, value)))
    return result


def _make_sonivox_wav(sample_segments: list[list[int]]) -> bytes:
    combined = []
    gap = [0] * 720  # 30 ms between segments to avoid hard joins.
    for segment in sample_segments:
        if not segment:
            continue
        if combined:
            combined.extend(gap)
        combined.extend(segment)
    if not combined:
        raise HTTPException(status_code=502, detail="No audio segments were generated")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(VOCAL_AUDIO_RATE)
        wav.writeframes(struct.pack("<" + "h" * len(combined), *combined))
    return output.getvalue()


def _load_vocalisation_audio(event: str) -> bytes:
    folder = os.path.join(VOCALISATION_DIR, event)
    try:
        files = [
            os.path.join(folder, name)
            for name in os.listdir(folder)
            if name.lower().endswith(".wav") and os.path.isfile(os.path.join(folder, name))
        ]
    except OSError as exc:
        logger.error("Vocalisation folder unavailable for %s", event)
        raise HTTPException(status_code=503, detail=f"The {event} audio library is unavailable") from exc
    if not files:
        raise HTTPException(status_code=503, detail=f"No recordings are available for [{event}]")
    with open(random.choice(files), "rb") as audio_file:
        return audio_file.read()


async def synthesize_sonivox_audio(
    client: httpx.AsyncClient, text: str, lang: str, reference_audio: bytes
) -> bytes:
    """Synthesize speech and insert bundled recordings for supported vocalisation tags."""
    segments = parse_sonivox_text(text)
    if not any(segment["type"] == "vocalisation" for segment in segments):
        return await synthesize_hf_model_audio(client, text, lang, reference_audio)

    audio_segments = []
    for segment in segments:
        if segment["type"] == "speech":
            audio = await synthesize_hf_model_audio(
                client, segment["text"], lang, reference_audio
            )
        else:
            audio = _load_vocalisation_audio(segment["event"])
        samples, sample_rate = _wav_to_mono_16k_samples(audio)
        audio_segments.append(_resample_mono(samples, sample_rate, VOCAL_AUDIO_RATE))

    result = _make_sonivox_wav(audio_segments)
    logger.info(
        "SONIVOX vocalisation tags inserted: %s",
        [segment["event"] for segment in segments if segment["type"] == "vocalisation"],
    )
    return result


def inspect_generated_wav(audio: bytes) -> dict:
    """Validate the complete PCM WAV and reject empty or near-silent output."""
    if len(audio) < 44 or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        raise HTTPException(status_code=502, detail="Voice model returned an invalid WAV file")

    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            channels = wav.getnchannels()
            sample_rate = wav.getframerate()
            frame_count = wav.getnframes()
            sample_width = wav.getsampwidth()
            compression = wav.getcomptype()
            if not channels or channels > 2 or sample_rate < 8000 or sample_rate > 96000:
                raise wave.Error("Unsupported channel count or sample rate")
            if frame_count <= 0 or sample_width not in (1, 2, 3, 4) or compression != "NONE":
                raise wave.Error("Unsupported or empty PCM stream")
            frames = wav.readframes(frame_count)
            expected_bytes = frame_count * channels * sample_width
            if len(frames) != expected_bytes:
                raise wave.Error("Truncated PCM frame data")
    except (wave.Error, EOFError, OSError) as exc:
        logger.warning("Rejected malformed Voice model WAV: %s", str(exc)[:200])
        raise HTTPException(status_code=502, detail="Voice model returned an unreadable WAV file") from exc

    scale = float(1 << (sample_width * 8 - 1))
    peak = 0.0
    sum_squares = 0.0
    sample_count = 0
    for offset in range(0, len(frames), sample_width):
        raw = frames[offset:offset + sample_width]
        value = raw[0] - 128 if sample_width == 1 else int.from_bytes(raw, "little", signed=True)
        normalized = value / scale
        magnitude = abs(normalized)
        peak = max(peak, magnitude)
        sum_squares += normalized * normalized
        sample_count += 1

    rms = (sum_squares / sample_count) ** 0.5 if sample_count else 0.0
    duration_ms = int(frame_count / sample_rate * 1000)
    logger.info(
        "Voice model WAV validated: duration_ms=%s rate=%s channels=%s sample_width=%s bytes=%s peak=%.6f rms=%.6f",
        duration_ms, sample_rate, channels, sample_width, len(audio), peak, rms,
    )
    if duration_ms < 100 or peak < 0.0001 or rms < 0.00001:
        logger.error(
            "Rejected unusable voice model audio: duration_ms=%s peak=%.7f rms=%.7f",
            duration_ms, peak, rms,
        )
        raise HTTPException(
            status_code=502,
            detail="Voice model returned silent or incomplete audio. Nothing was saved or charged; please retry.",
        )
    return {
        "duration_ms": duration_ms,
        "sample_rate": sample_rate,
        "channels": channels,
        "peak": peak,
        "rms": rms,
    }


def get_voice_path() -> str:
    return os.getenv("VOICE_REFERENCE_PATH", "/etc/secrets/ultron_reference.b64")


def supabase_headers(token: str) -> dict:
    return {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Authorization": f"Bearer {token}",
    }


async def get_authenticated_user(client: httpx.AsyncClient, token: str) -> dict:
    if not SUPABASE_URL or not SUPABASE_PUBLISHABLE_KEY:
        raise HTTPException(status_code=503, detail="Supabase is not configured")
    response = await client.get(
        f"{SUPABASE_URL}/auth/v1/user",
        headers=supabase_headers(token),
    )
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Sign in to continue")
    return response.json()


@app.get("/")
async def home():
    return FileResponse("web/index.html")


@app.get("/auth/callback")
async def auth_callback_page():
    return FileResponse("web/auth-callback.html")


@app.get("/signin")
async def sign_in_page():
    return FileResponse("web/signin.html")


@app.get("/signup")
async def sign_up_page():
    return FileResponse("web/signup.html")


@app.get("/reset-password")
async def reset_password_page():
    return FileResponse("web/reset-password.html")


@app.get("/api/config")
async def public_config():
    if not SUPABASE_URL or not SUPABASE_PUBLISHABLE_KEY:
        return {"configured": False}
    return {
        "configured": True,
        "supabase_url": SUPABASE_URL,
        "publishable_key": SUPABASE_PUBLISHABLE_KEY,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "product": "sonivox"}


@app.get("/health/ready")
async def readiness():
    voice_path = get_voice_path()
    return {
        "status": "ready" if SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY else "degraded",
        "supabase_configured": bool(SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY),
        "developer_api_configured": bool(SUPABASE_SECRET_KEY),
        "legacy_voice_reference_configured": os.path.isfile(voice_path),
        "hf_model_configured": bool(HF_TTS_INFERENCE_URL and HF_TTS_INFERENCE_TOKEN),
    }


@app.get("/api/usage")
async def get_usage(authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Sign in to view usage")
    token = authorization.split(" ", 1)[1].strip()
    async with httpx.AsyncClient(timeout=20.0) as client:
        user = await get_authenticated_user(client, token)
        period_start = time.strftime("%Y-%m-01", time.gmtime())
        response = await client.get(
            f"{SUPABASE_URL}/rest/v1/sonivox_usage_periods",
            params={"user_id": f"eq.{user['id']}", "period_start": f"eq.{period_start}",
                    "select": "characters_used", "limit": "1"},
            headers={**supabase_headers(token), "Accept": "application/json"},
        )
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Could not load usage balance")
        rows = response.json()
        used = int(rows[0]["characters_used"]) if rows else 0
        return {"plan": "Free", "monthly_limit": 20000, "used": used,
                "remaining": max(0, 20000 - used), "billing_enabled": False}


def admin_headers() -> dict:
    if not SUPABASE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Developer API is not configured yet")
    return {"apikey": SUPABASE_SECRET_KEY}


async def get_api_key_owner(client: httpx.AsyncClient, raw_key: str) -> tuple[dict, dict]:
    if not raw_key.startswith("svx_live_") or len(raw_key) < 40:
        raise HTTPException(status_code=401, detail="Invalid API key")
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    response = await client.get(
        f"{SUPABASE_URL}/rest/v1/sonivox_api_keys",
        params={"key_hash": f"eq.{digest}", "revoked_at": "is.null",
                "select": "id,user_id,name,preset_id", "limit": "1"},
        headers={**admin_headers(), "Accept": "application/json"},
    )
    if response.status_code != 200:
        logger.error("API key lookup failed: HTTP %s", response.status_code)
        raise HTTPException(status_code=503, detail="Could not validate API key")
    rows = response.json()
    if not rows:
        raise HTTPException(status_code=401, detail="Invalid or revoked API key")
    key_row = rows[0]
    await client.patch(
        f"{SUPABASE_URL}/rest/v1/sonivox_api_keys",
        params={"id": f"eq.{key_row['id']}"},
        headers={**admin_headers(), "Content-Type": "application/json"},
        json={"last_used_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
    )
    return key_row, admin_headers()


@app.get("/v1/voices")
async def developer_list_voices(authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Provide your SONIVOX API key as a Bearer token")
    raw_key = authorization.split(" ", 1)[1].strip()
    async with httpx.AsyncClient(timeout=20.0) as client:
        key_row, headers = await get_api_key_owner(client, raw_key)
        response = await client.get(
            f"{SUPABASE_URL}/rest/v1/sonivox_voices",
            params={"user_id": f"eq.{key_row['user_id']}",
                    "select": "id,name,created_at", "order": "created_at.desc"},
            headers={**headers, "Accept": "application/json"},
        )
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Could not load voice profiles")
        return {"voices": response.json()}


@app.post("/v1/speech")
async def developer_generate_speech(data: SpeechRequest, authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Provide your SONIVOX API key as a Bearer token")
    raw_key = authorization.split(" ", 1)[1].strip()
    text = data.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Enter some text first")
    if data.lang not in SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=400, detail="Choose Yoruba, Hausa, Igbo, or Nigerian Pidgin.")
    timeout = httpx.Timeout(connect=15.0, read=100.0, write=45.0, pool=15.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        key_row, headers = await get_api_key_owner(client, raw_key)
        user_id = key_row["user_id"]
        preset = None
        voice_id = data.voice_id
        if key_row.get("preset_id"):
            preset_response = await client.get(
                f"{SUPABASE_URL}/rest/v1/sonivox_voice_presets",
                params={"id": f"eq.{key_row['preset_id']}", "user_id": f"eq.{user_id}",
                        "select": "id,name,voice_id,settings,allow_overrides", "limit": "1"},
                headers={**headers, "Accept": "application/json"},
            )
            presets = preset_response.json() if preset_response.status_code == 200 else []
            if not presets:
                raise HTTPException(status_code=409, detail="The voice preset linked to this API key is unavailable")
            preset = presets[0]
            if voice_id and not preset["allow_overrides"]:
                raise HTTPException(status_code=403, detail="This API key is locked to its selected voice preset")
            if not voice_id or not preset["allow_overrides"]:
                voice_id = preset["voice_id"]
        elif not voice_id:
            raise HTTPException(status_code=400, detail="This legacy API key requires voice_id. Create a preset-bound key for preset-based requests.")
        voice_response = await client.get(
            f"{SUPABASE_URL}/rest/v1/sonivox_voices",
            params={"id": f"eq.{voice_id}", "user_id": f"eq.{user_id}",
                    "select": "id,sample_path", "limit": "1"},
            headers={**headers, "Accept": "application/json"},
        )
        voices = voice_response.json() if voice_response.status_code == 200 else []
        if not voices:
            raise HTTPException(status_code=404, detail="Voice profile not found for this API account")
        sample_path = voices[0]["sample_path"]
        if not sample_path.startswith(f"{user_id}/") or ".." in sample_path.split("/"):
            raise HTTPException(status_code=403, detail="Invalid voice sample path")
        sample_response = await client.get(
            f"{SUPABASE_URL}/storage/v1/object/{VOICE_BUCKET}/{quote(sample_path, safe='/')}",
            headers=headers,
        )
        if sample_response.status_code != 200:
            raise HTTPException(status_code=404, detail="Voice sample could not be loaded")
        voice_reference = sample_response.content
        reservation_id = str(uuid.uuid4())
        reserve = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/reserve_sonivox_characters_for_user",
            headers={**headers, "Content-Type": "application/json"},
            json={"p_user_id": user_id, "p_request_id": reservation_id, "p_characters": len(text)},
        )
        if reserve.status_code != 200:
            logger.error("Developer API reservation failed: HTTP %s", reserve.status_code)
            raise HTTPException(status_code=503, detail="Could not verify monthly usage")
        if not reserve.json().get("allowed"):
            raise HTTPException(status_code=402, detail="Monthly free character allowance exhausted")
        try:
            audio = await synthesize_sonivox_audio(client, text, data.lang, voice_reference)
            audio_info = inspect_generated_wav(audio)
            duration_ms = audio_info["duration_ms"]
            generation_id = str(uuid.uuid4())
            audio_path = f"{user_id}/generations/{generation_id}.wav"
            upload = await client.post(
                f"{SUPABASE_URL}/storage/v1/object/{VOICE_BUCKET}/{quote(audio_path, safe='/')}",
                headers={**headers, "Content-Type": "audio/wav", "x-upsert": "false"},
                content=audio,
            )
            if upload.status_code not in (200, 201):
                raise HTTPException(status_code=502, detail="Generated audio could not be stored")
            history = await client.post(
                f"{SUPABASE_URL}/rest/v1/sonivox_generations",
                headers={**headers, "Content-Type": "application/json"},
                json={"id": generation_id, "user_id": user_id, "voice_id": voice_id,
                      "input_text": text, "status": "completed", "audio_path": audio_path,
                      "duration_ms": duration_ms},
            )
            if history.status_code not in (200, 201):
                raise HTTPException(status_code=502, detail="Could not save generation history")
            signed = await client.post(
                f"{SUPABASE_URL}/storage/v1/object/sign/{VOICE_BUCKET}/{quote(audio_path, safe='/')}",
                headers={**headers, "Content-Type": "application/json"},
                json={"expiresIn": 3600},
            )
            signed.raise_for_status()
            signed_data = signed.json()
            audio_url = signed_data.get("signedURL") or signed_data.get("signedUrl")
            if not audio_url:
                raise HTTPException(status_code=502, detail="Could not create a temporary audio link")
            if audio_url.startswith("/"):
                audio_url = SUPABASE_URL + "/storage/v1" + audio_url
            finish = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/finish_sonivox_reservation_for_user",
                headers={**headers, "Content-Type": "application/json"},
                json={"p_user_id": user_id, "p_request_id": reservation_id, "p_success": True},
            )
            if finish.status_code != 200:
                raise HTTPException(status_code=502, detail="Could not finalize usage reservation")
            return {"id": generation_id, "audio_url": audio_url,
                    "audio_path": audio_path, "duration_ms": duration_ms,
                    "characters_used": len(text), "preset": preset["name"] if preset else None}
        except Exception:
            try:
                await client.post(
                    f"{SUPABASE_URL}/rest/v1/rpc/finish_sonivox_reservation_for_user",
                    headers={**headers, "Content-Type": "application/json"},
                    json={"p_user_id": user_id, "p_request_id": reservation_id, "p_success": False},
                )
            except Exception:
                logger.exception("Could not refund failed developer API reservation")
            raise


@app.post("/api/speech")
async def generate_speech(data: SpeechRequest, authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Sign in to generate speech")
    if not data.voice_id:
        raise HTTPException(status_code=400, detail="Select a voice profile first")
    token = authorization.split(" ", 1)[1].strip()
    text = data.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Enter some text first")
    if data.lang not in SUPPORTED_LANGUAGES:
        raise HTTPException(status_code=400, detail="Choose Yoruba, Hausa, Igbo, or Nigerian Pidgin.")

    timeout = httpx.Timeout(connect=15.0, read=100.0, write=45.0, pool=15.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        user = await get_authenticated_user(client, token)
        user_id = user["id"]
        voice_response = await client.get(
            f"{SUPABASE_URL}/rest/v1/sonivox_voices",
            params={"id": f"eq.{data.voice_id}", "user_id": f"eq.{user_id}",
                    "select": "id,name,sample_path", "limit": "1"},
            headers={**supabase_headers(token), "Accept": "application/json"},
        )
        if voice_response.status_code != 200:
            raise HTTPException(status_code=502, detail="Could not load your voice profile")
        voices = voice_response.json()
        if not voices:
            raise HTTPException(status_code=404, detail="Voice profile not found")
        sample_path = voices[0]["sample_path"]
        if not sample_path.startswith(f"{user_id}/") or ".." in sample_path.split("/"):
            raise HTTPException(status_code=403, detail="Invalid voice sample path")
        sample_response = await client.get(
            f"{SUPABASE_URL}/storage/v1/object/authenticated/{VOICE_BUCKET}/{quote(sample_path, safe='/')}",
            headers=supabase_headers(token),
        )
        if sample_response.status_code != 200:
            raise HTTPException(status_code=404, detail="Your voice sample could not be loaded")
        # The provider's clone request expects original audio bytes; the adapter
        # hex-encodes them when building the provider request.
        voice_reference = sample_response.content

        reservation_id = str(uuid.uuid4())
        reserve_response = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/reserve_sonivox_characters",
            headers={**supabase_headers(token), "Content-Type": "application/json"},
            json={"p_request_id": reservation_id, "p_characters": len(text)},
        )
        if reserve_response.status_code != 200:
            logger.error("Usage reservation failed: HTTP %s", reserve_response.status_code)
            raise HTTPException(status_code=502, detail="Could not verify your free usage balance")
        reservation = reserve_response.json()
        if not reservation.get("allowed"):
            raise HTTPException(status_code=402, detail="Monthly free allowance used. Your balance resets at the start of next month.")

        try:
            started = time.monotonic()
            audio = await synthesize_sonivox_audio(client, text, data.lang, voice_reference)
            audio_info = inspect_generated_wav(audio)
            duration_ms = audio_info["duration_ms"]

            generation_id = str(uuid.uuid4())
            audio_path = f"{user_id}/generations/{generation_id}.wav"
            upload_response = await client.post(
                f"{SUPABASE_URL}/storage/v1/object/{VOICE_BUCKET}/{quote(audio_path, safe='/')}",
                headers={**supabase_headers(token), "Content-Type": "audio/wav", "x-upsert": "false"},
                content=audio,
            )
            if upload_response.status_code not in (200, 201):
                logger.error("Could not store generated audio: HTTP %s", upload_response.status_code)
                raise HTTPException(status_code=502, detail="Audio was generated but could not be saved")

            generation_response = await client.post(
                f"{SUPABASE_URL}/rest/v1/sonivox_generations",
                headers={**supabase_headers(token), "Content-Type": "application/json",
                         "Prefer": "return=representation"},
                json={"id": generation_id, "user_id": user_id, "voice_id": data.voice_id,
                      "input_text": text, "status": "completed", "audio_path": audio_path,
                      "duration_ms": duration_ms},
            )
            if generation_response.status_code not in (200, 201):
                logger.error("Could not save generation record: HTTP %s", generation_response.status_code)
                raise HTTPException(status_code=502, detail="Audio was generated but history could not be saved")

            finish_response = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/finish_sonivox_reservation",
                headers={**supabase_headers(token), "Content-Type": "application/json"},
                json={"p_request_id": reservation_id, "p_success": True},
            )
            if finish_response.status_code != 200:
                logger.error("Could not finalize usage reservation: HTTP %s", finish_response.status_code)
                raise HTTPException(status_code=502, detail="Audio was created but usage could not be finalized")
            logger.info("SONIVOX generated audio in %.2fs for user %s", time.monotonic() - started, user_id)
            return {"id": generation_id, "audio_path": audio_path, "duration_ms": duration_ms}
        except Exception:
            try:
                await client.post(
                    f"{SUPABASE_URL}/rest/v1/rpc/finish_sonivox_reservation",
                    headers={**supabase_headers(token), "Content-Type": "application/json"},
                    json={"p_request_id": reservation_id, "p_success": False},
                )
            except Exception:
                logger.exception("Could not release failed usage reservation")
            raise


# Legacy ULTRON endpoint retained for existing integrations.
@app.post("/speak")
async def speak(data: LegacySpeechRequest, x_api_key: str = Header(default="")):
    if not API_SECRET or x_api_key != API_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")
    text = data.text.strip()
    if not text or len(text) > 2000:
        raise HTTPException(status_code=400, detail="Text must be 1–2000 characters")
    voice_path = get_voice_path()
    if not os.path.isfile(voice_path):
        raise HTTPException(status_code=503, detail="Voice reference is not configured")
    try:
        with open(voice_path, "r", encoding="utf-8") as audio_file:
            voice_b64 = audio_file.read().strip()
    except OSError as exc:
        logger.exception("Could not read legacy voice reference")
        raise HTTPException(status_code=503, detail="Voice reference could not be read") from exc
    if not voice_b64:
        raise HTTPException(status_code=503, detail="Voice reference is empty")
    payload = {"text": text, "lang": data.lang, "format": "wav", "voice_wav_base64": voice_b64}
    timeout = httpx.Timeout(connect=15.0, read=85.0, write=30.0, pool=15.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        for attempt in range(2):
            try:
                result = await client.post(f"{TTS_API}/v1/tts", json=payload)
                if result.status_code in (500, 502, 503, 504) and attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                if result.status_code == 429:
                    raise HTTPException(status_code=503, detail="TTS provider is rate-limiting requests")
                result.raise_for_status()
                inspect_generated_wav(result.content)
                return Response(content=result.content, media_type="audio/wav")
            except httpx.HTTPStatusError as exc:
                if attempt == 0 and exc.response.status_code in (500, 502, 503, 504):
                    await asyncio.sleep(1.0)
                    continue
                raise HTTPException(status_code=502, detail=f"TTS provider returned HTTP {exc.response.status_code}") from exc
            except httpx.TimeoutException as exc:
                raise HTTPException(status_code=504, detail="TTS provider timed out") from exc
            except httpx.RequestError as exc:
                raise HTTPException(status_code=502, detail="Could not reach TTS provider") from exc
    raise HTTPException(status_code=502, detail="TTS provider failed after retry")


SONIVOX_ADMIN_USER_ID = os.getenv("SONIVOX_ADMIN_USER_ID", "").strip()
SONIVOX_ADMIN_EMAIL = "awoyeleemma1@gmail.com"


async def require_sonivox_admin(client: httpx.AsyncClient, authorization: str) -> dict:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")
    token = authorization.split(" ", 1)[1].strip()
    user = await get_authenticated_user(client, token)
    if not SONIVOX_ADMIN_USER_ID:
        logger.error("SONIVOX_ADMIN_USER_ID is not configured")
        raise HTTPException(status_code=503, detail="Admin access is not configured")
    if user.get("id") != SONIVOX_ADMIN_USER_ID:
        raise HTTPException(status_code=403, detail="This account is not authorized for SONIVOX administration")
    if (user.get("email") or "").lower() != SONIVOX_ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="Admin account verification failed")
    if not user.get("email_confirmed_at"):
        raise HTTPException(status_code=403, detail="Admin email must be confirmed")
    return user


@app.get("/admin")
async def admin_dashboard_page():
    return FileResponse("web/admin.html")


@app.get("/api/admin/overview")
async def admin_overview(authorization: str = Header(default="")):
    async with httpx.AsyncClient(timeout=20.0) as client:
        await require_sonivox_admin(client, authorization)
        headers = {**admin_headers(), "Prefer": "count=exact", "Range": "0-0", "Accept": "application/json"}
        user_count_response = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/sonivox_admin_registered_user_count",
            headers=admin_headers(),
            json={},
        )
        if user_count_response.status_code != 200:
            logger.error("Admin registered-user count failed: HTTP %s", user_count_response.status_code)
            raise HTTPException(status_code=502, detail="Could not load registered account count")
        try:
            registered_users = int(user_count_response.json())
        except (ValueError, TypeError):
            raise HTTPException(status_code=502, detail="Registered account count was unavailable")
        tables = {
            "voices": ("sonivox_voices", "id"),
            "generations": ("sonivox_generations", "id"),
            "api_keys": ("sonivox_api_keys", "id"),
        }
        counts = {"users": registered_users}
        for label, (table, count_column) in tables.items():
            response = await client.get(
                f"{SUPABASE_URL}/rest/v1/{table}",
                params={"select": count_column, "limit": "1"},
                headers=headers,
            )
            if response.status_code not in (200, 206):
                logger.error("Admin overview count failed for %s: HTTP %s", table, response.status_code)
                raise HTTPException(status_code=502, detail="Could not load platform statistics")
            content_range = response.headers.get("content-range", "")
            try:
                counts[label] = int(content_range.rsplit("/", 1)[1])
            except (ValueError, IndexError):
                raise HTTPException(status_code=502, detail="Statistics count was unavailable")
        return {"counts": counts, "free_monthly_character_limit": 20000,
                "billing_enabled": False, "admin_email": SONIVOX_ADMIN_EMAIL}


@app.get("/api/admin/keys")
async def admin_list_api_keys(authorization: str = Header(default="")):
    async with httpx.AsyncClient(timeout=20.0) as client:
        await require_sonivox_admin(client, authorization)
        response = await client.get(
            f"{SUPABASE_URL}/rest/v1/sonivox_api_keys",
            params={"select": "id,user_id,name,key_prefix,created_at,last_used_at,revoked_at",
                    "order": "created_at.desc", "limit": "200"},
            headers={**admin_headers(), "Accept": "application/json"},
        )
        if response.status_code != 200:
            logger.error("Admin API-key listing failed: HTTP %s", response.status_code)
            raise HTTPException(status_code=502, detail="Could not load API key inventory")
        return {"keys": response.json()}


app.mount("/assets", StaticFiles(directory="web/assets"), name="assets")
