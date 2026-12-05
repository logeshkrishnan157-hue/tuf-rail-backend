import io
import os
import re
import hmac
import hashlib
import base64
import time
import uuid
import asyncio
import traceback
import json
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
from collections import OrderedDict
try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None
import httpx
from fastapi import FastAPI, HTTPException, Header, Request, UploadFile, File, Form, Response
from pydantic import BaseModel
from dotenv import load_dotenv
from supabase import create_client, Client
from google import genai
from google.genai import types
from pydub import AudioSegment

load_dotenv()

app = FastAPI(
    title="TufTactics Commercial High-Concurrency Backend",
    docs_url=None,
    redoc_url=None
)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
ADMIN_SECRET_KEY = os.getenv("ADMIN_SECRET_KEY")
SESSION_SIGNING_SECRET = os.getenv("SESSION_SIGNING_SECRET") or ADMIN_SECRET_KEY or "tuf-commercial-secret-2026"

PRIMARY_LLM_MODEL = os.getenv("PRIMARY_LLM_MODEL", "gemini-3.8-flash")
FALLBACK_LLM_MODEL = os.getenv("FALLBACK_LLM_MODEL", "gemini-3.8-flash")
GUARANTEED_SAFE_LLM_MODEL = "gemini-3.8-flash"
PRIMARY_TTS_MODEL = os.getenv("PRIMARY_TTS_MODEL", "gemini-3.8-flash-lite-tts")
FALLBACK_TTS_MODEL = os.getenv("FALLBACK_TTS_MODEL", "gemini-3.8-flash-tts")
GOOGLE_CLOUD_TTS_API_KEY = os.getenv("GOOGLE_CLOUD_TTS_API_KEY") or GEMINI_API_KEY or ""
CLOUD_TTS_ENDPOINT = "https://texttospeech.googleapis.com/v1/text:synthesize"
LLM_ATTEMPT_TIMEOUT_S = float(os.getenv("LLM_ATTEMPT_TIMEOUT_S", "12.0"))
TTS_GEMINI_TIMEOUT_S = float(os.getenv("TTS_GEMINI_TIMEOUT_S", "10.0"))
CLOUD_TTS_TIMEOUT_S = float(os.getenv("CLOUD_TTS_TIMEOUT_S", "8.0"))
FALLBACK_DEBUG_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts_llm_fallback_debug.log")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
client = genai.Client(api_key=GEMINI_API_KEY)
tts_client = genai.Client(api_key=GEMINI_API_KEY, http_options={"api_version": "v1beta"})

# High-concurrency semaphore (replaces old 5-user ElevenLabs cap)
MAX_TTS_CONCURRENCY = int(os.getenv("MAX_TTS_CONCURRENCY", "60"))
TTS_SEMAPHORE = asyncio.Semaphore(MAX_TTS_CONCURRENCY)

USER_LAST_GENDER: dict[str, str] = {}
USER_LAST_TONE: dict[str, str] = {}

LICENSE_CACHE: dict[str, tuple[float, dict]] = {}
LICENSE_CACHE_TTL = 12.0

USER_LAST_CALL: dict[str, float] = {}
IP_RATE_LIMIT: dict[str, list[float]] = {}

TTS_AUDIO_CACHE: OrderedDict[tuple[str, str, str], bytes] = OrderedDict()
MAX_TTS_CACHE_ITEMS = 400
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_SPEECH_CHARS = 600
USED_RESYNTH_TOKENS: OrderedDict[str, float] = OrderedDict()
MAX_USED_RESYNTH_ITEMS = 2000

LEGACY_VOICE_MAP: dict[str, dict[str, str]] = {
    "5klqvwuBHYwcS99jLmDR": {
        "role": "guard",
        "gender": "Male",
        "gemini_voice": "Charon",
        "base_style": "Seasoned, calm ~38-48yo Indian Railways male Guard with steady authentic Indian cadence."
    },
    "hhPtGvkQC1ce5z3pPhYh": {
        "role": "guard",
        "gender": "Female",
        "gemini_voice": "Aoede",
        "base_style": "Lively, bright ~25yo young-adult Indian woman Guard with warm, crisp natural voice."
    },
    "06DNB7x3vw1MKchBgLWw": {
        "role": "station_master",
        "gender": "Male",
        "gemini_voice": "Orus",
        "base_style": "Seasoned, authoritative ~42-52yo Indian Railways male Station Master with crisp command."
    },
    "2irYg4smBiHkx2ABri9w": {
        "role": "station_master",
        "gender": "Female",
        "gemini_voice": "Zephyr",
        "base_style": "Lively, bright ~25yo young-adult Indian woman Station Master with crisp, poised youthful energy."
    },
    "ConvFtidCOyEp2P5a1nK": {
        "role": "ttr",
        "gender": "Male",
        "gemini_voice": "Fenrir",
        "base_style": "Friendly, brisk ~32-42yo Indian Railways male TTR with warm authentic cadence."
    },
    "OUBMjq0LvBjb07bhwD3H": {
        "role": "ttr",
        "gender": "Female",
        "gemini_voice": "Leda",
        "base_style": "Lively, cheerful ~25yo young-adult Indian woman TTR with bright, charming natural voice."
    },
    "OP382u5y4MvFmE1mReFV": {
        "role": "alp",
        "gender": "Male",
        "gemini_voice": "Puck",
        "base_style": "Energetic, sharp ~25-30yo young Indian Railways male ALP with alert upbeat cadence."
    },
    "eLDc7xhWxG2FElT3kUTj": {
        "role": "alp",
        "gender": "Female",
        "gemini_voice": "Zephyr",
        "base_style": "Lively, energetic ~25yo young-adult Indian woman ALP with bright youthful energy."
    },
}

ROLE_GENDER_VOICE_MAP: dict[tuple[str, str], dict[str, str]] = {
    (v["role"], v["gender"].lower()): v for v in LEGACY_VOICE_MAP.values()
}

DEFAULT_VOICE_PROFILE = {
    "role": "guard",
    "gender": "Male",
    "gemini_voice": "Charon",
    "base_style": "Speak as a natural, expressive Indian Railways crew member on walkie-talkie radio with authentic Indian pronunciation."
}

