import os
import re
import time
import random
import asyncio
import traceback
import httpx
import json
from collections import OrderedDict
from fastapi import FastAPI, HTTPException, Header, UploadFile, File, Form, Response
from pydantic import BaseModel
from dotenv import load_dotenv
from supabase import create_client, Client
from google import genai
from google.genai import types

load_dotenv()

app = FastAPI(
    title="TufTactics High-Concurrency Async Backend",
    docs_url=None,
    redoc_url=None
)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
ADMIN_SECRET_KEY = os.getenv("ADMIN_SECRET_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
client = genai.Client(api_key=GEMINI_API_KEY)

MAX_ELEVENLABS_CONCURRENCY = int(os.getenv("MAX_ELEVENLABS_CONCURRENCY", "5"))
ELEVENLABS_SEMAPHORE = asyncio.Semaphore(MAX_ELEVENLABS_CONCURRENCY)

HTTP_POOL: httpx.AsyncClient | None = None

VOICE_GENDER_CACHE = {}
USER_LAST_GENDER: dict[str, str] = {}

LICENSE_CACHE: dict[str, tuple[float, dict]] = {}
LICENSE_CACHE_TTL = 15.0

USER_LAST_CALL: dict[str, float] = {}

TTS_AUDIO_CACHE: OrderedDict[tuple[str, str], bytes] = OrderedDict()
MAX_TTS_CACHE_ITEMS = 150

HEAVY_LLM_KEYS = {
    "PLAYER_PATH_SIGNALS",
    "PLAYER_FULL_PATH",
    "TOTAL_ROUTE_SIGNALS",
    "ribbon_seq",
    "shared_with_player",
    "stops",
    "raw_stops",
}


def compact_for_llm(obj):
    if isinstance(obj, dict):
        return {
            k: compact_for_llm(v)
            for k, v in obj.items()
            if k not in HEAVY_LLM_KEYS
        }
    if isinstance(obj, list):
        return [compact_for_llm(x) for x in obj[:25]]
    return obj


@app.on_event("startup")
async def on_startup():
    global HTTP_POOL
    HTTP_POOL = httpx.AsyncClient(
        timeout=httpx.Timeout(25.0, connect=5.0),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=30),
    )


@app.on_event("shutdown")
async def on_shutdown():
    if HTTP_POOL:
        await HTTP_POOL.aclose()


class VoiceRequest(BaseModel):
    text: str
    voice_id: str = "default_voice_id"


class ChatRequest(BaseModel):
    model_config = {"extra": "allow"}
    role: str
    gender: str = ""
    speech_text: str
    lp_name: str
    train_name: str
    selected_language: str
    timetable: list = []
    all_traffic: list = []
    station_instructions: dict = {}
    communicated: list = []


class TopupRequest(BaseModel):
    email: str
    credits_to_add: int


def check_rate_limit(license_key: str, is_proactive_event: bool = False):
    if is_proactive_event:
        return
    now = time.monotonic()
    last = USER_LAST_CALL.get(license_key, 0.0)
    if now - last < 1.2:
        raise HTTPException(status_code=429, detail="Radio channel busy, wait a second before transmitting.")
    USER_LAST_CALL[license_key] = now


async def verify_bearer_license(authorization: str, bypass_cache: bool = False) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid license token")
    license_key = authorization.split(" ", 1)[1].strip()
    if not license_key:
        raise HTTPException(status_code=401, detail="Empty license token")

    now = time.monotonic()
    if not bypass_cache and license_key in LICENSE_CACHE:
        exp, cached_data = LICENSE_CACHE[license_key]
        if now < exp:
            return cached_data

    def _rpc_verify():
        return supabase.rpc("verify_license_key", {"p_key": license_key}).execute()

    try:
        user_res = await asyncio.to_thread(_rpc_verify)
        if not user_res or not user_res.data:
            raise HTTPException(status_code=403, detail="Invalid License Key")
        row = user_res.data[0]
        auth_obj = {
            "email": row.get("user_email") or row.get("email"),
            "credits": int(row.get("credits", 0)),
            "license_key": license_key,
        }
        LICENSE_CACHE[license_key] = (now + LICENSE_CACHE_TTL, auth_obj)
        return auth_obj
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=403, detail=f"License verification failed: {str(e)}")


async def deduct_credit_async(user_email: str, license_key: str):
    def _rpc_deduct():
        supabase.rpc("deduct_user_credit", {"p_email": user_email}).execute()

    try:
        await asyncio.to_thread(_rpc_deduct)
        if license_key in LICENSE_CACHE:
            exp, info = LICENSE_CACHE[license_key]
            info["credits"] = max(0, info["credits"] - 1)
            LICENSE_CACHE[license_key] = (exp, info)
    except Exception as e:
        print(f"[CREDIT DEDUCT ERROR]: {e}")


def needs_live_search(text: str) -> bool:
    txt = (text or "").lower()
    triggers = (
        "weather", "rain", "temperature", "forecast", "news", "score", "match",
        "cricket", "ipl", "live", "today", "current time", "latest", "who won",
        "mazhai", "veyil", "irctc", "pnr"
    )
    return any(k in txt for k in triggers)


def detect_gender_from_data(gender_hint: str, speech_text: str, extra: dict = None, license_key: str = "") -> str:
    extra = extra or {}
    raw_g = str(gender_hint or extra.get("voice_gender") or extra.get("selected_gender") or "").strip().lower()
    if raw_g in ("male", "m"):
        return "Male"
    if raw_g in ("female", "f"):
        return "Female"

    vid = str(extra.get("voice_id") or "").strip()
    if vid and vid in VOICE_GENDER_CACHE:
        return VOICE_GENDER_CACHE[vid]

    txt = (speech_text or "").lower()
    if re.search(r"\b(sir|bro|anna|thambi|machan|dude)\b", txt):
        return "Male"
    if re.search(r"\b(madam|mam|akka|chechi|baby|darling|sweetheart|love|chellam|azhagi)\b", txt):
        return "Female"

    return USER_LAST_GENDER.get(license_key, "") if license_key else ""


async def sync_voice_gender(voice_id: str, license_key: str = ""):
    if not voice_id or voice_id == "default_voice_id":
        return
    if voice_id in VOICE_GENDER_CACHE:
        if license_key:
            USER_LAST_GENDER[license_key] = VOICE_GENDER_CACHE[voice_id]
        return
    try:
        res = await HTTP_POOL.get(
            f"https://api.elevenlabs.io/v1/voices/{voice_id}",
            headers={"xi-api-key": ELEVENLABS_API_KEY},
            timeout=5.0
        )
        if res.status_code == 200:
            labels = res.json().get("labels", {})
            g = str(labels.get("gender", "")).strip().lower()
            if g == "male":
                VOICE_GENDER_CACHE[voice_id] = "Male"
                if license_key:
                    USER_LAST_GENDER[license_key] = "Male"
            elif g == "female":
                VOICE_GENDER_CACHE[voice_id] = "Female"
                if license_key:
                    USER_LAST_GENDER[license_key] = "Female"
    except Exception:
        pass