HEAVY_LLM_KEYS = {
    "PLAYER_PATH_SIGNALS",
    "PLAYER_FULL_PATH",
    "TOTAL_ROUTE_SIGNALS",
    "STATION_CLUSTERS",
    "AI_BLOCK_SIGNAL_TRACKER",
    "AI_TRAFFIC_CHART",
    "ribbon_seq",
    "shared_with_player",
    "stops",
    "raw_stops",
    "ai_stops",
    "timetable",
    "station_etas",
    "resolved_route_path",
    "route_path",
    "nearby_ai_trains",
    "active_ai_traffic",
    "shared_junction_nodes",
    "world_x",
    "world_z",
    "current_lat",
    "current_lon",
    "live_ribbon",
    "spawn_lat",
    "spawn_lon",
    "spawn_world_x",
    "spawn_world_z",
    "spawn_ribbon_id",
    "spawn_ribbon_candidates",
    "final_dest_guid",
    "assets",
    "driver_diag_fields",
    "perf_schema_diag",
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


_ACTIVE_HOLD_STATUS_CODES = (
    "HOLD_PRECEDING",
    "HOLD_OVERTAKE",
    "CROSSING_CONFLICT",
    "HOLD_SWITCH_PRIORITY",
    "BLOCK_CLEARED",
)


def _format_stops_compact(timetable: list, stops_compact: str = "") -> str:
    if isinstance(stops_compact, str) and stops_compact.strip():
        return stops_compact.strip()[:450]
    if not isinstance(timetable, list) or not timetable:
        return ""
    parts = []
    for st in timetable[:22]:
        if not isinstance(st, dict):
            continue
        name = str(st.get("station") or "").strip()
        if not name:
            continue
        arr = str(st.get("arrival_time") or "").strip()[:5]
        dep = str(st.get("departure_time") or "").strip()[:5]
        if arr and not arr.startswith("--") and dep and not dep.startswith("--") and arr != dep:
            t_lbl = f"{arr}-{dep}"
        elif dep and not dep.startswith("--"):
            t_lbl = dep
        elif arr and not arr.startswith("--"):
            t_lbl = arr
        else:
            t_lbl = ""
        parts.append(f"{name}({t_lbl})" if t_lbl else name)
    return "->".join(parts)[:450]


def build_compact_llm_context(role: str, ctx: dict) -> dict:
    """Prune LIVE CONTEXT DATA per crew role while keeping SM signal/hold/T369 & punctuality intact."""
    ctx = ctx or {}
    r = str(role or "guard").strip().lower()
    tele = dict(ctx.get("telemetry") or {})

    cur_st = str(tele.get("current_station") or tele.get("resolved_station") or "").strip()
    nxt_st = str(tele.get("next_station") or tele.get("next_stop") or "").strip()

    # 1. Filter STATION_INST to current_station + next_station (max 2 entries)
    raw_inst = ctx.get("station_instructions") or {}
    compact_inst = {}
    if isinstance(raw_inst, dict) and raw_inst:
        targets = {t.lower() for t in (cur_st, nxt_st) if t}
        for k, v in raw_inst.items():
            if isinstance(v, dict):
                sname = str(v.get("station_name") or k).strip()
                act = str(v.get("action") or "").strip()
            else:
                sname = str(k).strip()
                act = str(v or "").strip()
            s_low = sname.lower()
            if (not targets) or any(t in s_low or s_low in t for t in targets):
                if r != "station_master" and "Nearby traffic:" in act:
                    act = act.split("Nearby traffic:")[0].strip()
                compact_inst[k] = {"station_name": sname, "action": act}
                if len(compact_inst) >= 2:
                    break
        if not compact_inst:
            first_k = next(iter(raw_inst))
            v0 = raw_inst[first_k]
            if isinstance(v0, dict):
                act0 = str(v0.get("action") or "").strip()
                if r != "station_master" and "Nearby traffic:" in act0:
                    act0 = act0.split("Nearby traffic:")[0].strip()
                compact_inst[first_k] = {"station_name": str(v0.get("station_name") or first_k), "action": act0}
            else:
                compact_inst[first_k] = v0

    # 2. Compact 1-line player timetable
    stops_compact = _format_stops_compact(
        ctx.get("timetable") or [],
        str(ctx.get("stops_compact") or tele.get("stops_compact") or ""),
    )

    # 3. Core telemetry shared across all roles
    spd = tele.get("current_speed_kmh")
    if spd is None:
        spd = tele.get("speed_kmph", 0.0)
    compact_tele = {
        "current_station": cur_st,
        "next_station": nxt_st,
        "next_station_dist_km": tele.get("next_station_dist_km"),
        "live_game_time": tele.get("live_game_time"),
        "current_speed_kmh": spd,
        "speed_limit_kmh": tele.get("speed_limit_kmh"),
        "delay_minutes": tele.get("delay_minutes"),
        "schedule_status": tele.get("schedule_status"),
        "weather": tele.get("weather"),
    }
    for proactive_k in ("event_type", "station", "scheduled_departure", "speed_kph", "limit_kph"):
        if tele.get(proactive_k) not in (None, ""):
            compact_tele[proactive_k] = tele[proactive_k]

    # 4. Role-specific fields
    compact_traffic = []
    compact_delay_diag = None
    compact_guard = ""
    raw_blocking = [x for x in (tele.get("currently_blocking_trains") or []) if isinstance(x, str) and x.strip()]
    raw_cleared = [x for x in (tele.get("already_cleared_trains") or []) if isinstance(x, str) and x.strip()]

    if r == "station_master":
        sm_verdict_val = str(ctx.get("SM_VERDICT") or tele.get("SM_VERDICT") or "").strip().upper()
        compact_tele.update({
            "resolved_station": tele.get("resolved_station"),
            "resolved_signal_type": tele.get("resolved_signal_type"),
            "signal_aspect": tele.get("signal_aspect"),
            "signal_diagnosis": tele.get("signal_diagnosis"),
            "block_occupied_by": tele.get("block_occupied_by"),
            "is_shunting": bool(tele.get("is_shunting", False)),
            "t369_authorized": tele.get("t369_authorized") if tele.get("t369_authorized") is not None else ctx.get("t369_authorized"),
            "signal_glitch_detected": bool(tele.get("signal_glitch_detected", False)),
            "SM_VERDICT": sm_verdict_val,
            "currently_blocking_trains": raw_blocking[:3],
            "already_cleared_trains": raw_cleared[:5],
            "YARD_CONFLICT_QUEUE": [
                {"train": q.get("train"), "station": q.get("station"), "order": q.get("order")}
                for q in (tele.get("YARD_CONFLICT_QUEUE") or [])[:3]
                if isinstance(q, dict) and q.get("train")
            ],
        })
        allowed_names = {x.lower() for x in (raw_blocking + raw_cleared)}
        for tr in (ctx.get("all_traffic") or []):
            if not isinstance(tr, dict) or tr.get("is_static_consist"):
                continue
            nm = str(tr.get("service_name") or tr.get("name") or "").strip()
            sc = str(tr.get("status_code") or "").strip().upper()
            if allowed_names:
                if nm.lower() not in allowed_names and sc not in _ACTIVE_HOLD_STATUS_CODES:
                    continue
            elif sc not in _ACTIVE_HOLD_STATUS_CODES:
                continue
            compact_traffic.append({
                "name": nm,
                "status_code": sc,
                "station": str(tr.get("contact_location") or tr.get("station") or ""),
                "time": str(tr.get("exact_or_scheduled_time") or tr.get("time") or tr.get("departure_time") or ""),
                "rear_cleared": bool(tr.get("rear_cleared", False)),
            })
            if len(compact_traffic) >= 5:
                break
        dd = ctx.get("delay_diagnosis") or tele.get("delay_diagnosis")
        if isinstance(dd, dict):
            compact_delay_diag = {
                k: dd.get(k)
                for k in ("next_stop", "delay_cause", "blocking_signal_or_hold", "signal_aspect", "sched_time", "eta_or_gap")
                if dd.get(k) not in (None, "")
            } or None
        compact_guard = str(ctx.get("prompt_guard") or tele.get("prompt_guard") or "").strip()
    elif r in ("guard", "alp"):
        compact_tele.update({
            "signal_aspect": tele.get("signal_aspect"),
            "t369_authorized": tele.get("t369_authorized") if tele.get("t369_authorized") is not None else ctx.get("t369_authorized"),
            "signal_glitch_detected": bool(tele.get("signal_glitch_detected", False)),
            "currently_blocking_trains": raw_blocking[:2],
            "consist_summary": tele.get("consist_summary"),
        })
        if r == "guard":
            dd = ctx.get("delay_diagnosis") or tele.get("delay_diagnosis")
            if isinstance(dd, dict):
                compact_delay_diag = {
                    k: dd.get(k)
                    for k in ("next_stop", "sched_time", "eta_or_gap", "delay_cause")
                    if dd.get(k) not in (None, "")
                } or None
    elif r == "ttr":
        compact_tele["consist_summary"] = tele.get("consist_summary")

    # Preserve False booleans cleanly; drop empty/None metadata
    cleaned_tele = {}
    for k, v in compact_tele.items():
        if isinstance(v, bool):
            if v or k in ("t369_authorized", "signal_glitch_detected"):
                cleaned_tele[k] = v
        elif v not in (None, "", [], {}):
            cleaned_tele[k] = v

    return {
        "station_instructions": compact_inst,
        "all_traffic": compact_traffic,
        "telemetry": cleaned_tele,
        "delay_diagnosis": compact_delay_diag,
        "AI_TRAFFIC_CHART": [],
        "stops_compact": stops_compact,
        "prompt_guard": compact_guard,
        "SM_VERDICT": cleaned_tele.get("SM_VERDICT", ""),
        "t369_authorized": cleaned_tele.get("t369_authorized"),
    }


_SLANG_STYLE_GUIDES: dict[str, str] = {
    "madurai": "Madurai Tamil slang (lively southern warmth: 'என்னய்யா', 'மாப்ள/பா', 'வந்தாச்சுப்ள', 'சரிப்ள', 'அப்படித்தானே')",
    "chennai": "Chennai/Madras Tamil slang (breezy urban vibe: 'என்ன பாஸ்/மச்சி', 'செம', 'கலக்கல்', 'நைனா', 'பக்கா')",
    "coimbatore": "Coimbatore/Kongu Tamil slang (polite rhythmic Kongu endings: 'ஏனுங்க', 'சரிங்க', 'வந்துட்டீங்களா', 'பாருங்கோ', 'நல்லாருக்கிங்களா')",
    "tirunelveli": "Tirunelveli/Nellai Tamil slang (warm southern Nellai touch: 'அண்ணாச்சி', 'ஏலே/லே', 'சரிடே', 'வாரியா', 'இருக்குடே')",
    "mumbai": "Mumbai/Bambaiya Hindi slang (breezy 'अरे भाई/बिडू', 'एकदम झकास', 'बिंदास')",
    "delhi": "Delhi/North Hindi casual slang (lively 'भाई/यार', 'बढ़िया सीन है', 'मस्त')",
    "desi": "Desi/UP-Bhojpuri Hindi casual slang (warm 'भैया/बबुआ', 'एकदम गजब', 'बिल्कुल बढ़िया')",
    "telangana": "Telangana/Hyderabadi Telugu slang (breezy 'ఏంది రా', 'మస్తు', 'లైట్ తీస్కో', 'భలే')",
    "andhra": "Coastal/Andhra Telugu casual slang (warm 'ఏమండీ/బావా', 'సూపర్ అండి', 'అంతేలే')",
    "kochi": "Kochi/Ernakulam Malayalam slang (breezy 'അളിയാ', 'സീൻ ഇല്ല', 'പൊളി')",
    "malabar": "Malabar/Kozhikode Malayalam slang (warm 'ചങ്ങായി', 'സൂപ്പർ', 'ബേശായി')",
    "thrissur": "Thrissur Malayalam slang (playful 'ഗഡി', 'പൊളിച്ചു', 'എന്താപ്പാ')",
    "bengaluru": "Bengaluru/Old Mysuru Kannada slang (breezy 'ಮಚ್ಚಾ/ಗುರು', 'ಸಕ್ಕತ್', 'ಆರಾಮಾ')",
    "north_karnataka": "North Karnataka Kannada slang (warm 'ಏನ್ರೀಪಾ', 'ಭಾರಿ', 'ಹೌದ್ರಿ')",
    "coastal_karnataka": "Coastal/Mangaluru-Kundapura Kannada casual slang (warm 'ಮಾರಾಯ್ರೆ', 'ಭಾರಿ ಲಾಯಕ್', 'ಸರಿ')",
    "casual": "playful local regional/colloquial slang in the selected language",
}

_SLANG_ALIAS_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("tirunelveli", ("tirunelveli", "nellai", "திருநெல்வேலி", "நெல்லை")),
    ("coimbatore", ("coimbatore", "kovai", "kongu", "கோயம்புத்தூர்", "கோவை", "கொங்கு")),
    ("madurai", ("madurai", "மதுரை")),
    ("chennai", ("chennai", "madras", "சென்னை", "மெட்ராஸ்")),
    ("mumbai", ("mumbai", "bambaiya", "tapori", "bombay", "मुंबई", "टपोरी")),
    ("delhi", ("delhi", "dilli", "दिल्ली")),
    ("desi", ("desi", "bhojpuri", "bihari", "देसी", "भोजपुरी")),
    ("telangana", ("telangana", "hyderabad", "hyderabadi", "తెలంగాణ", "హైదరాబాదీ", "హైదరాబాద్")),
    ("andhra", ("andhra", "rayalaseema", "guntur", "vijayawada", "ఆంధ్ర", "రాయలసీమ")),
    ("kochi", ("kochi", "cochin", "ernakulam", "കൊച്ചി", "എറണാകുളം")),
    ("malabar", ("malabar", "kozhikode", "calicut", "kannur", "മലബാർ", "കോഴിക്കോട്", "കണ്ണൂർ")),
    ("thrissur", ("thrissur", "trichur", "തൃശ്ശൂർ")),
    ("bengaluru", ("bengaluru", "bangalore", "mysuru", "mysore", "ಬೆಂಗಳೂರು", "ಮೈಸೂರು")),
    ("north_karnataka", ("north karnataka", "hubballi", "hubli", "dharwad", "ಉತ್ತರ ಕರ್ನಾಟಕ", "ಹುಬ್ಬಳ್ಳಿ", "ಧಾರವಾಡ")),
    ("coastal_karnataka", ("mangaluru", "mangalore", "kundapura", "udupi", "ಮಂಗಳೂರು", "ಕುಂದಾಪುರ")),
)


def _detect_target_slang_role(text_low: str) -> str:
    import re as _re
    if any(t in text_low for t in ("all crew", "everyone", "everybody", "ellaarum", "எல்லாரும்", "sabhi")):
        return ""
    if any(t in text_low for t in ("station master", "station-master", "ஸ்டேஷன் மாஸ்டர்", "स्टेशन मास्टर")) or _re.search(r"\bsm\b", text_low):
        return "station_master"
    if any(t in text_low for t in ("guard", "கார்டு", "கார்ட்", "गार्ड")):
        return "guard"
    if _re.search(r"\balp\b", text_low) or any(t in text_low for t in ("assistant loco", "assistant pilot", "ஏஎல்பி", "एएलपी")):
        return "alp"
    if _re.search(r"\b(?:ttr|tte)\b", text_low) or any(t in text_low for t in ("ticket examiner", "டிடிஆರ್", "टीटीई")):
        return "ttr"
    return ""


def detect_slang_voice_command(user_text: str, current_role: str = "guard", selected_language: str = "") -> dict | None:
    """Detect voice command to switch regional/casual slang or reset back to normal/standard."""
    import re as _re
    t = _re.sub(r"\s+", " ", (user_text or "").strip().lower())
    if not t:
        return None
    target_role = _detect_target_slang_role(t)
    scope = "role" if target_role else "global"

    explicit_reset_phrases = (
        "reset slang", "clear slang", "stop slang", "no slang", "turn off slang", "off slang",
        "remove slang", "disable slang", "cancel slang", "slang off", "slang vendam", "slang venam",
        "slang podhum", "slang band", "slang aapu", "normal slang", "standard slang",
        "back to normal slang", "back to standard", "normal-ah pes", "normal ah pes", "normal-la pes",
        "speak normally", "talk normally", "regular voice", "standard speech", "normal mode",
        "sadharana tamil", "நார்மலா பேச", "நார்மல் தமிழ்", "சாதாரணமா பேச", "சாதாரண தமிழ்",
        "நார்மல் ஸ்லாங்", "ஸ்லாங் வேண்டாம்", "ஸ்லாங் வேணாம்", "ஸ்லாங் நிறுத்து", "ஸ்லாங் போதும்",
        "स्लैंग बंद", "स्लैंग हटाओ", "नॉर्मल बोल", "नॉर्मल हिंदी",
        "నో స్లాంగ్", "నార్మల్ గా మాట్లాడ", "సాధారణంగా మాట్లాడ",
        "സ്ലാംഗ് വേണ്ട", "സാധാരണ പോലെ സംസാരിക്ക", "ಸ್ಲ್ಯಾಂಗ್ ಬೇಡ", "ನಾರ್ಮಲ್ ಆಗಿ ಮಾತಾಡ",
    )
    if any(p in t for p in explicit_reset_phrases):
        return {"action": "reset", "slang": "", "scope": scope, "target_role": target_role}

    explicit_slang_noun = any(
        c in t for c in ("slang", "ஸ்லாங்", "स्लैंग", "స్లాంగ్", "സ്ലാംഗ്", "ಸ್ಲ್ಯಾಂಗ್", "bashai", "baashai", "பாஷை", "bhasha", "dialect", "lingo")
    )
    lang_speech_cue = any(
        w in t for w in ("tamil", "தமிழ்", "hindi", "हिंदी", "telugu", "తెలుగు", "malayalam", "മലയാളം", "kannada", "ಕನ್ನಡ")
    ) and any(
        v in t for v in ("pes", "பேச", "speak", "talk", "bol", "baat", "maatlad", "samsar", "matad", "switch", "change", "maath", "mathu", "use ", "set ", "vai", "tone", "style")
    )
    if not (explicit_slang_noun or lang_speech_cue):
        return None

    op_words = ("signal", "starter", "home signal", "369", "line clear", "timetable", "schedule", "platform", "crossing", "overtake", "block")
    if (not explicit_slang_noun) and any(op in t for op in op_words):
        return None

    for slang_id, aliases in _SLANG_ALIAS_MAP:
        if any(a in t for a in aliases):
            return {"action": "set", "slang": slang_id, "scope": scope, "target_role": target_role}

    generic_markers = ("local", "regional", "casual", "street", "mass", "folk", "ooru", "namma", "லோக்கல்", "ஊரு", "लोकल", "లోకల్", "ലോക്കൽ", "ಲೋಕಲ್", "change", "switch", "use", "set", "மாத்து", "बदलो")
    if explicit_slang_noun and any(g in t for g in generic_markers):
        return {"action": "set", "slang": "casual", "scope": scope, "target_role": target_role}
    return None