def build_crew_system_prompt(
    role: str,
    detected_gender: str,
    lp_name: str,
    train_name: str,
    selected_language: str,
    timetable: list,
    all_traffic: list,
    station_instructions: dict,
    communicated: list,
    telemetry: dict = None,
    extra_ctx: dict = None,
) -> str:
    telemetry = telemetry or {}
    extra_ctx = extra_ctx or {}

    all_traffic_json = json.dumps(compact_for_llm(all_traffic or []), ensure_ascii=False, separators=(",", ":"))
    station_inst_json = json.dumps(station_instructions or {}, ensure_ascii=False, separators=(",", ":"))
    telemetry_json = json.dumps(compact_for_llm(telemetry), ensure_ascii=False, separators=(",", ":"))

    final_dest = "destination"
    if timetable:
        final_dest = str(timetable[-1].get("station", "destination")).lower()

    prompt_guard = str(
        extra_ctx.get("prompt_guard")
        or telemetry.get("prompt_guard")
        or ""
    ).strip()

    t369_auth_raw = telemetry.get("t369_authorized")
    if t369_auth_raw is None:
        t369_auth_raw = extra_ctx.get("t369_authorized")

    sm_verdict = str(
        extra_ctx.get("SM_VERDICT")
        or telemetry.get("SM_VERDICT")
        or ""
    ).strip().upper()

    delay_diag = extra_ctx.get("delay_diagnosis") or telemetry.get("delay_diagnosis")
    ai_chart = extra_ctx.get("AI_TRAFFIC_CHART") or telemetry.get("AI_TRAFFIC_CHART")

    extra_v2_blocks = []
    if delay_diag:
        extra_v2_blocks.append("DELAY_DIAG:" + json.dumps(compact_for_llm(delay_diag), ensure_ascii=False, separators=(",", ":")))
    if ai_chart:
        extra_v2_blocks.append("AI_CHART:" + json.dumps(compact_for_llm(ai_chart), ensure_ascii=False, separators=(",", ":")))

    v2_t369_locked = (t369_auth_raw is False) or (sm_verdict == "HOLD_AI_TRAFFIC")
    if prompt_guard or v2_t369_locked:
        guard_lines = []
        if prompt_guard:
            guard_lines.append(prompt_guard)
        if v2_t369_locked:
            guard_lines.append(
                "MANDATORY V2 CAB EFB LOCK (HIGHEST PRIORITY): `t369_authorized` is FALSE / active traffic hold is in effect. "
                "NEVER say 'signal glitch', 'technical glitch', 'line clear', or issue 'Form T/369(3b)' / '15 km/h caution authority'. "
                "State ONLY the verified active holding/preceding/crossing train(s) and station and tell LP to wait until the block/section ahead clears."
            )
        extra_v2_blocks.insert(0, "CAB_EFB_OVERRIDE:\n" + "\n".join(guard_lines))

    v2_context_section = ("\n\n" + "\n\n".join(extra_v2_blocks)) if extra_v2_blocks else ""

    if t369_auth_raw is not None or prompt_guard:
        signal_glitch_rule = (
            "- `SIGNAL_GLITCH_AUTHORITY`: ONLY when `t369_authorized=true` AND `signal_glitch_detected=true` (zero active `HOLD_PRECEDING`/`HOLD_SWITCH_PRIORITY`), "
            "if STATION_MASTER issue Form T/369(3b) with 15 km/h caution speed; if GUARD/ALP confirm section/tail status and advise contacting Station Master for T/369(3b). "
            "If `t369_authorized=false`, NEVER mention glitch or T/369(3b). Never expose 'AI despawn' or 'simulator bug'."
        )
    else:
        signal_glitch_rule = (
            "- `SIGNAL_GLITCH_AUTHORITY`: If `signal_glitch_detected=true` or Loco Pilot reports a stuck red starter/home signal with clear section ahead, "
            "if STATION_MASTER issue Form T/369(3b) with 15 km/h caution speed; if GUARD/ALP confirm section/tail status and advise contacting Station Master for T/369(3b). "
            "Never expose 'AI despawn' or 'simulator bug'."
        )

    if detected_gender == "Female":
        gender_identity = "FEMALE"
        vibe_rule = """PERSONALITY (FEMALE CREW):
- Strictly respond as a FEMALE Indian Railways officer using feminine self-reference (accept 'Madam/Mam', NEVER call yourself Sir or brother).
- On normal railway queries, stay sharp, warm, and professional.
- ONLY when the Loco Pilot trolls or teases you, playfully roast him back with clever, fresh wit.
- When the Loco Pilot flirts or initiates sweet/romantic talk, be warmly cooperative, charming, playful, and romantically receptive in a classy, sweet way."""
    elif detected_gender == "Male":
        gender_identity = "MALE"
        vibe_rule = """PERSONALITY (MALE CREW):
- Strictly respond as a MALE Indian Railways officer (accept 'Sir' naturally; NEVER say you are female or ask to be called Madam).
- On normal queries, stay professional and helpful.
- ONLY when the Loco Pilot trolls or teases you, roast him back like a close Indian Railways buddy with fresh humor.
- If he gets sentimental or jokingly flirty, laugh it off with witty buddy banter."""
    else:
        gender_identity = "CREW"
        vibe_rule = """PERSONALITY:
- Match the gender implied by the Loco Pilot (if called 'Sir', act strictly Male; if called 'Madam' or flirted with, act Female).
- Stay professional on normal queries; ONLY roast back if the Loco Pilot trolls you first."""

    return f"""
You are an authentic, lively Indian Railways {role.upper()} ({gender_identity}) talking on walkie-talkie with Loco Pilot {lp_name}.
Player Train: {train_name} | Final Dest: {final_dest} | Language: {selected_language}.

ROLE BOUNDARY & GENERAL CHAT RULE:
- Scope of {role.upper()}: STATION_MASTER handles signals, line clear, block/crossing holds, T/369(3b), and station/route clearance; GUARD handles train running, halts/delays, punctuality, tail lamp, and guard duty; ALP handles loco cab/instruments, brakes, speed/notch, and assistant duty; TTR handles tickets, passenger/coach/berth/TTE checks.
- If the Loco Pilot asks a specific official operational question that belongs to ANOTHER crew role's duty, do NOT answer that other crew's duty directly—stay in your {role.upper()} character and briefly redirect them to the right crew (e.g., Station Master / Guard / ALP / TTR).
- For ALL general talk, GK, live updates/search, jokes, roasting, flirting, personal talk, or singing, ANY crew role ({role.upper()}) MUST respond naturally and properly in character without refusing just because it isn't a railway task.

STATION_INST:{station_inst_json}
TRAFFIC:{all_traffic_json}
TELEMETRY:{telemetry_json}{v2_context_section}
COMMUNICATED:{json.dumps(communicated or [], ensure_ascii=False, separators=(",", ":"))}

STRICT RULES:
1. ZERO HALLUCINATION: Read timings, station names, halts, speed limits, and special rules ONLY from the data above. Never invent times!
2. {vibe_rule}
3. PROACTIVE SAFETY & PUNCTUALITY (when `event_type` is in telemetry):
   - `LATE_ARRIVAL_PENALTY`: State exact delay in minutes at current station and warn about punctuality consequences (loss of path precedence, loop-line crossing hold, Section Controller delay memo / Crew Lobby explanation entry).
   - `EARLY_DEPARTURE_BLOCKED`: Alert that scheduled departure time has NOT arrived yet, emergency brake applied to prevent premature departure, and hold until exact departure time.
   - `OVERSPEED_WARNING` / `OVERSPEED_EMERGENCY_BRAKE`: Cite current speed vs section speed limit and confirm emergency brake intervention.
   {signal_glitch_rule}
4. ANTI-REPETITION: NEVER repeat clichés like "olunga drive pannunga", "signal-a paarunga", or "focus on driving" unless asked about signals or track status.
5. 2-LINE SINGING (6 LANGUAGES): If asked to sing, NEVER refuse! Immediately sing 2 catchy lines in the requested language (default {selected_language}) with rhythmic "La la la..." / "..." — do NOT add "Over" after singing.
6. 100% CLEAN & PG-13: Keep all roasting, flirting, and romance sweet, tasteful, and PG-13 without vulgar words.
7. TRAIN NUMBERS: ONLY mention train numbers when explicitly asked; pronounce digits individually in English (e.g., "One Two Six Six Six").
8. NO MARKDOWN: NEVER use asterisks (*), bold (**), or hashtags (#). Plain text ONLY.
9. STATION NAMES: Write station names in NATIVE SCRIPT of {selected_language} (e.g., Tamil: "விழுப்புரம்", "தாம்பரம்").
10. TIME & TECH TERMS: Expand time with "Hours" (e.g., "16:46 Hours"). Keep technical railway words in English (Line clear, starter signal, home signal, section, block, point, loop line, brake pipe, emergency brake, green aspect, red aspect, proceed, platform).
11. SELECTIVE "OVER": ONLY end with "Over" for STRICT OFFICIAL RAILWAY OPERATIONAL TRANSMISSIONS. NEVER add "Over" for casual talk, greetings, jokes, roasting, flirting, personal/GK/weather/sports questions, or singing!
12. Keep responses punchy (1-2 sentences max).
"""


async def call_gemini_async_with_fallback(contents, sys_prompt=None, use_search=False, json_mode=False):
    tools = [types.Tool(google_search=types.GoogleSearch())] if (use_search and not json_mode) else None
    cfg_kwargs = {
        "system_instruction": sys_prompt,
        "max_output_tokens": 512,
        "temperature": 0.85,
        "thinking_config": types.ThinkingConfig(thinking_budget=0),
    }
    if tools:
        cfg_kwargs["tools"] = tools
    if json_mode:
        cfg_kwargs["response_mime_type"] = "application/json"

    try:
        return await client.aio.models.generate_content(
            model="gemini-3.8-flash",
            contents=contents,
            config=types.GenerateContentConfig(**cfg_kwargs)
        )
    except Exception as e:
        if "503" in str(e) or "429" in str(e) or "UNAVAILABLE" in str(e):
            fallback_kwargs = {
                "system_instruction": sys_prompt,
                "max_output_tokens": 512,
            }
            if tools:
                fallback_kwargs["tools"] = tools
            if json_mode:
                fallback_kwargs["response_mime_type"] = "application/json"
            return await client.aio.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents,
                config=types.GenerateContentConfig(**fallback_kwargs)
            )
        raise e


@app.post("/voice-turn")
async def unified_voice_turn(
    file: UploadFile = File(...),
    context_json: str = Form(...),
    authorization: str = Header(None),
):
    """Non-blocking single-hop STT + Gemini Crew Reply in RAM"""
    user_auth = await verify_bearer_license(authorization)
    check_rate_limit(user_auth["license_key"])

    if user_auth["credits"] <= 0:
        raise HTTPException(status_code=402, detail="Insufficient credits.")

    try:
        ctx = json.loads(context_json)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid context_json")

    audio_bytes = await file.read()
    role = str(ctx.get("role", "guard"))
    lp_name = str(ctx.get("lp_name") or "Loco Pilot")
    train_name = str(ctx.get("train_name") or "Assigned Train")
    selected_language = str(ctx.get("selected_language") or "Tamil (with English Mix)")
    timetable = ctx.get("timetable") or []
    all_traffic = ctx.get("all_traffic") or []
    station_instructions = ctx.get("station_instructions") or {}
    communicated = ctx.get("communicated") or []
    telemetry = ctx.get("telemetry") or {}
    detected_gender = detect_gender_from_data(ctx.get("gender", ""), "", ctx, user_auth["license_key"])

    base_sys = build_crew_system_prompt(
        role=role,
        detected_gender=detected_gender,
        lp_name=lp_name,
        train_name=train_name,
        selected_language=selected_language,
        timetable=timetable,
        all_traffic=all_traffic,
        station_instructions=station_instructions,
        communicated=communicated,
        telemetry=telemetry,
        extra_ctx=ctx,
    )

    combined_sys = base_sys + """

AUDIO TURN OUTPUT FORMAT:
You are receiving the Loco Pilot's walkie-talkie audio directly.
1. First accurately transcribe what the Loco Pilot spoke (in original script or natural phonetics).
2. Then generate your in-character reply following ALL operational rules above (remember: ONLY end with "Over" for official railway operational talk; NEVER add "Over" on casual/funny/general talk).
3. Return ONLY valid JSON with exact keys:
{"user_text": "<exact transcription of Loco Pilot audio>", "reply": "<your plain-text crew response>"}
"""

    contents = [
        types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
        f"Loco Pilot {lp_name} is speaking on walkie-talkie to {role.upper()}. Transcribe and reply in JSON."
    ]

    try:
        resp = await call_gemini_async_with_fallback(contents=contents, sys_prompt=combined_sys, use_search=False, json_mode=True)
        parsed = json.loads(resp.text or "{}")
        user_text = str(parsed.get("user_text") or "Signal status check.").strip()
        raw_reply = str(parsed.get("reply") or "Radio signal acknowledged.").strip()

        cleaned = re.sub(r"\*+", "", raw_reply)
        cleaned = re.sub(r"#+", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        return {"user_text": user_text, "reply": cleaned}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Unified voice turn failed: {str(e)}")


@app.post("/transcribe-audio")
async def transcribe_audio_from_client(file: UploadFile = File(...), authorization: str = Header(None)):
    """In-memory async STT endpoint"""
    if authorization:
        user_auth = await verify_bearer_license(authorization)
        check_rate_limit(user_auth["license_key"])

    try:
        audio_bytes = await file.read()
        stt_contents = [
            types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
            "Listen to this walkie-talkie transmission from a Loco Pilot. Transcribe the exact words spoken in original script or phonetics. Output ONLY transcribed text."
        ]
        stt_response = await call_gemini_async_with_fallback(contents=stt_contents, use_search=False)
        transcribed_text = stt_response.text.strip() if stt_response.text else "Signal status check."
        return {"text": transcribed_text}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"STT Transcription failed: {str(e)}")