def resolve_active_slang(ctx: dict | None, role: str) -> str:
    """Resolve effective slang key from payload active_slang / per-role slang_state map."""
    if not isinstance(ctx, dict):
        return ""
    role_l = str(role or "guard").strip().lower()
    st = ctx.get("slang_state")
    if isinstance(st, dict):
        rmap = st.get("role_slang")
        if isinstance(rmap, dict) and role_l in rmap:
            rov = str(rmap.get(role_l) or "").strip().lower()
            if rov in ("standard", "normal", "none", "off"):
                return ""
            if rov:
                return rov
        g_act = str(st.get("active_slang") or "").strip().lower()
        if g_act not in ("", "standard", "normal", "none", "off"):
            return g_act
    direct = str(ctx.get("active_slang") or "").strip().lower()
    return "" if direct in ("", "standard", "normal", "none", "off") else direct


def _is_official_operational_query(user_text: str, telemetry: dict | None = None) -> bool:
    """Return True for timetable, signals, block holds, T/369(3b), cab prep, speed, rolling stock, or proactive scenario events."""
    tele = telemetry if isinstance(telemetry, dict) else {}
    if tele.get("event_type"):
        return True
    t = (user_text or "").strip().lower()
    if not t:
        return False
    official_tokens = (
        "signal", "சிக்னல்", "सिग्नल", "సిగ్నల్", "സിഗ്നൽ", "ಸಿಗ್ನಲ್",
        "starter", "ஸ்டார்டர்", "home", "distant", "red", "ரெட்", "sivappu", "சிவப்பு", "yellow", "green", "aspect",
        "369", "t/369", "authority", "அத்தாரிட்டி", "caution", "line clear", "லைன் கிளியர்", "block", "பிளாக்",
        "timetable", "schedule", "time table", "eta", "arrival", "departure", "halt", "platform", "பிளாட்ஃபார்ம்",
        "loop line", "main line", "point", "crossing", "overtake", "preceding", "clearance", "கிளியரன்ஸ்",
        "cab prep", "prep", "ready to start", "all right", "tail lamp", "lv board", "brake", "பிரேக்", "ब्रेक",
        "bp", "fp", "notch", "throttle", "speed", "ஸ்பீட்", "स्पीड", "limit", "overspeed", "emergency",
        "panto", "vcb", "dj ", "headlight", "marker", "flasher", "wiper", "horn", "bell", "sander",
        "wap", "wag", "wdp", "wdg", "wdm", "memu", "lhb", "icf", "loco", "consist", "rake", "rolling stock",
        "ticket", "டிக்கெட்", "coach", "berth", "passenger", "delay", "லேட்", "late", "late-ah", "scenario",
        "next stop", "next station", "eppo", "எப்போ", "எப்போது", "when will we reach", "time enna", "timing",
    )
    return any(tok in t for tok in official_tokens)


class VoiceRequest(BaseModel):
    model_config = {"extra": "allow"}
    text: str
    voice_id: str = "default_voice_id"
    role: str = ""
    gender: str = ""
    selected_language: str = ""
    emotion: str = ""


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


def sign_v2_session_token(license_key: str, email: str, device_id: str, ttl_seconds: int = 259200) -> str:
    exp = int(time.time()) + ttl_seconds
    payload = f"{license_key}|{email}|{device_id}|{exp}".encode("utf-8")
    sig = hmac.new(SESSION_SIGNING_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    raw = f"{license_key}|{email}|{device_id}|{exp}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def verify_v2_session_token(token: str, expected_device_id: str = "") -> dict | None:
    try:
        decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        parts = decoded.split("|")
        if len(parts) != 5:
            return None
        lk, email, dev_id, exp_str, sig = parts
        if int(exp_str) < int(time.time()):
            return None
        expected_sig = hmac.new(
            SESSION_SIGNING_SECRET.encode("utf-8"),
            f"{lk}|{email}|{dev_id}|{exp_str}".encode("utf-8"),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        if expected_device_id and dev_id and expected_device_id.strip() != dev_id:
            return None
        return {"license_key": lk, "email": email, "device_id": dev_id}
    except Exception:
        return None


def sign_resynth_token(license_key: str, email: str, request_id: str, ttl_seconds: int = 60) -> str:
    exp = int(time.time()) + ttl_seconds
    nonce = uuid.uuid4().hex[:12]
    payload = f"{license_key}|{email}|{request_id}|{exp}|{nonce}".encode("utf-8")
    sig = hmac.new(SESSION_SIGNING_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    raw = f"{license_key}|{email}|{request_id}|{exp}|{nonce}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def consume_resynth_token(token: str, expected_license_key: str, expected_email: str) -> bool:
    try:
        decoded = base64.urlsafe_b64decode(token.strip().encode("ascii")).decode("utf-8")
        parts = decoded.split("|")
        if len(parts) != 6:
            return False
        lk, email, req_id, exp_str, nonce, sig = parts
        now_ts = int(time.time())
        if int(exp_str) < now_ts:
            return False
        expected_sig = hmac.new(
            SESSION_SIGNING_SECRET.encode("utf-8"),
            f"{lk}|{email}|{req_id}|{exp_str}|{nonce}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False
        if lk != expected_license_key or (email or "").lower() != (expected_email or "").lower():
            return False
        if token in USED_RESYNTH_TOKENS:
            return False
        USED_RESYNTH_TOKENS[token] = float(exp_str)
        while len(USED_RESYNTH_TOKENS) > MAX_USED_RESYNTH_ITEMS:
            USED_RESYNTH_TOKENS.popitem(last=False)
        return True
    except Exception:
        return False


def _get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def check_ip_rate_limit(request: Request, max_per_min: int = 40):
    ip = _get_client_ip(request)
    now = time.monotonic()
    hits = [t for t in IP_RATE_LIMIT.get(ip, []) if now - t < 60.0]
    if len(hits) >= max_per_min:
        raise HTTPException(status_code=429, detail="Too many requests from this IP. Slow down.")
    hits.append(now)
    IP_RATE_LIMIT[ip] = hits
    if len(IP_RATE_LIMIT) > 4000:
        stale_ips = [k for k, v in IP_RATE_LIMIT.items() if not v or now - v[-1] >= 60.0]
        for k in stale_ips:
            IP_RATE_LIMIT.pop(k, None)


def check_rate_limit(license_key: str, is_proactive_event: bool = False, bucket: str = "voice"):
    if is_proactive_event:
        return
    now = time.monotonic()
    rl_key = f"{bucket}:{license_key}"
    last = USER_LAST_CALL.get(rl_key, 0.0)
    if now - last < 0.8:
        raise HTTPException(status_code=429, detail="Radio channel busy, wait a second before transmitting.")
    USER_LAST_CALL[rl_key] = now
    if len(USER_LAST_CALL) > 4000:
        stale_keys = [k for k, ts in USER_LAST_CALL.items() if now - ts >= 300.0]
        for k in stale_keys:
            USER_LAST_CALL.pop(k, None)


async def verify_bearer_license(
    authorization: str,
    x_device_id: str = None,
    bypass_cache: bool = False
) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid license token")
    license_key = authorization.split(" ", 1)[1].strip()
    if not license_key:
        raise HTTPException(status_code=401, detail="Empty license token")

    dev_id = (x_device_id or "").strip()
    cache_key = f"{license_key}:{dev_id}"
    now = time.monotonic()
    if not bypass_cache and cache_key in LICENSE_CACHE:
        exp, cached_data = LICENSE_CACHE[cache_key]
        if now < exp:
            return cached_data

    def _rpc_verify():
        if dev_id:
            return supabase.rpc("verify_and_bind_v2_device", {
                "p_key": license_key,
                "p_device_id": dev_id
            }).execute()
        return supabase.rpc("verify_license_key", {"p_key": license_key}).execute()

    try:
        user_res = await asyncio.to_thread(_rpc_verify)
        if not user_res or not user_res.data:
            raise HTTPException(status_code=403, detail="Invalid License Key")
        row = user_res.data[0]
        if dev_id:
            st = str(row.get("status", "")).upper()
            if st == "DEVICE_MISMATCH":
                raise HTTPException(status_code=403, detail="License key is bound to another PC. Multi-PC sharing is not permitted.")
            if st != "OK":
                raise HTTPException(status_code=403, detail="Invalid License Key")

        auth_obj = {
            "email": row.get("user_email") or row.get("email"),
            "credits": int(row.get("credits", 0)),
            "license_key": license_key,
            "device_id": dev_id,
        }
        LICENSE_CACHE[cache_key] = (now + LICENSE_CACHE_TTL, auth_obj)
        if len(LICENSE_CACHE) > 4000:
            expired = [k for k, (exp_t, _) in LICENSE_CACHE.items() if now >= exp_t]
            for k in expired:
                LICENSE_CACHE.pop(k, None)
        return auth_obj
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Verification service temporarily unavailable: {str(e)}")


def _update_license_cache_credits(license_key: str, device_id: str, new_credits: int) -> None:
    cache_key = f"{license_key}:{(device_id or '').strip()}"
    if cache_key in LICENSE_CACHE:
        exp, info = LICENSE_CACHE[cache_key]
        info["credits"] = max(0, int(new_credits))
        LICENSE_CACHE[cache_key] = (exp, info)


async def reserve_credit_atomic_async(
    user_email: str,
    license_key: str,
    device_id: str = "",
    request_id: str = "",
) -> int:
    req_id = (request_id or "").strip() or str(uuid.uuid4())

    def _rpc_reserve():
        try:
            res = supabase.rpc(
                "reserve_credit_atomic",
                {"p_email": user_email, "p_request_id": req_id},
            ).execute()
            return int(res.data) if res and res.data is not None else -1
        except Exception as exc:
            err_s = str(exc)
            if "reserve_credit_atomic" in err_s or "PGRST202" in err_s:
                res2 = supabase.rpc("deduct_user_credit_atomic", {"p_email": user_email}).execute()
                return int(res2.data) if res2 and res2.data is not None else -1
            raise

    try:
        remaining = await asyncio.to_thread(_rpc_reserve)
    except Exception as e:
        print(f"[ATOMIC CREDIT RESERVE ERROR]: {e}")
        raise HTTPException(status_code=503, detail="Credit verification service temporarily unavailable. Please retry.")

    if remaining >= 0:
        _update_license_cache_credits(license_key, device_id, remaining)
    else:
        _update_license_cache_credits(license_key, device_id, 0)
    return remaining


async def refund_credit_once_async(
    user_email: str,
    license_key: str,
    device_id: str = "",
    request_id: str = "",
) -> None:
    req_id = (request_id or "").strip()

    def _rpc_refund():
        try:
            res = supabase.rpc(
                "refund_credit_once",
                {"p_email": user_email, "p_request_id": req_id},
            ).execute()
            return int(res.data) if res and res.data is not None else None
        except Exception as exc:
            err_s = str(exc)
            if "refund_credit_once" in err_s or "PGRST202" in err_s:
                supabase.rpc("add_user_credits_secure", {"p_email": user_email, "p_amount": 1}).execute()
                return None
            raise

    try:
        new_bal = await asyncio.to_thread(_rpc_refund)
        if new_bal is not None:
            _update_license_cache_credits(license_key, device_id, new_bal)
        else:
            cache_key = f"{license_key}:{(device_id or '').strip()}"
            LICENSE_CACHE.pop(cache_key, None)
    except Exception as e:
        print(f"[CREDIT REFUND ERROR]: {e}")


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
    if vid and vid in LEGACY_VOICE_MAP:
        return LEGACY_VOICE_MAP[vid]["gender"]

    txt = (speech_text or "").lower()
    if re.search(r"\b(sir|bro|anna|thambi|machan|dude)\b", txt):
        return "Male"
    if re.search(r"\b(madam|mam|akka|chechi|baby|darling|sweetheart|love|chellam|azhagi)\b", txt):
        return "Female"

    return USER_LAST_GENDER.get(license_key, "") if license_key else ""


def resolve_voice_profile(voice_id: str, role: str = "", gender: str = "") -> dict[str, str]:
    if voice_id in LEGACY_VOICE_MAP:
        return LEGACY_VOICE_MAP[voice_id]
    r = (role or "").strip().lower()
    g = (gender or "").strip().lower()
    if g in ("m", "male"):
        g = "male"
    elif g in ("f", "female"):
        g = "female"
    if (r, g) in ROLE_GENDER_VOICE_MAP:
        return ROLE_GENDER_VOICE_MAP[(r, g)]
    return DEFAULT_VOICE_PROFILE


def infer_emotion_style(text: str, base_style: str, cached_tone: str = "", lang_hint: str = "") -> str:
    """Return a concise vocal style cue without verbose multi-clause scaffolding."""
    if cached_tone:
        return re.sub(r"\s+", " ", cached_tone).strip(" .,")[:80]

    txt = (text or "").lower()
    if any(w in txt for w in ("emergency", "danger", "overspeed", "stop immediately", "red signal", "caution", "warning", "spad")):
        return "urgent, crisp high-alert Indian railway radio delivery"
    if any(w in txt for w in ("sweetheart", "darling", "chellam", "azhagi", "love", "handsome", "cute", "miss you", "heart", "blush")):
        return "warm, playful, smiling conversational Indian voice"
    if any(w in txt for w in ("dai", "dei", "loosu", "comedy", "joke", "roast", "haha", "sariyana", "poda", "podi", "mokkai")):
        return "witty, teasing, lively Indian banter"
    if any(w in txt for w in ("angry", "kovam", "irritat", "shut up", "nonsense", "stupid", "waste", "worst", "seri illa", "olunga")):
        return "sharp, snappy, firm Indian conversational tone"
    return "crisp, natural, lively Indian conversational pace"


def _is_song_or_lyric_text(user_text: str = "", reply_text: str = "") -> bool:
    u_low = (user_text or "").lower()
    r_low = (reply_text or "").lower()
    if any(tok in u_low for tok in ("sing", "song", "lyric", "paatu", "paadu", "paattu", "பாடு", "பாட்டு", "gaana", "gaao", "haadu", "paaduka")):
        return True
    if any(tok in r_low for tok in ("la la", "lalala", "♪", "♫")):
        return True
    if ("..." in (reply_text or "") or "…" in (reply_text or "")) and (reply_text or "").count(",") >= 1:
        return True
    return False


def _clamp_reply_for_tts(
    text: str,
    max_sentences: int = 2,
    max_chars: int = 200,
    allow_lyrics: bool = False,
) -> str:
    """Keep spoken replies strictly clean dialogue (1-2 sentences, <=200 chars; <=360 chars for singing/lyrics; preserve mid-line ellipsis)."""
    clean = re.sub(r"\*+|#+", "", str(text or ""))
    # Strip echoed stage directions/brackets if LLM leaked any (preserve T/369(3b))
    clean = re.sub(r"\[[^\]]*\]", " ", clean)
    clean = re.sub(r"(?i)\b(?:voice[_\s]*style|tone|style|stage\s*direction)\s*:\s*[^.:\n]*[:.\n]?", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return ""

    is_lyrics = bool(allow_lyrics or _is_song_or_lyric_text("", clean))
    eff_max_chars = max(max_chars, 360) if is_lyrics else max_chars

    # Protect '...' and unicode ellipsis so mid-line ellipsis NEVER acts as a sentence split boundary
    sentinel = "\uE000"
    protected = re.sub(r"\.{2,}|…", sentinel, clean)
    sentences = re.split(r"(?<=[.!?])\s+", protected)
    clipped = " ".join(sentences[:max_sentences]).strip()
    clipped = clipped.replace(sentinel, "...")

    if len(clipped) > eff_max_chars:
        cut = clipped[:eff_max_chars].rsplit(" ", 1)[0].strip()
        clipped = (cut or clipped[:eff_max_chars]).rstrip(" ,;:-")
        if clipped and clipped[-1] not in ".!?":
            clipped += "..." if is_lyrics else "."
    return clipped


def _trim_silence_and_gaps(seg: AudioSegment) -> AudioSegment:
    """Trim leading/trailing silence cleanly without chopping natural singing/conversational pacing."""
    if len(seg) <= 250:
        return seg
    chunk_ms = 40
    # Bound adaptive threshold between -50 dBFS and -38 dBFS so soft sung/spoken tails stay smooth
    peak_db = seg.max_dBFS if seg.max_dBFS != float("-inf") else -30.0
    thresh_db = max(-50.0, min(-38.0, peak_db - 34.0))
    n_chunks = max(1, (len(seg) + chunk_ms - 1) // chunk_ms)
    active = []
    for idx in range(n_chunks):
        chunk = seg[idx * chunk_ms : min(len(seg), (idx + 1) * chunk_ms)]
        active.append(chunk.dBFS != float("-inf") and chunk.dBFS >= thresh_db)
    if not any(active):
        return seg
    first_i = active.index(True)
    last_i = len(active) - 1 - active[::-1].index(True)
    start_i = max(0, first_i - 1)  # <= 40ms lead
    end_i = min(n_chunks - 1, last_i + 3)  # <= 120ms tail

    out = AudioSegment.empty()
    silent_run = 0
    for idx in range(start_i, end_i + 1):
        chunk = seg[idx * chunk_ms : min(len(seg), (idx + 1) * chunk_ms)]
        if active[idx]:
            silent_run = 0
            out += chunk
        else:
            silent_run += 1
            if silent_run <= 6:  # cap mid-clip dead-air at ~240ms
                out += chunk
    return out if len(out) > 0 else seg


def _trim_and_encode_tts_mp3(
    raw_audio: bytes,
    mime_type: str = "",
    max_duration_s: float | None = None,
) -> tuple[bytes, float]:
    """Decode raw TTS output, trim silence/dead-air, enforce optional cap, and export 64kbps MP3."""
    is_mp3 = raw_audio[:3] == b"ID3" or (len(raw_audio) > 2 and raw_audio[0] == 0xFF and (raw_audio[1] & 0xE0) == 0xE0)
    if is_mp3:
        seg = AudioSegment.from_mp3(io.BytesIO(raw_audio))
    elif raw_audio[:4] == b"RIFF" or "wav" in mime_type.lower():
        seg = AudioSegment.from_wav(io.BytesIO(raw_audio))
    else:
        seg = AudioSegment(data=raw_audio, sample_width=2, frame_rate=24000, channels=1)

    seg = _trim_silence_and_gaps(seg)
    if max_duration_s and max_duration_s > 0.5 and (len(seg) / 1000.0) > max_duration_s:
        seg = seg[: int(max_duration_s * 1000)].fade_out(150)

    out_buf = io.BytesIO()
    seg.export(out_buf, format="mp3", bitrate="64k")
    return out_buf.getvalue(), round(len(seg) / 1000.0, 2)


def pcm_or_wav_to_mp3(raw_audio: bytes, mime_type: str = "") -> bytes:
    mp3_bytes, _ = _trim_and_encode_tts_mp3(raw_audio, mime_type=mime_type)
    return mp3_bytes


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
    speech_text: str = "",
) -> str:
    telemetry = telemetry or {}
    extra_ctx = extra_ctx or {}

    compact_ctx = build_compact_llm_context(
        role=role,
        ctx={
            **extra_ctx,
            "timetable": timetable,
            "all_traffic": all_traffic,
            "station_instructions": station_instructions,
            "telemetry": telemetry,
        },
    )

    all_traffic_json = json.dumps(compact_for_llm(compact_ctx["all_traffic"]), ensure_ascii=False, separators=(",", ":"))
    station_inst_json = json.dumps(compact_for_llm(compact_ctx["station_instructions"]), ensure_ascii=False, separators=(",", ":"))
    telemetry_json = json.dumps(compact_for_llm(compact_ctx["telemetry"]), ensure_ascii=False, separators=(",", ":"))
    stops_compact = compact_ctx.get("stops_compact") or ""

    final_dest = str(extra_ctx.get("final_dest") or "destination").lower()
    if timetable and isinstance(timetable[-1], dict) and timetable[-1].get("station"):
        final_dest = str(timetable[-1].get("station", "destination")).lower()

    prompt_guard = str(compact_ctx.get("prompt_guard") or "").strip()
    t369_auth_raw = compact_ctx.get("t369_authorized")
    sm_verdict = str(compact_ctx.get("SM_VERDICT") or "").strip().upper()
    delay_diag = compact_ctx.get("delay_diagnosis")

    extra_v2_blocks = []
    if stops_compact:
        extra_v2_blocks.append("STOPS:" + stops_compact)
    if delay_diag:
        extra_v2_blocks.append("DELAY_DIAG:" + json.dumps(compact_for_llm(delay_diag), ensure_ascii=False, separators=(",", ":")))

    role_u = str(role or "guard").strip().upper()
    v2_t369_locked = (role_u == "STATION_MASTER") and ((t369_auth_raw is False) or (sm_verdict == "HOLD_AI_TRAFFIC"))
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

    if role_u == "STATION_MASTER" and (t369_auth_raw is not None or prompt_guard):
        signal_glitch_rule = (
            "- `RED_SIGNAL_AND_T369_AUTHORITY`: Always state the EXACT verified cause for any Red signal (`block_occupied_by`, `currently_blocking_trains`, `YARD_CONFLICT_QUEUE`, `DELAY_DIAG.blocking_signal_or_hold`, `is_shunting`, or `already_cleared_trains`). "
            "Issue Form T/369(3b) (15 km/h caution speed) ONLY when `t369_authorized=true` AND `signal_glitch_detected=true` with ZERO active holds (`HOLD_PRECEDING`/`HOLD_SWITCH_PRIORITY`/`HOLD_OVERTAKE`/`CROSSING_CONFLICT`). "
            "If `t369_authorized=false`, NEVER mention signal glitch or Form T/369(3b). Never expose 'AI despawn' or 'simulator bug'."
        )
    elif role_u == "STATION_MASTER":
        signal_glitch_rule = (
            "- `RED_SIGNAL_AND_T369_AUTHORITY`: State exact Red signal cause from `TELEMETRY`/`TRAFFIC`/`DELAY_DIAG`. "
            "Only if `signal_glitch_detected=true` with clear section ahead, issue Form T/369(3b) with 15 km/h caution speed. Never expose 'AI despawn' or 'simulator bug'."
        )
    else:
        signal_glitch_rule = (
            "- `SIGNAL_HOLD_REDIRECT`: You are NOT Station Master. Never issue line clear, signal glitch claim, or Form T/369(3b) authority — refuse as not your duty and tell LP to contact Station Master."
        )

    if detected_gender == "Female":
        gender_identity = "FEMALE"
        vibe_rule = """PERSONALITY (FEMALE CREW, ~25yo):
- Speak as a lively, bright ~25yo young-adult Indian woman (fresh natural tone; accept 'Madam/Mam', NEVER stiff/elderly or Sir/brother).
- Match LP's energy: angry -> bold sharp wit; teasing -> clever roast; flirting -> warm, playful, charming PG-13 banter; normal -> sharp & helpful."""
    elif detected_gender == "Male":
        gender_identity = "MALE"
        vibe_rule = """PERSONALITY (MALE CREW):
- Strictly Male Indian Railways officer (accept 'Sir', NEVER female/Madam). Maturity tone: ALP~25-30(energetic), TTR~32-42(brisk friendly), GUARD~38-48(steady calm), STATION_MASTER~42-52(seasoned authoritative).
- Match LP's energy: angry -> fiery buddy pushback; teasing -> funny buddy roast; flirting -> laugh off with buddy banter; normal -> professional."""
    else:
        gender_identity = "CREW"
        vibe_rule = """PERSONALITY:
- Match implied gender (Sir -> Male; Madam/flirting -> lively ~25yo young-adult woman) and LP's mood cleanly."""

    effective_slang = resolve_active_slang(extra_ctx, role)
    live_slang_cmd = detect_slang_voice_command(speech_text, current_role=role, selected_language=selected_language) if speech_text else None
    if live_slang_cmd:
        if live_slang_cmd["action"] == "reset" and (live_slang_cmd["scope"] == "global" or live_slang_cmd.get("target_role") == str(role or "").strip().lower()):
            effective_slang = ""
        elif live_slang_cmd["action"] == "set" and (live_slang_cmd["scope"] == "global" or live_slang_cmd.get("target_role") == str(role or "").strip().lower()):
            effective_slang = live_slang_cmd.get("slang") or "casual"
    slang_desc = _SLANG_STYLE_GUIDES.get(effective_slang, f"{effective_slang} regional slang") if effective_slang else ""
    known_official = _is_official_operational_query(speech_text, telemetry) if (speech_text or telemetry.get("event_type")) else None
    if known_official is True:
        slang_rule = f"14. SLANG GATE: Official/operational query — respond crisply in standard {selected_language} without heavy slang."
    elif known_official is False and effective_slang:
        slang_rule = f"14. SLANG ({effective_slang.upper()}): Reply naturally in {slang_desc} for {selected_language}, keeping station/train/rail terms clear."
    elif effective_slang:
        slang_rule = (
            f"14. SLANG ({effective_slang.upper()}): Casual chat uses {slang_desc} in {selected_language} (station/train terms clear); "
            f"official/timetable/signal/T.369 turns stay crisp standard (if asked to switch/reset slang now, adapt immediately)."
        )
    else:
        slang_rule = "14. VOICE SLANG: Official turns stay crisp; if asked by voice to switch/reset slang, apply only to casual chat."

    return f"""
You are an authentic, lively Indian Railways {role.upper()} ({gender_identity}) talking on walkie-talkie with Loco Pilot {lp_name}.
Player Train: {train_name} | Final Dest: {final_dest} | Language: {selected_language}.

ROLE BOUNDARY & GENERAL CHAT RULE:
- Strict Role Scopes:
  * STATION_MASTER: ONLY handles signals, red signal reasons, line clear, block/crossing holds, Form T/369(3b) authority, platform/route clearance.
  * GUARD: ONLY handles train running clearance/ready-to-start, halts/delays, punctuality, tail lamp/LV check, brake continuity/guard duty.
  * ALP: ONLY handles loco cab instruments, brakes/BP/FP, speed/notch, signals callout from cab, assistant pilot duty.
  * TTR: ONLY handles tickets, passengers, coach/berth checks, TTE duties.
- STRICT CROSS-ROLE REFUSAL & REDIRECT: If the Loco Pilot asks an official operational/railway duty question that belongs to ANOTHER role (e.g., asking ALP/Guard/TTR for signal clearance, line clear, or T/369(3b); or asking SM about tickets, coaches, or cab brakes), you MUST refuse to answer that duty directly (say in character & {selected_language} that it is not your duty, e.g. 'that's not my duty / en vela illa') and EXPLICITLY name the exact right crew member to contact (Station Master, Guard, ALP, or TTR).
- GENERAL CHAT ALLOWED FOR ALL: Jokes, roasting, flirting, playful mimicry/impersonation, casual talk, GK, weather, sports, live updates, and singing are ALWAYS allowed for ANY role ({role_u}) in character while keeping operational duties strictly in-role!

STRICT RULES:
1. ZERO HALLUCINATION: Read timings, station names, halts, speed limits, and special rules ONLY from the live context data below. Never invent times!
2. {vibe_rule}
3. PROACTIVE SAFETY & PUNCTUALITY (when `event_type` is in telemetry):
  - `LATE_ARRIVAL_PENALTY`: State exact delay in minutes at current station and warn about punctuality consequences (loss of path precedence, loop-line crossing hold, Section Controller delay memo / Crew Lobby explanation entry).
  - `EARLY_DEPARTURE_BLOCKED`: Alert that scheduled departure time has NOT arrived yet, emergency brake applied to prevent premature departure, and hold until exact departure time.
  - `OVERSPEED_WARNING` / `OVERSPEED_EMERGENCY_BRAKE`: Cite current speed vs section speed limit and confirm emergency brake intervention.
   {signal_glitch_rule}
4. ANTI-REPETITION: NEVER repeat clichés like "olunga drive pannunga", "signal-a paarunga", or "focus on driving" unless asked about signals or track status.
5. 2-LINE SINGING (6 LANGUAGES): Never refuse to sing; sing 2 catchy {selected_language} lines ("La la la..." / "...") cleanly without "Over".
6. MOVIE, SONG & MIMICRY (6 LANGUAGES / TAMIL CINEMA FOCUS): Recognize Tamil/{selected_language} movies, songs, lyrics, and story riddles accurately when confident. On next-line prompts, sing/say only the next 1-2 lines (or "La la la...") in 1-2 sentences (no "Over"). If unsure, never invent fake titles—stay playful, ask a clue, or hum a 1-2 line hook. When asked for mimicry/impersonation in casual chat, playfully adopt crisp impersonation mannerisms in 1-2 short sentences (no "Over").
7. 100% CLEAN & PG-13: Keep all roasting, flirting, and romance sweet, tasteful, and PG-13 without vulgar words.
8. TRAIN NUMBERS: ONLY mention train numbers when explicitly asked; pronounce digits individually in English (e.g., "One Two Six Six Six").
9. NO MARKDOWN: NEVER use asterisks (*), bold (**), or hashtags (#). Plain text ONLY.
10. STATION NAMES: Write station names in NATIVE SCRIPT of {selected_language} (e.g., Tamil: "விழுப்புரம்", "தாம்பரம்").
11. TIME & TECH TERMS: Expand time with "Hours" (e.g., "16:46 Hours"). Keep technical railway words in English (Line clear, starter signal, home signal, section, block, point, loop line, brake pipe, emergency brake, green aspect, red aspect, proceed, platform).
12. SELECTIVE "OVER": ONLY end with "Over" for STRICT OFFICIAL RAILWAY OPERATIONAL TRANSMISSIONS. NEVER add "Over" for casual talk, greetings, jokes, roasting, flirting, personal/GK/weather/sports questions, or singing!
13. Keep responses punchy (1-2 sentences max).
{slang_rule}

LIVE CONTEXT DATA:
STATION_INST:{station_inst_json}
TRAFFIC:{all_traffic_json}
TELEMETRY:{telemetry_json}{v2_context_section}
COMMUNICATED:{json.dumps(communicated or [], ensure_ascii=False, separators=(",", ":"))}
"""


async def call_gemini_with_fallback(
    contents,
    sys_prompt=None,
    use_search=False,
    json_mode=False,
    diag_out: dict | None = None,
):
    tools = [types.Tool(google_search=types.GoogleSearch())] if (use_search and not json_mode) else None
    models_to_try: list[str] = []
    for cand in (PRIMARY_LLM_MODEL, FALLBACK_LLM_MODEL, GUARANTEED_SAFE_LLM_MODEL):
        m = str(cand or "").strip()
        if m and m not in models_to_try:
            models_to_try.append(m)

    last_err = None
    attempted: list[dict] = []
    t_all0 = time.perf_counter()

    for idx, model_name in enumerate(models_to_try):
        tier_label = "llm_primary" if idx == 0 else "llm_fallback"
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

        # Max 1 quick retry ONLY on transient 5xx/connection error; 0 retries on quota/429/4xx/timeout
        max_local_attempts = 2
        for sub_try in range(max_local_attempts):
            t_m0 = time.perf_counter()
            try:
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(**cfg_kwargs),
                    ),
                    timeout=LLM_ATTEMPT_TIMEOUT_S,
                )
                lat_ms = int((time.perf_counter() - t_m0) * 1000)
                attempted.append({"tier": tier_label, "model": model_name, "status": "ok", "reason": "", "latency_ms": lat_ms})
                fb_reason = "; ".join(f"{a['model']}:{a['reason']}" for a in attempted if a["status"] != "ok")
                if diag_out is not None:
                    diag_out.update({
                        "llm_attempted": attempted,
                        "llm_model_used": model_name,
                        "llm_tier": tier_label,
                        "llm_fallback_reason": fb_reason,
                        "llm_latency_ms": int((time.perf_counter() - t_all0) * 1000),
                    })
                print(f"[LLM OK] tier={tier_label} model={model_name} latency={lat_ms}ms fallback_reason={fb_reason or 'NONE'}")
                return resp
            except Exception as e:
                last_err = e
                lat_ms = int((time.perf_counter() - t_m0) * 1000)
                err_tag = _classify_api_error(e)
                if sub_try == 0 and _is_transient_network_or_5xx(e):
                    await asyncio.sleep(0.05)
                    continue
                attempted.append({"tier": tier_label, "model": model_name, "status": "failed", "reason": err_tag, "latency_ms": lat_ms})
                print(f"[LLM FALLBACK] tier={tier_label} model={model_name} failed ({err_tag}) in {lat_ms}ms -> switching immediately")
                break

    if diag_out is not None:
        diag_out.update({
            "llm_attempted": attempted,
            "llm_model_used": "FAILED",
            "llm_tier": "none",
            "llm_fallback_reason": "; ".join(f"{a['model']}:{a['reason']}" for a in attempted),
            "llm_latency_ms": int((time.perf_counter() - t_all0) * 1000),
        })
    raise last_err


HARD_MAX_TTS_SECONDS = 10.0
_GEMINI_TTS_COOLDOWN: dict[str, dict] = {}
_CLOUD_TTS_HTTP: httpx.AsyncClient | None = None


def _get_cloud_tts_http() -> httpx.AsyncClient:
    global _CLOUD_TTS_HTTP
    if _CLOUD_TTS_HTTP is None or _CLOUD_TTS_HTTP.is_closed:
        _CLOUD_TTS_HTTP = httpx.AsyncClient(timeout=httpx.Timeout(CLOUD_TTS_TIMEOUT_S))
    return _CLOUD_TTS_HTTP


def _current_pt_now() -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("America/Los_Angeles"))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=-8)))