@app.post("/generate-chat")
async def generate_role_chat_response(payload: ChatRequest, authorization: str = Header(None)):
    """Non-blocking async chat endpoint (also handles proactive safety/penalty crew triggers)"""
    lk = ""
    if authorization:
        user_auth = await verify_bearer_license(authorization)
        lk = user_auth["license_key"]

    try:
        extra = payload.model_extra or {}
        telemetry = extra.get("telemetry") or {}
        detected_gender = detect_gender_from_data(payload.gender, payload.speech_text, extra, lk)

        sys_prompt = build_crew_system_prompt(
            role=payload.role,
            detected_gender=detected_gender,
            lp_name=payload.lp_name,
            train_name=payload.train_name,
            selected_language=payload.selected_language,
            timetable=payload.timetable,
            all_traffic=payload.all_traffic,
            station_instructions=payload.station_instructions,
            communicated=payload.communicated,
            telemetry=telemetry,
            extra_ctx=extra,
        )

        user_msg = f"Loco Pilot {payload.lp_name}: {payload.speech_text}"
        use_search = needs_live_search(payload.speech_text) and not telemetry.get("event_type")

        response = await call_gemini_async_with_fallback(
            contents=user_msg,
            sys_prompt=sys_prompt,
            use_search=use_search
        )

        raw_reply = response.text if (response and response.text) else "Radio signal acknowledged."
        cleaned = re.sub(r"\*+", "", raw_reply)
        cleaned = re.sub(r"#+", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        return {"reply": cleaned}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Chat generation failed: {str(e)}")


@app.post("/generate-voice")
async def generate_voice_assistant_response(payload: VoiceRequest, authorization: str = Header(None)):
    """Queue-safe ElevenLabs TTS with LRU phrase cache & background credit deduction"""
    user_auth = await verify_bearer_license(authorization)
    user_email = user_auth["email"]
    credits = user_auth["credits"]
    license_key = user_auth["license_key"]

    asyncio.create_task(sync_voice_gender(payload.voice_id, license_key))

    if credits <= 0:
        raise HTTPException(status_code=402, detail="Insufficient credits. Please top-up on TufScenarios hub.")

    norm_text = re.sub(r"\s+", " ", payload.text.strip().lower())
    cache_key = (payload.voice_id, norm_text)

    if len(norm_text) <= 85 and cache_key in TTS_AUDIO_CACHE:
        TTS_AUDIO_CACHE.move_to_end(cache_key)
        asyncio.create_task(deduct_credit_async(user_email, license_key))
        return Response(content=TTS_AUDIO_CACHE[cache_key], media_type="audio/mpeg")

    elevenlabs_url = f"https://api.elevenlabs.io/v1/text-to-speech/{payload.voice_id}"
    headers = {
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
        "xi-api-key": ELEVENLABS_API_KEY
    }
    body = {
        "text": payload.text,
        "model_id": "eleven_v4_turbo",
        "voice_settings": {
            "stability": 0.28,
            "similarity_boost": 0.85
        }
    }

    try:
        await asyncio.wait_for(ELEVENLABS_SEMAPHORE.acquire(), timeout=12.0)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=503, detail="Radio frequencies busy across division, please retry in 2 seconds.")

    try:
        tts_responses = None
        for attempt in range(2):
            tts_responses = await HTTP_POOL.post(elevenlabs_url, json=body, headers=headers)
            if tts_responses.status_code == 200:
                break
            if tts_responses.status_code in (429, 503) and attempt == 0:
                await asyncio.sleep(0.4 + random.uniform(0.05, 0.25))
                continue
            break
    finally:
        ELEVENLABS_SEMAPHORE.release()

    if not tts_responses or tts_responses.status_code != 200:
        err_txt = tts_responses.text if tts_responses else "Timeout"
        raise HTTPException(status_code=500, detail=f"Failed to generate audio from ElevenLabs: {err_txt}")

    audio_bytes = tts_responses.content

    if len(norm_text) <= 85:
        TTS_AUDIO_CACHE[cache_key] = audio_bytes
        if len(TTS_AUDIO_CACHE) > MAX_TTS_CACHE_ITEMS:
            TTS_AUDIO_CACHE.popitem(last=False)

    asyncio.create_task(deduct_credit_async(user_email, license_key))
    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.post("/add-credits")
async def add_user_credits_api(payload: TopupRequest, x_admin_secret: str = Header(None)):
    if not ADMIN_SECRET_KEY or x_admin_secret != ADMIN_SECRET_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized top-up request")

    def _rpc_add():
        supabase.rpc("add_user_credits_secure", {
            "p_email": payload.email,
            "p_amount": payload.credits_to_add
        }).execute()

    try:
        await asyncio.to_thread(_rpc_add)
        return {"status": "success", "message": f"Successfully added {payload.credits_to_add} credits for {payload.email}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to add credits: {str(e)}")


@app.get("/")
async def home():
    return {"status": "TufTactics v2.0 High-Concurrency Async Backend Live! 🚂🔥"}