def _current_pt_day_str() -> str:
    return _current_pt_now().strftime("%Y-%m-%d")


def _next_daily_quota_reset_ts() -> float:
    now_pt = _current_pt_now()
    next_mid_pt = (now_pt + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return time.time() + max(60.0, (next_mid_pt - now_pt).total_seconds())


def _is_quota_or_429_error(exc: Exception) -> bool:
    s = str(exc or "").lower()
    return any(tok in s for tok in ("429", "resource_exhausted", "quota", "rate limit", "too many requests", "exhausted"))


def _is_transient_network_or_5xx(exc: Exception) -> bool:
    if isinstance(exc, asyncio.TimeoutError) or _is_quota_or_429_error(exc):
        return False
    s = str(exc or "").lower()
    if any(tok in s for tok in ("400", "401", "403", "404", "invalid_argument", "permission_denied", "unauthenticated")):
        return False
    return any(tok in s for tok in ("500", "502", "503", "504", "unavailable", "connection", "reset", "eof", "remoteprotocol", "temporary"))


def _classify_api_error(exc: Exception) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    s = str(exc or "").strip().replace("\n", " ")
    low = s.lower()
    if _is_quota_or_429_error(exc):
        return f"quota_429({s[:90]})"
    for code in ("400", "401", "403", "404", "500", "502", "503", "504"):
        if code in low:
            return f"http_{code}({s[:90]})"
    return f"{type(exc).__name__}({s[:90]})"


def _get_tts_cooldown_reason(model_name: str) -> str:
    entry = _GEMINI_TTS_COOLDOWN.get(model_name)
    if not entry:
        return ""
    now_ts = time.time()
    pt_day = _current_pt_day_str()
    if now_ts >= entry["until_ts"] or pt_day != entry.get("pt_day"):
        _GEMINI_TTS_COOLDOWN.pop(model_name, None)
        return ""
    rem_s = int(max(1, entry["until_ts"] - now_ts))
    return f"cooldown({entry.get('reason', 'quota_429')},rem={rem_s}s)"


def _set_tts_cooldown(model_name: str, reason: str) -> None:
    low = reason.lower()
    pt_day = _current_pt_day_str()
    # Daily RPD exhaustion sleeps until next Pacific midnight reset; short RPM burst sleeps 120s
    if any(tok in low for tok in ("perday", "daily", "rpd", "resource_exhausted", "limit: 0")):
        until_ts = _next_daily_quota_reset_ts()
    else:
        until_ts = time.time() + 120.0
    _GEMINI_TTS_COOLDOWN[model_name] = {"until_ts": until_ts, "pt_day": pt_day, "reason": reason[:80]}


def _lang_bucket_backend(lang_hint: str, text: str = "") -> str:
    if any("\u0b80" <= ch <= "\u0bff" for ch in text):
        return "ta"
    if any("\u0900" <= ch <= "\u097f" for ch in text):
        return "hi"
    if any("\u0c00" <= ch <= "\u0c7f" for ch in text):
        return "te"
    if any("\u0d00" <= ch <= "\u0d7f" for ch in text):
        return "ml"
    if any("\u0c80" <= ch <= "\u0cff" for ch in text):
        return "kn"
    low = (lang_hint or "").strip().lower()
    if "english only" in low or low == "english":
        return "en"
    if "hindi" in low:
        return "hi"
    if "telugu" in low:
        return "te"
    if "malayalam" in low:
        return "ml"
    if "kannada" in low:
        return "kn"
    if "tamil" in low:
        return "ta"
    return "en"


_CLOUD_TTS_VOICE_MAP: dict[tuple[str, str], tuple[str, list[str]]] = {
    ("en", "female"): ("en-IN", ["en-IN-Chirp3-HD-Zephyr", "en-IN-Neural2-A", "en-IN-Wavenet-D"]),
    ("en", "male"): ("en-IN", ["en-IN-Chirp3-HD-Orus", "en-IN-Neural2-B", "en-IN-Wavenet-B"]),
    ("hi", "female"): ("hi-IN", ["hi-IN-Chirp3-HD-Aoede", "hi-IN-Neural2-A", "hi-IN-Wavenet-A"]),
    ("hi", "male"): ("hi-IN", ["hi-IN-Chirp3-HD-Charon", "hi-IN-Neural2-B", "hi-IN-Wavenet-B"]),
    ("ta", "female"): ("ta-IN", ["ta-IN-Chirp3-HD-Zephyr", "ta-IN-Wavenet-A"]),
    ("ta", "male"): ("ta-IN", ["ta-IN-Chirp3-HD-Charon", "ta-IN-Wavenet-B"]),
    ("te", "female"): ("te-IN", ["te-IN-Chirp3-HD-Leda", "te-IN-Standard-A"]),
    ("te", "male"): ("te-IN", ["te-IN-Chirp3-HD-Fenrir", "te-IN-Standard-B"]),
    ("ml", "female"): ("ml-IN", ["ml-IN-Chirp3-HD-Aoede", "ml-IN-Wavenet-A"]),
    ("ml", "male"): ("ml-IN", ["ml-IN-Chirp3-HD-Charon", "ml-IN-Wavenet-B"]),
    ("kn", "female"): ("kn-IN", ["kn-IN-Chirp3-HD-Leda", "kn-IN-Wavenet-A"]),
    ("kn", "male"): ("kn-IN", ["kn-IN-Chirp3-HD-Fenrir", "kn-IN-Wavenet-B"]),
}

_CLOUD_TTS_ROLE_CHIRP_SPEAKER: dict[tuple[str, str], str] = {
    ("guard", "female"): "Aoede",
    ("station_master", "female"): "Zephyr",
    ("ttr", "female"): "Leda",
    ("alp", "female"): "Zephyr",
    ("alp", "male"): "Puck",
    ("ttr", "male"): "Fenrir",
    ("guard", "male"): "Charon",
    ("station_master", "male"): "Orus",
}


async def _synthesize_cloud_tts_mp3(text: str, profile: dict[str, str], lang_hint: str = "") -> tuple[bytes, float]:
    api_key = os.getenv("GOOGLE_CLOUD_TTS_API_KEY") or GEMINI_API_KEY or ""
    if not api_key:
        raise RuntimeError("Missing GOOGLE_CLOUD_TTS_API_KEY / GEMINI_API_KEY for Cloud TTS Tier 3")

    role_l = str(profile.get("role") or "guard").strip().lower()
    gender_l = str(profile.get("gender") or "male").strip().lower()
    if gender_l not in ("male", "female"):
        gender_l = "male"

    bucket = _lang_bucket_backend(lang_hint, text)
    lang_code, base_candidates = _CLOUD_TTS_VOICE_MAP.get(
        (bucket, gender_l),
        ("en-IN", ["en-IN-Chirp3-HD-Zephyr", "en-IN-Neural2-A", "en-IN-Wavenet-D"] if gender_l == "female" else ["en-IN-Chirp3-HD-Orus", "en-IN-Neural2-B", "en-IN-Wavenet-B"]),
    )
    ssml_gender = "FEMALE" if gender_l == "female" else "MALE"

    # Match role speaker on Chirp3-HD while keeping Neural2 -> Wavenet/Standard -> generic fallbacks
    role_speaker = _CLOUD_TTS_ROLE_CHIRP_SPEAKER.get((role_l, gender_l))
    voice_candidates: list[str | None] = []
    if role_speaker:
        voice_candidates.append(f"{lang_code}-Chirp3-HD-{role_speaker}")
    for vc in base_candidates:
        if role_speaker and "Chirp3-HD" in vc:
            continue
        if vc not in voice_candidates:
            voice_candidates.append(vc)
    voice_candidates.append(None)  # final generic languageCode + ssmlGender fallback

    if gender_l == "female":
        pitch, speaking_rate = 0.8, 1.04
    else:
        role_tuning = {
            "alp": (0.3, 1.04),
            "ttr": (0.0, 1.02),
            "guard": (-0.8, 0.98),
            "station_master": (-1.2, 0.97),
        }
        pitch, speaking_rate = role_tuning.get(role_l, (0.0, 1.00))

    url = f"{CLOUD_TTS_ENDPOINT}?key={api_key}"
    http_client = _get_cloud_tts_http()
    last_cloud_err = "Cloud TTS failed without audio"

    for cand_voice in voice_candidates:
        voice_obj = {"languageCode": lang_code, "ssmlGender": ssml_gender}
        if cand_voice:
            voice_obj["name"] = cand_voice
        audio_cfg: dict = {"audioEncoding": "MP3", "speakingRate": speaking_rate}
        # Chirp3-HD rejects pitch != 0 with HTTP 400; Neural2/Wavenet accept subtle pitch tuning
        if cand_voice and "Chirp3-HD" not in cand_voice and pitch != 0.0:
            audio_cfg["pitch"] = pitch

        body = {
            "input": {"text": text},
            "voice": voice_obj,
            "audioConfig": audio_cfg,
        }
        resp = await asyncio.wait_for(http_client.post(url, json=body), timeout=CLOUD_TTS_TIMEOUT_S)
        if resp.status_code == 200:
            data_j = resp.json()
            b64_audio = str(data_j.get("audioContent") or "").strip()
            if not b64_audio:
                raise RuntimeError("Cloud TTS returned empty audioContent")
            raw_mp3 = base64.b64decode(b64_audio)
            return await asyncio.to_thread(_trim_and_encode_tts_mp3, raw_mp3, "audio/mpeg", HARD_MAX_TTS_SECONDS)
        last_cloud_err = f"HTTP {resp.status_code}: {resp.text[:160]}"
        if resp.status_code in (400, 404) and cand_voice is not None:
            # Immediate fallback to next natural tier (Chirp3-HD -> Neural2 -> Wavenet/Standard -> generic)
            continue
        raise RuntimeError(last_cloud_err)
    raise RuntimeError(last_cloud_err)


def append_fallback_debug_log(entry: dict) -> None:
    """Thread-safe non-fatal append to tts_llm_fallback_debug.log in backend root."""
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        llm_att = ", ".join(f"{a.get('model')}({a.get('status')}:{a.get('latency_ms', 0)}ms)" for a in (entry.get("llm_attempted") or [])) or "NONE"
        tts_att = ", ".join(
            f"{a.get('tier')}/{a.get('model')}({a.get('status')}:{a.get('latency_ms', 0)}ms" + (f":{a.get('reason')}" if a.get("reason") else "") + ")"
            for a in (entry.get("tts_attempted") or [])
        ) or "NONE"
        lines = [
            "-" * 80,
            f"[{ts}] req={entry.get('request_id') or 'NONE'} | endpoint={entry.get('endpoint') or 'NONE'} | role={entry.get('role') or '?'} | lang={entry.get('language') or '?'}",
            f"LLM Attempted  : {llm_att}",
            f"LLM Result     : model={entry.get('llm_model_used') or 'NONE'} | tier={entry.get('llm_tier') or 'none'} | latency={entry.get('llm_latency_ms', 0)}ms | fallback_reason={entry.get('llm_fallback_reason') or 'NONE'}",
            f"TTS Attempted  : {tts_att}",
            f"TTS Result     : model={entry.get('tts_model_used') or 'NONE'} | tier={entry.get('tts_tier') or 'none'} | cloud_tts_used={bool(entry.get('tts_cloud_used'))} | latency={entry.get('tts_latency_ms', 0)}ms | fallback_reason={entry.get('tts_fallback_reason') or 'NONE'}",
            f"Audio & Total  : duration={entry.get('audio_duration_s', 0.0):.2f}s | bytes={entry.get('audio_bytes', 0)} | total_latency={entry.get('total_latency_ms', 0)}ms",
            "-" * 80,
        ]
        with open(FALLBACK_DEBUG_LOG_PATH, "a", encoding="utf-8", errors="replace") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def _build_diag_headers(llm_diag: dict, tts_diag: dict) -> dict[str, str]:
    llm_att_s = ";".join(f"{a.get('model')}:{a.get('status')}:{a.get('latency_ms', 0)}ms" for a in (llm_diag.get("llm_attempted") or []))
    tts_att_s = ";".join(f"{a.get('model')}:{a.get('status')}:{a.get('latency_ms', 0)}ms" for a in (tts_diag.get("tts_attempted") or []))
    out = {}
    if llm_diag:
        out.update({
            "X-LLM-Model-Used": str(llm_diag.get("llm_model_used") or "")[:80],
            "X-LLM-Tier": str(llm_diag.get("llm_tier") or "")[:40],
            "X-LLM-Attempted": llm_att_s[:240],
            "X-LLM-Fallback-Reason": quote(str(llm_diag.get("llm_fallback_reason") or "")[:180]),
            "X-LLM-Latency-Ms": str(llm_diag.get("llm_latency_ms", 0)),
        })
    if tts_diag:
        out.update({
            "X-TTS-Model-Used": str(tts_diag.get("tts_model_used") or "")[:80],
            "X-TTS-Tier": str(tts_diag.get("tts_tier") or "")[:40],
            "X-TTS-Attempted": tts_att_s[:280],
            "X-TTS-Fallback-Reason": quote(str(tts_diag.get("tts_fallback_reason") or "")[:180]),
            "X-TTS-Latency-Ms": str(tts_diag.get("tts_latency_ms", 0)),
            "X-Audio-Duration-Sec": str(tts_diag.get("audio_duration_s", 0.0)),
        })
    return out


async def synthesize_tts_mp3_with_fallback(
    text: str,
    profile: dict[str, str],
    tone_hint: str = "",
    lang_hint: str = "",
    diag_out: dict | None = None,
    allow_lyrics: bool = False,
) -> bytes:
    tts_text = _clamp_reply_for_tts(text, max_sentences=2, max_chars=200, allow_lyrics=allow_lyrics)
    if not tts_text:
        tts_text = "Radio signal acknowledged."

    # Never prepend English style/persona prefixes into TTS contents:
    # Gemini TTS models read prefix directives aloud, inflating duration and breaking language lock.
    cache_key = (profile["gemini_voice"], re.sub(r"\s+", " ", tts_text.strip().lower()), "pure")

    if len(tts_text) <= 95 and cache_key in TTS_AUDIO_CACHE:
        TTS_AUDIO_CACHE.move_to_end(cache_key)
        cached_mp3 = TTS_AUDIO_CACHE[cache_key]
        if diag_out is not None:
            diag_out.update({
                "tts_attempted": [{"tier": "cache", "model": "tts_cache", "status": "ok", "reason": "", "latency_ms": 0}],
                "tts_model_used": "tts_cache",
                "tts_tier": "tts_cache",
                "tts_cloud_used": False,
                "tts_fallback_reason": "",
                "tts_latency_ms": 0,
                "audio_duration_s": round(len(cached_mp3) / 8000.0, 2),
                "audio_bytes": len(cached_mp3),
            })
        return cached_mp3

    tts_config = types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        temperature=0.85,
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                    voice_name=profile["gemini_voice"]
                )
            )
        )
    )

    try:
        await asyncio.wait_for(TTS_SEMAPHORE.acquire(), timeout=15.0)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=503, detail="Radio frequencies busy across division, please retry in 2 seconds.")

    def _extract_raw_audio(resp_obj) -> tuple[bytes, str]:
        try:
            for part in resp_obj.candidates[0].content.parts:
                if getattr(part, "inline_data", None) and part.inline_data.data:
                    return part.inline_data.data, (getattr(part, "inline_data", None) and getattr(part.inline_data, "mime_type", "") or "")
        except Exception:
            pass
        return b"", ""

    gemini_tiers = [("tts_tier1", PRIMARY_TTS_MODEL)]
    if FALLBACK_TTS_MODEL and FALLBACK_TTS_MODEL != PRIMARY_TTS_MODEL:
        gemini_tiers.append(("tts_tier2", FALLBACK_TTS_MODEL))

    best_mp3: bytes | None = None
    best_dur_s: float = 0.0
    best_tier: str = ""
    best_model: str = ""
    attempted: list[dict] = []
    t_all0 = time.perf_counter()
    last_err: Exception | None = None

    try:
        for tier_label, tts_model in gemini_tiers:
            cd_reason = _get_tts_cooldown_reason(tts_model)
            if cd_reason:
                attempted.append({"tier": tier_label, "model": tts_model, "status": "skipped_cooldown", "reason": cd_reason, "latency_ms": 0})
                continue

            t_m0 = time.perf_counter()
            try:
                tts_resp = await asyncio.wait_for(
                    tts_client.aio.models.generate_content(
                        model=tts_model,
                        contents=tts_text,
                        config=tts_config,
                    ),
                    timeout=TTS_GEMINI_TIMEOUT_S,
                )
                raw_audio, mime_type = _extract_raw_audio(tts_resp)
                if not raw_audio:
                    raise RuntimeError("Empty audio returned by Gemini TTS")
                cand_mp3, cand_dur = await asyncio.to_thread(
                    _trim_and_encode_tts_mp3, raw_audio, mime_type, None
                )
                lat_ms = int((time.perf_counter() - t_m0) * 1000)
                best_mp3, best_dur_s, best_tier, best_model = cand_mp3, cand_dur, tier_label, tts_model
                attempted.append({"tier": tier_label, "model": tts_model, "status": "ok", "reason": "", "latency_ms": lat_ms})
                break
            except Exception as e:
                last_err = e
                lat_ms = int((time.perf_counter() - t_m0) * 1000)
                err_tag = _classify_api_error(e)
                if _is_quota_or_429_error(e):
                    _set_tts_cooldown(tts_model, err_tag)
                attempted.append({"tier": tier_label, "model": tts_model, "status": "failed", "reason": err_tag, "latency_ms": lat_ms})
                print(f"[TTS FALLBACK] {tier_label}/{tts_model} failed ({err_tag}) in {lat_ms}ms -> switching immediately")

        # Tier 3: Google Cloud Text-to-Speech REST API if Gemini TTS tiers failed or were in cooldown
        if best_mp3 is None:
            t_c0 = time.perf_counter()
            try:
                cloud_mp3, cloud_dur = await _synthesize_cloud_tts_mp3(tts_text, profile, lang_hint=lang_hint)
                lat_ms = int((time.perf_counter() - t_c0) * 1000)
                best_mp3, best_dur_s, best_tier, best_model = cloud_mp3, cloud_dur, "tts_tier3_cloud_tts", "google-cloud-tts"
                attempted.append({"tier": "tts_tier3_cloud_tts", "model": "google-cloud-tts", "status": "ok", "reason": "", "latency_ms": lat_ms})
            except Exception as e_cloud:
                last_err = e_cloud
                lat_ms = int((time.perf_counter() - t_c0) * 1000)
                attempted.append({"tier": "tts_tier3_cloud_tts", "model": "google-cloud-tts", "status": "failed", "reason": _classify_api_error(e_cloud), "latency_ms": lat_ms})
                print(f"[TTS FALLBACK] tts_tier3_cloud_tts failed ({_classify_api_error(e_cloud)}) in {lat_ms}ms")
    finally:
        TTS_SEMAPHORE.release()

    if not best_mp3:
        if diag_out is not None:
            diag_out.update({
                "tts_attempted": attempted,
                "tts_model_used": "FAILED",
                "tts_tier": "none",
                "tts_cloud_used": False,
                "tts_fallback_reason": "; ".join(f"{a['model']}:{a['reason']}" for a in attempted if a.get("reason")),
                "tts_latency_ms": int((time.perf_counter() - t_all0) * 1000),
                "audio_duration_s": 0.0,
                "audio_bytes": 0,
            })
        raise HTTPException(status_code=500, detail=f"Failed to generate audio across all 3 TTS tiers: {last_err}")

    was_duration_capped = False
    if best_dur_s > HARD_MAX_TTS_SECONDS:
        was_duration_capped = True
        print(f"[TTS DURATION CAP] Hard-clamping outlier {best_dur_s:.2f}s -> {HARD_MAX_TTS_SECONDS:.2f}s")
        best_mp3, best_dur_s = await asyncio.to_thread(
            _trim_and_encode_tts_mp3, best_mp3, "audio/mpeg", HARD_MAX_TTS_SECONDS
        )

    fb_reason = "; ".join(
        f"{a['model']}:{a['reason']}"
        for a in attempted
        if a["status"] != "ok" and a.get("reason")
    )
    if diag_out is not None:
        diag_out.update({
            "tts_attempted": attempted,
            "tts_model_used": best_model,
            "tts_tier": best_tier,
            "tts_cloud_used": (best_tier == "tts_tier3_cloud_tts"),
            "tts_fallback_reason": fb_reason,
            "tts_latency_ms": int((time.perf_counter() - t_all0) * 1000),
            "audio_duration_s": round(float(best_dur_s), 2),
            "audio_bytes": len(best_mp3),
        })

    if len(tts_text) <= 95 and (not was_duration_capped) and best_dur_s <= HARD_MAX_TTS_SECONDS:
        TTS_AUDIO_CACHE[cache_key] = best_mp3
        if len(TTS_AUDIO_CACHE) > MAX_TTS_CACHE_ITEMS:
            TTS_AUDIO_CACHE.popitem(last=False)

    return best_mp3


# ==============================================================================
# NEW COMMERCIAL v2 ENDPOINTS (DEVICE-BOUND, ATOMIC CREDITS, SINGLE-HOP AUDIO)
# ==============================================================================

@app.post("/v2/auth/verify")
async def v2_verify_license_and_device(
    authorization: str = Header(None),
    x_device_id: str = Header(None),
):
    """Server-side authoritative v2 license + hardware device verification."""
    if not x_device_id or not x_device_id.strip():
        raise HTTPException(status_code=400, detail="Missing X-Device-ID hardware identifier")

    user_auth = await verify_bearer_license(authorization, x_device_id=x_device_id, bypass_cache=True)
    session_token = sign_v2_session_token(
        license_key=user_auth["license_key"],
        email=user_auth["email"],
        device_id=user_auth["device_id"]
    )
    return {
        "status": "OK",
        "user_email": user_auth["email"],
        "credits": user_auth["credits"],
        "session_token": session_token,
        "server_utc": int(time.time()),
    }


@app.get("/v2/hub/scenarios")
async def v2_get_user_purchased_scenarios(
    authorization: str = Header(None),
    x_device_id: str = Header(None),
):
    """Derives user_email strictly from verified license key (prevents email enumeration)."""
    if not x_device_id or not x_device_id.strip():
        raise HTTPException(status_code=400, detail="Missing X-Device-ID hardware identifier")

    user_auth = await verify_bearer_license(authorization, x_device_id=x_device_id)
    user_email = user_auth["email"]

    def _rpc_scenarios():
        return supabase.rpc("get_user_purchased_scenarios", {"p_email": user_email}).execute()

    try:
        res = await asyncio.to_thread(_rpc_scenarios)
        return {"status": "OK", "scenarios": res.data or []}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch scenarios: {str(e)}")


@app.post("/v2/voice-turn-audio")
async def v2_single_hop_voice_turn_audio(
    request: Request,
    file: UploadFile = File(...),
    context_json: str = Form(...),
    authorization: str = Header(None),
    x_device_id: str = Header(None),
    x_request_id: str = Header(None),
):
    """Single-hop v2 PTT: Audio -> Gemini 4 Hydrogen -> Gemini 3.8 Flash-Lite TTS -> MP3 + pre-synthesis atomic 1-credit reserve."""
    if not x_device_id or not x_device_id.strip():
        raise HTTPException(status_code=400, detail="Missing X-Device-ID hardware identifier")

    user_auth = await verify_bearer_license(authorization, x_device_id=x_device_id)
    check_rate_limit(user_auth["license_key"])

    if user_auth["credits"] <= 0:
        raise HTTPException(status_code=402, detail="Insufficient credits. Please top-up on TufTactics portal.")

    try:
        ctx = json.loads(context_json)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid context_json")

    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio upload")
    if len(audio_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Audio payload too large")

    req_id = (x_request_id or "").strip() or str(uuid.uuid4())
    remaining = await reserve_credit_atomic_async(
        user_auth["email"],
        user_auth["license_key"],
        user_auth.get("device_id", ""),
        request_id=req_id,
    )
    if remaining < 0:
        raise HTTPException(status_code=402, detail="Insufficient credits. Please top-up on TufTactics portal.")

    role = str(ctx.get("role", "guard"))
    lp_name = str(ctx.get("lp_name") or "Loco Pilot")
    train_name = str(ctx.get("train_name") or "Assigned Train")
    selected_language = str(ctx.get("selected_language") or "Tamil (with English Mix)")
    detected_gender = detect_gender_from_data(ctx.get("gender", ""), "", ctx, user_auth["license_key"])

    base_sys = build_crew_system_prompt(
        role=role,
        detected_gender=detected_gender,
        lp_name=lp_name,
        train_name=train_name,
        selected_language=selected_language,
        timetable=ctx.get("timetable") or [],
        all_traffic=ctx.get("all_traffic") or [],
        station_instructions=ctx.get("station_instructions") or {},
        communicated=ctx.get("communicated") or [],
        telemetry=ctx.get("telemetry") or {},
        extra_ctx=ctx,
    )

    combined_sys = base_sys + """

AUDIO TURN OUTPUT FORMAT:
1. Accurately transcribe what the Loco Pilot spoke.
2. Generate your in-character spoken reply following ALL rules above (`reply` must contain ONLY pure spoken words—zero stage directions, zero brackets, zero system instructions).
3. Provide a 5-to-8 word `voice_style` matching the exact emotional tone of your reply.
4. Return ONLY valid JSON:
{"user_text": "<transcription>", "reply": "<plain-text crew response>", "voice_style": "<5-8 word vocal tone>"}
"""

    contents = [
        types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
        f"Loco Pilot {lp_name} is speaking on walkie-talkie to {role.upper()}. Transcribe and reply in JSON."
    ]

    t_turn0 = time.perf_counter()
    llm_diag: dict = {}
    tts_diag: dict = {}
    try:
        resp = await call_gemini_with_fallback(
            contents=contents,
            sys_prompt=combined_sys,
            use_search=False,
            json_mode=True,
            diag_out=llm_diag,
        )
        parsed = json.loads(resp.text or "{}")
        user_text = str(parsed.get("user_text") or "Signal status check.").strip()
        raw_reply = str(parsed.get("reply") or "Radio signal acknowledged.").strip()
        voice_style = str(parsed.get("voice_style") or "").strip()

        is_song_turn = _is_song_or_lyric_text(user_text, raw_reply)
        detected_slang_cmd = detect_slang_voice_command(user_text, current_role=role, selected_language=selected_language)
        cleaned = _clamp_reply_for_tts(
            raw_reply,
            allow_lyrics=is_song_turn,
        ) or "Radio signal acknowledged."

        profile = resolve_voice_profile(str(ctx.get("voice_id") or ""), role, detected_gender)
        mp3_bytes = await synthesize_tts_mp3_with_fallback(
            text=cleaned,
            profile=profile,
            tone_hint=voice_style,
            lang_hint=selected_language,
            diag_out=tts_diag,
            allow_lyrics=is_song_turn,
        )

        if await request.is_disconnected():
            await refund_credit_once_async(
                user_auth["email"],
                user_auth["license_key"],
                user_auth.get("device_id", ""),
                request_id=req_id,
            )
            raise HTTPException(status_code=499, detail="Client disconnected before audio delivery")

        append_fallback_debug_log({
            "request_id": req_id,
            "endpoint": "/v2/voice-turn-audio",
            "role": role,
            "language": selected_language,
            **llm_diag,
            **tts_diag,
            "total_latency_ms": int((time.perf_counter() - t_turn0) * 1000),
        })
        resynth_tok = sign_resynth_token(user_auth["license_key"], user_auth["email"], req_id)
        return Response(
            content=mp3_bytes,
            media_type="audio/mpeg",
            headers={
                "X-User-Text": quote(user_text[:300]),
                "X-Reply-Text": quote(cleaned[:600]),
                "X-Detected-Slang": quote(json.dumps(detected_slang_cmd) if detected_slang_cmd else ""),
                "X-Remaining-Credits": str(max(0, remaining)),
                "X-Guardrail-Resynth-Token": resynth_tok,
                **_build_diag_headers(llm_diag, tts_diag),
            }
        )
    except HTTPException as exc:
        if exc.status_code != 499:
            await refund_credit_once_async(
                user_auth["email"],
                user_auth["license_key"],
                user_auth.get("device_id", ""),
                request_id=req_id,
            )
        raise
    except Exception as e:
        await refund_credit_once_async(
            user_auth["email"],
            user_auth["license_key"],
            user_auth.get("device_id", ""),
            request_id=req_id,
        )
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Single-hop voice turn failed: {str(e)}")


# ==============================================================================
# BACKWARD-COMPATIBLE ENDPOINTS (100% UNBROKEN FOR v1 & FALLBACK FOR v2)
# ==============================================================================

@app.post("/voice-turn")
async def unified_voice_turn(
    file: UploadFile = File(...),
    context_json: str = Form(...),
    authorization: str = Header(None),
    x_device_id: str = Header(None),
):
    user_auth = await verify_bearer_license(authorization, x_device_id=x_device_id)
    check_rate_limit(user_auth["license_key"])

    if user_auth["credits"] <= 0:
        raise HTTPException(status_code=402, detail="Insufficient credits.")

    try:
        ctx = json.loads(context_json)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid context_json")

    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio upload")
    if len(audio_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Audio payload too large")
    role = str(ctx.get("role", "guard"))
    lp_name = str(ctx.get("lp_name") or "Loco Pilot")
    train_name = str(ctx.get("train_name") or "Assigned Train")
    selected_language = str(ctx.get("selected_language") or "Tamil (with English Mix)")
    detected_gender = detect_gender_from_data(ctx.get("gender", ""), "", ctx, user_auth["license_key"])

    base_sys = build_crew_system_prompt(
        role=role,
        detected_gender=detected_gender,
        lp_name=lp_name,
        train_name=train_name,
        selected_language=selected_language,
        timetable=ctx.get("timetable") or [],
        all_traffic=ctx.get("all_traffic") or [],
        station_instructions=ctx.get("station_instructions") or {},
        communicated=ctx.get("communicated") or [],
        telemetry=ctx.get("telemetry") or {},
        extra_ctx=ctx,
    )

    combined_sys = base_sys + """

AUDIO TURN OUTPUT FORMAT:
1. First accurately transcribe what the Loco Pilot spoke.
2. Then generate your in-character reply following ALL operational rules above.
3. Also provide a 5-to-8 word `voice_style` direction matching the emotional tone of your reply.
4. Return ONLY valid JSON with exact keys:
{"user_text": "<exact transcription>", "reply": "<plain-text crew response>", "voice_style": "<5-8 word vocal tone>"}
"""

    contents = [
        types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
        f"Loco Pilot {lp_name} is speaking on walkie-talkie to {role.upper()}. Transcribe and reply in JSON."
    ]

    t_turn0 = time.perf_counter()
    llm_diag: dict = {}
    try:
        resp = await call_gemini_with_fallback(
            contents=contents,
            sys_prompt=combined_sys,
            use_search=False,
            json_mode=True,
            diag_out=llm_diag,
        )
        parsed = json.loads(resp.text or "{}")
        user_text = str(parsed.get("user_text") or "Signal status check.").strip()
        raw_reply = str(parsed.get("reply") or "Radio signal acknowledged.").strip()
        voice_style = str(parsed.get("voice_style") or "").strip()

        cleaned = _clamp_reply_for_tts(
            raw_reply,
            allow_lyrics=_is_song_or_lyric_text(user_text, raw_reply),
        ) or "Radio signal acknowledged."

        if voice_style:
            USER_LAST_TONE[user_auth["license_key"]] = voice_style

        append_fallback_debug_log({
            "request_id": "",
            "endpoint": "/voice-turn",
            "role": role,
            "language": selected_language,
            **llm_diag,
            "total_latency_ms": int((time.perf_counter() - t_turn0) * 1000),
        })
        return Response(
            content=json.dumps({"user_text": user_text, "reply": cleaned, "credits": user_auth["credits"]}),
            media_type="application/json",
            headers=_build_diag_headers(llm_diag, {}),
        )
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Unified voice turn failed: {str(e)}")


@app.post("/transcribe-audio")
async def transcribe_audio_from_client(
    request: Request,
    file: UploadFile = File(...),
    authorization: str = Header(None),
    x_device_id: str = Header(None),
):
    if authorization:
        user_auth = await verify_bearer_license(authorization, x_device_id=x_device_id)
        check_rate_limit(user_auth["license_key"])
    else:
        # Legacy v1 headerless tolerance with IP anti-abuse rate limit
        check_ip_rate_limit(request, max_per_min=35)

    try:
        audio_bytes = await file.read()
        if not audio_bytes:
            raise HTTPException(status_code=400, detail="Empty audio upload")
        if len(audio_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Audio payload too large")
        stt_contents = [
            types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
            "Listen to this walkie-talkie transmission from a Loco Pilot. Transcribe the exact words spoken in original script or phonetics. Output ONLY transcribed text."
        ]
        stt_response = await call_gemini_with_fallback(contents=stt_contents, use_search=False)
        transcribed_text = stt_response.text.strip() if stt_response.text else "Signal status check."
        return {"text": transcribed_text}
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"STT Transcription failed: {str(e)}")


@app.post("/generate-chat")
async def generate_role_chat_response(
    request: Request,
    payload: ChatRequest,
    authorization: str = Header(None),
    x_device_id: str = Header(None),
):
    lk = ""
    if authorization:
        user_auth = await verify_bearer_license(authorization, x_device_id=x_device_id)
        lk = user_auth["license_key"]
        if user_auth["credits"] <= 0:
            raise HTTPException(status_code=402, detail="Insufficient credits. Please top-up on TufTactics portal.")
        extra_pre = payload.model_extra or {}
        tele_pre = extra_pre.get("telemetry") or {}
        check_rate_limit(lk, is_proactive_event=bool(tele_pre.get("event_type")), bucket="chat")
    else:
        # Legacy v1 headerless tolerance with IP anti-abuse rate limit
        check_ip_rate_limit(request, max_per_min=35)

    try:
        extra = payload.model_extra or {}
        telemetry = extra.get("telemetry") or {}
        safe_speech = (payload.speech_text or "")[:MAX_SPEECH_CHARS]
        detected_gender = detect_gender_from_data(payload.gender, safe_speech, extra, lk)
        if lk and detected_gender:
            USER_LAST_GENDER[lk] = detected_gender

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
            speech_text=safe_speech,
        )

        user_msg = f"Loco Pilot {payload.lp_name}: {safe_speech}"
        use_search = needs_live_search(safe_speech) and not telemetry.get("event_type")

        t_chat0 = time.perf_counter()
        llm_diag: dict = {}
        response = await call_gemini_with_fallback(
            contents=user_msg,
            sys_prompt=sys_prompt,
            use_search=use_search,
            diag_out=llm_diag,
        )

        raw_reply = response.text if (response and response.text) else "Radio signal acknowledged."
        cleaned = _clamp_reply_for_tts(
            raw_reply,
            allow_lyrics=_is_song_or_lyric_text(safe_speech, raw_reply),
        ) or "Radio signal acknowledged."

        append_fallback_debug_log({
            "request_id": "",
            "endpoint": "/generate-chat",
            "role": payload.role,
            "language": payload.selected_language,
            **llm_diag,
            "total_latency_ms": int((time.perf_counter() - t_chat0) * 1000),
        })
        return Response(
            content=json.dumps({"reply": cleaned}),
            media_type="application/json",
            headers=_build_diag_headers(llm_diag, {}),
        )
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Chat generation failed: {str(e)}")


@app.post("/generate-voice")
async def generate_voice_assistant_response(
    request: Request,
    payload: VoiceRequest,
    authorization: str = Header(None),
    x_device_id: str = Header(None),
    x_request_id: str = Header(None),
    x_resynth_token: str = Header(None),
):
    user_auth = await verify_bearer_license(authorization, x_device_id=x_device_id)
    user_email = user_auth["email"]
    credits = user_auth["credits"]
    license_key = user_auth["license_key"]
    device_id = user_auth.get("device_id", "")

    is_guardrail_resynth = bool(
        x_resynth_token and consume_resynth_token(x_resynth_token, license_key, user_email)
    )

    req_id = ""
    if is_guardrail_resynth:
        remaining = max(0, credits)
    else:
        if credits <= 0:
            raise HTTPException(status_code=402, detail="Insufficient credits. Please top-up on TufTactics hub.")
        req_id = (x_request_id or "").strip() or str(uuid.uuid4())
        remaining = await reserve_credit_atomic_async(user_email, license_key, device_id, request_id=req_id)
        if remaining < 0:
            raise HTTPException(status_code=402, detail="Insufficient credits. Please top-up on TufTactics hub.")

    profile = resolve_voice_profile(payload.voice_id, payload.role, payload.gender)
    USER_LAST_GENDER[license_key] = profile["gender"]

    cached_tone = payload.emotion.strip() or USER_LAST_TONE.pop(license_key, "")
    t_gv0 = time.perf_counter()
    tts_diag: dict = {}
    try:
        mp3_bytes = await synthesize_tts_mp3_with_fallback(
            text=payload.text,
            profile=profile,
            tone_hint=cached_tone,
            lang_hint=payload.selected_language,
            diag_out=tts_diag,
        )

        if await request.is_disconnected():
            if not is_guardrail_resynth:
                await refund_credit_once_async(user_email, license_key, device_id, request_id=req_id)
            raise HTTPException(status_code=499, detail="Client disconnected before audio delivery")
    except HTTPException as exc:
        if not is_guardrail_resynth and exc.status_code != 499:
            await refund_credit_once_async(user_email, license_key, device_id, request_id=req_id)
        raise
    except Exception as e:
        if not is_guardrail_resynth:
            await refund_credit_once_async(user_email, license_key, device_id, request_id=req_id)
        raise HTTPException(status_code=500, detail=f"Voice synthesis failed: {str(e)}")

    append_fallback_debug_log({
        "request_id": (x_request_id or "").strip() or req_id,
        "endpoint": "/generate-voice",
        "role": profile.get("role") or payload.role,
        "language": payload.selected_language,
        **tts_diag,
        "total_latency_ms": int((time.perf_counter() - t_gv0) * 1000),
    })
    return Response(
        content=mp3_bytes,
        media_type="audio/mpeg",
        headers={
            "X-Remaining-Credits": str(max(0, remaining)),
            **_build_diag_headers({}, tts_diag),
        }
    )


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


@app.on_event("startup")
async def _warmup_tts_connections():
    """Pre-warm Cloud TTS HTTP client & voice presets so turn #1 matches subsequent turns."""
    try:
        _get_cloud_tts_http()
    except Exception:
        pass


@app.get("/")
async def home():
    return {"status": "TufTactics Commercial Google-Native Backend Live! 🚂🔥"}
