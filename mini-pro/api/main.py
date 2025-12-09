import os
import json
import boto3
import ffmpeg
import requests
from datetime import datetime, timezone
import re
from fastapi import FastAPI, Form, Query
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from mangum import Mangum
from tempfile import NamedTemporaryFile
from dotenv import load_dotenv
from openai import OpenAI
# from mcp import mcp_tool
from rag.setup import rag_setup
from rag.ask import rag_ask
import uuid
import time
import subprocess
import yt_dlp
from boto3.dynamodb.conditions import Key, Attr
from utils.util import to_decimal, from_decimal
from typing import List, Dict, Any, Optional

# -----------------------------
# 기본 설정
# -----------------------------
load_dotenv()

app = FastAPI()
handler = Mangum(app)


BUCKET_NAME = "ai-class-video-uploads"
REGION = "ap-northeast-2"
DYNAMO_VIDEO_TABLE = os.getenv("DYNAMO_VIDEO_TABLE", "ai_video_metadata")
DYNAMO_SESSION_TABLE = os.getenv("DYNAMO_SESSION_TABLE", "ai_video_session")

dynamodb = boto3.resource("dynamodb", region_name=REGION)
video_table = dynamodb.Table(DYNAMO_VIDEO_TABLE)
session_table = dynamodb.Table(DYNAMO_SESSION_TABLE)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 개발 중엔 전체 허용 (React 3000 포함)
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_s3_client():
    """환경에 따라 안전하게 boto3 S3 클라이언트 생성"""
     
    return boto3.client(
        "s3",
        region_name="ap-northeast-2",
        aws_access_key_id=os.getenv("ID"),
        aws_secret_access_key=os.getenv("SECRET")
    )

# -----------------------------
# [유틸] 오디오 추출
# -----------------------------
def extract_audio(video_path, audio_path="/tmp/temp_audio.wav"):
    cmd = [
        "/usr/bin/ffmpeg",
        "-y",
        "-i", video_path,
        "-acodec", "pcm_s16le",
        "-ac", "1",
        "-ar", "16000",
        audio_path,
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        print(result.stderr)
        raise RuntimeError("ffmpeg failed")
    return audio_path  # ✅ 반드시 반환f

# -----------------------------
# [유틸] Whisper 변환
# -----------------------------
def transcribe_audio_with_timestamps(audio_path: str):
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

    with open(audio_path, "rb") as f:
        result = client.audio.transcriptions.create(
            model="gpt-4o-transcribe",
            file=f,
            response_format="verbose_json",       # ✔ 지원됨
            timestamp_granularities=["segment"],  # ✔ 지원됨
        )

    return result



def download_video_from_s3(url: str) -> str:
    """
    S3 presigned URL 로 영상을 스트리밍 다운로드해서 /tmp 에 저장하고 경로 반환
    """
    s3_client = get_s3_client()
    key = url.split("amazonaws.com/")[-1]

    presigned_url = s3_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": BUCKET_NAME, "Key": key},
        ExpiresIn=3600,
    )

    with NamedTemporaryFile(delete=False, suffix=".mp4") as tmp_video:
        resp = requests.get(presigned_url, stream=True)
        resp.raise_for_status()

        for chunk in resp.iter_content(chunk_size=1024 * 1024):
            if chunk:
                tmp_video.write(chunk)
        tmp_video.flush()
        return tmp_video.name

# -----------------------------
# [1️⃣] S3 Presigned URL 생성
# -----------------------------
@app.post("/generate-presigned-url")
def generate_presigned_url(filename: str = Form(...)):
    key = f"uploads/{filename}"
    s3_client = get_s3_client() 
    url = s3_client.generate_presigned_url(
        "put_object",
        Params={"Bucket": BUCKET_NAME, "Key": key, "ContentType": "video/mp4"},
        ExpiresIn=3600
    )
    return {"url": url, "key": key}

@app.post("/generate-presigned-post")
def generate_presigned_post(filename: str = Form(...)):
    s3 = boto3.client("s3", region_name="ap-northeast-2")

    key = f"uploads/{uuid.uuid4()}_{filename}"

    presigned_post = s3.generate_presigned_post(
        Bucket=BUCKET_NAME,
        Key=key,
        Fields={"acl": "public-read"},
        Conditions=[
            {"acl": "public-read"},
            ["content-length-range", 0, 2 * 1024 * 1024 * 1024],  # 1GB 제한
        ],
        ExpiresIn=3600,
    )

    return {"presigned_post": presigned_post, "key": key}

def normalize_url(url: str) -> str:
    if not url:
        return url
    # 모든 AWS S3 URL을 region 포함된 형태로 통일
    url = url.replace(
        "s3.amazonaws.com",
        "s3.ap-northeast-2.amazonaws.com"
    )
    url = url.replace(
        "s3-ap-northeast-2.amazonaws.com",
        "s3.ap-northeast-2.amazonaws.com"
    )
    return url

# -----------------------------
# [2️⃣] 영상 분석 (초점 추천)
# -----------------------------
from fastapi import Form
from fastapi.responses import JSONResponse
from tempfile import NamedTemporaryFile
import os, re, json, hashlib, asyncio, subprocess, shlex, glob
import requests
from openai import OpenAI

@app.post("/analyze")
async def analyze(url: str = Form(...), user_id: str = Form("default_user")):
    """
    하이브리드 초고속 /analyze (v2)

    - S3 presigned URL → 8MB 청크 다운로드
    - "큰 청크" (big_segment_sec 단위 FLAC) → gpt-4o-transcribe로 전체 텍스트 STT
    - "작은 청크" (small_segment_sec=180초 FLAC) → whisper-1로 문장 단위 segments STT
    - 두 결과를 합쳐서:
        full_text = 큰 청크 텍스트 합치기
        segments  = 작은 청크 세그먼트를 타임라인 기준으로 병합
    - GPT-4o-mini 한 번으로:
        - recommended_focus
        - recommended_duration
        - summary_title
        - summary_points
    - /tmp 캐싱 + DynamoDB 저장
    """

    import os, json, re, math, asyncio, hashlib, subprocess
    from tempfile import NamedTemporaryFile
    from fastapi.responses import JSONResponse
    from openai import OpenAI
    import requests

    print("🚀 /analyze 호출됨")
    print("🔥 analyze 입력 URL =", url)

    url = normalize_url(url)
    print("🔧 정규화된 analyze URL =", url)

    BUCKET = BUCKET_NAME

    # ─────────────────────────────────
    # 0. 캐시 체크
    # ─────────────────────────────────
    cache_key = hashlib.md5(url.encode("utf-8")).hexdigest()
    cache_path = f"/tmp/{cache_key}_analyze.json"

    if os.path.exists(cache_path):
        print("⚡ analyze 캐시 적중:", cache_path)
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print("⚠️ 캐시 읽기 실패 → 재분석 진행:", e)

    temp_files: list[str] = []

    try:
        # ─────────────────────────────────
        # 1. S3 pre-signed GET 생성 + 다운로드
        # ─────────────────────────────────
        try:
            key = url.split("amazonaws.com/")[-1]
            s3_client = get_s3_client()
            presigned_url = s3_client.generate_presigned_url(
                "get_object",
                Params={"Bucket": BUCKET, "Key": key},
                ExpiresIn=3600,
            )
            print("☁️ presigned URL 생성 완료")
        except Exception as e:
            print("❌ presigned 실패:", e)
            return JSONResponse({"error": f"presigned failed: {e}"}, status_code=500)

        def _download():
            with NamedTemporaryFile(delete=False, suffix=".mp4") as tmp:
                with requests.get(presigned_url, stream=True) as r:
                    r.raise_for_status()
                    for chunk in r.iter_content(chunk_size=8 * 1024 * 1024):  # 8MB
                        if chunk:
                            tmp.write(chunk)
                return tmp.name

        video_path = await asyncio.to_thread(_download)
        temp_files.append(video_path)
        print("⬇️ 영상 다운로드 완료:", video_path)
        print("📦 크기:", os.path.getsize(video_path))

        # ─────────────────────────────────
        # 2. 영상 길이
        # ─────────────────────────────────
        duration_sec = await asyncio.to_thread(get_video_duration, video_path)
        print(f"⏱ 영상 길이: {duration_sec:.2f}초")

        if not duration_sec or duration_sec <= 0:
            return JSONResponse({"error": "invalid duration"}, status_code=400)

        # ─────────────────────────────────
        # 3. STT 구간 길이 설정
        #    - big_segment_sec: gpt-4o-transcribe용 (긴 청크)
        #    - small_segment_sec: whisper-1용 (짧은 청크, 기본 180초)
        # ─────────────────────────────────
        if duration_sec > 3000:          # 50분 이상
            big_segment_sec = 1200       # 20분
        elif duration_sec > 1800:        # 30~50분
            big_segment_sec = 900        # 15분
        elif duration_sec > 600:         # 10~30분
            big_segment_sec = 480        # 8분
        else:
            big_segment_sec = 300        # 5분

        small_segment_sec = 180          # 3분 청크 고정 (whisper 용)

        print(f"🧮 big_segment_sec={big_segment_sec}, small_segment_sec={small_segment_sec}")

        # ─────────────────────────────────
        # 4-1. 큰 청크용 FLAC (gpt-4o-transcribe: 전체 텍스트)
        # ─────────────────────────────────
        big_flac_chunks: list[str] = []
        big_seg_durations: list[float] = []

        big_num = math.ceil(duration_sec / big_segment_sec)
        print(f"🧮 큰 청크 개수: {big_num}개")

        for idx in range(big_num):
            start = idx * big_segment_sec
            seg_dur = min(big_segment_sec, max(duration_sec - start, 0))
            if seg_dur <= 0:
                continue

            flac_path = f"/tmp/{cache_key}_big_{idx:03d}.flac"
            cmd = [
                "/usr/bin/ffmpeg",
                "-hide_banner", "-loglevel", "error",
                "-y",
                "-ss", str(start),
                "-i", video_path,
                "-t", str(seg_dur),
                "-vn",
                "-ac", "1",
                "-ar", "16000",
                "-sample_fmt", "s16",
                "-c:a", "flac",
                flac_path,
            ]

            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            if proc.returncode == 0 and os.path.exists(flac_path):
                size = os.path.getsize(flac_path)
                print(f"🎼 [BIG] FLAC #{idx} 생성 완료 ({size} bytes, dur={seg_dur:.1f}s)")
                big_flac_chunks.append(flac_path)
                big_seg_durations.append(seg_dur)
                temp_files.append(flac_path)
            else:
                print(f"⚠️ [BIG] FLAC 생성 실패 idx={idx}")

        if not big_flac_chunks:
            return JSONResponse({"error": "big flac extraction failed"}, status_code=500)

        # ─────────────────────────────────
        # 4-2. 작은 청크용 FLAC (whisper-1: 문장 segment)
        # ─────────────────────────────────
        small_flac_chunks: list[str] = []
        small_seg_durations: list[float] = []

        small_num = math.ceil(duration_sec / small_segment_sec)
        print(f"🧮 작은 청크 개수: {small_num}개")

        for idx in range(small_num):
            start = idx * small_segment_sec
            seg_dur = min(small_segment_sec, max(duration_sec - start, 0))
            if seg_dur <= 0:
                continue

            flac_path = f"/tmp/{cache_key}_small_{idx:03d}.flac"
            cmd = [
                "/usr/bin/ffmpeg",
                "-hide_banner", "-loglevel", "error",
                "-y",
                "-ss", str(start),
                "-i", video_path,
                "-t", str(seg_dur),
                "-vn",
                "-ac", "1",
                "-ar", "16000",
                "-sample_fmt", "s16",
                "-c:a", "flac",
                flac_path,
            ]

            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            if proc.returncode == 0 and os.path.exists(flac_path):
                size = os.path.getsize(flac_path)
                print(f"🎼 [SMALL] FLAC #{idx} 생성 완료 ({size} bytes, dur={seg_dur:.1f}s)")
                small_flac_chunks.append(flac_path)
                small_seg_durations.append(seg_dur)
                temp_files.append(flac_path)
            else:
                print(f"⚠️ [SMALL] FLAC 생성 실패 idx={idx}")

        if not small_flac_chunks:
            return JSONResponse({"error": "small flac extraction failed"}, status_code=500)

        print(f"🎼 최종 BIG FLAC 개수: {len(big_flac_chunks)}, SMALL FLAC 개수: {len(small_flac_chunks)}")

        # ─────────────────────────────────
        # 5-1. gpt-4o-transcribe로 "큰 청크" 전체 텍스트 STT
        # ─────────────────────────────────
        sem_big = asyncio.Semaphore(4)

        def _stt_fast_big(idx: int, path: str, seg_dur: float):
            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
            text = ""
            try:
                with open(path, "rb") as f:
                    print(f"🗣 [FAST/BIG] gpt-4o-transcribe 시작 #{idx}")
                    res = client.audio.transcriptions.create(
                        model="gpt-4o-transcribe",
                        file=f,
                        response_format="json",
                    )
                text = getattr(res, "text", "") or (res.get("text") if isinstance(res, dict) else "")
                print(f"✅ [FAST/BIG] 완료 #{idx}, text_len={len(text)}")
            except Exception as e:
                print(f"⚠️ [FAST/BIG] 실패 #{idx}:", e)
            return text

        async def stt_fast_task(idx: int, path: str, seg_dur: float):
            async with sem_big:
                return await asyncio.to_thread(_stt_fast_big, idx, path, seg_dur)

        fast_text_results = await asyncio.gather(
            *[stt_fast_task(i, p, big_seg_durations[i]) for i, p in enumerate(big_flac_chunks)]
        )

        # ─────────────────────────────────
        # 5-2. whisper-1로 "작은 청크" 문장 단위 segments STT
        # ─────────────────────────────────
        sem_small = asyncio.Semaphore(6)

        def _stt_segments_small(idx: int, path: str, seg_dur: float):
            client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
            segments = []
            try:
                with open(path, "rb") as f:
                    print(f"🗣 [SEG/SMALL] whisper-1 시작 #{idx}")
                    res = client.audio.transcriptions.create(
                        model="whisper-1",
                        file=f,
                        response_format="verbose_json",
                        timestamp_granularities=["segment"],
                    )
                segs_raw = getattr(res, "segments", []) or []
                for s in segs_raw:
                    try:
                        s_start = float(getattr(s, "start", 0.0))
                        s_end = float(getattr(s, "end", 0.0))
                        s_text = getattr(s, "text", "")
                    except Exception:
                        continue
                    if s_end <= s_start:
                        continue
                    segments.append({
                        "start": s_start,
                        "end": s_end,
                        "text": s_text,
                    })
                print(f"✅ [SEG/SMALL] 완료 #{idx}, seg_count={len(segments)}")
            except Exception as e:
                print(f"⚠️ [SEG/SMALL] 실패 #{idx}:", e)
            return segments

        async def stt_segment_task(idx: int, path: str, seg_dur: float):
            async with sem_small:
                return await asyncio.to_thread(_stt_segments_small, idx, path, seg_dur)

        small_segment_results = await asyncio.gather(
            *[stt_segment_task(i, p, small_seg_durations[i]) for i, p in enumerate(small_flac_chunks)]
        )

        print("🗣 FAST/BIG + SEG/SMALL STT 완료")

        # ─────────────────────────────────
        # 6. STT 결과 병합 (full_text + segments)
        # ─────────────────────────────────
        # 6-1. full_text: 큰 청크 텍스트들을 순서대로 합치기
        full_text = "".join(fast_text_results)
        print("📜 최종 텍스트 길이:", len(full_text))

        if not full_text:
            print("❌ fast_text_results 가 모두 비어 있음")
            return JSONResponse({"error": "empty fast stt result"}, status_code=500)

        # 6-2. segments: 작은 청크 segments를 타임라인으로 합치기
        merged_segments: list[dict] = []

        for idx, seg_list in enumerate(small_segment_results):
            offset = idx * small_segment_sec
            for s in seg_list or []:
                start = float(s.get("start", 0.0)) + offset
                end = float(s.get("end", 0.0)) + offset
                seg_text = s.get("text", "")

                if end <= start:
                    continue
                if start < 0:
                    start = 0.0
                if end > duration_sec:
                    end = duration_sec
                    if end <= start:
                        continue

                merged_segments.append({
                    "start": round(start, 2),
                    "end": round(end, 2),
                    "text": seg_text,
                })

        print("🧩 최종 세그먼트 수:", len(merged_segments))

        if not merged_segments:
            print("⚠️ merged_segments 가 비어 있음 (텍스트만 존재)")
            # 그래도 full_text가 있으니 이후 파이프라인은 진행 가능

        # ─────────────────────────────────
        # 7. GPT 한 번으로 추천 + 요약
        # ─────────────────────────────────
        def safe_json_parse(s: str, fallback: dict):
            s = re.sub(r"```json|```", "", s or "").strip()
            try:
                return json.loads(s)
            except Exception as e:
                print("⚠️ JSON 파싱 실패 → fallback 사용:", e)
                return fallback

        sample_text = full_text[:4000]

        prompt = f"""
너는 영상 내용을 분석해서 하이라이트 추천을 도와주는 전문가야.

요구사항:
1) 하이라이트 주제 후보 3개
2) 영상 길이를 고려한 하이라이트 길이 후보(초) 3개
3) 영상 전체 요약 제목 (한 줄)
4) 핵심 요약 포인트 2~3개

아래 JSON 형식으로만 출력해줘:

{{
  "recommended_focus": ["A","B","C"],
  "recommended_duration": [30,60,120],
  "summary_title": "제목",
  "summary_points": ["P1","P2"]
}}

영상 길이: {duration_sec:.1f}초

대본 샘플:
{sample_text}
""".strip()

        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

        def _ask_gpt():
            return client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.4,
            )

        try:
            gpt_res = await asyncio.to_thread(_ask_gpt)
            raw = gpt_res.choices[0].message.content or ""
            info = safe_json_parse(
                raw,
                {
                    "recommended_focus": ["일반"],
                    "recommended_duration": [30, 60, 120],
                    "summary_title": "요약 실패",
                    "summary_points": ["요약 실패"],
                },
            )
        except Exception as e:
            print("⚠️ GPT 호출 실패:", e)
            info = {
                "recommended_focus": ["일반"],
                "recommended_duration": [30, 60, 120],
                "summary_title": "요약 실패",
                "summary_points": ["요약 실패"],
            }

        # ─────────────────────────────────
        # 8. 결과 패키징
        # ─────────────────────────────────
        result = {
            "recommended_focus": info.get("recommended_focus", []),
            "recommended_duration": info.get("recommended_duration", []),
            "summary_title": info.get("summary_title", ""),
            "summary_points": info.get("summary_points", []),
            "segments": merged_segments,
            "full_text": full_text,
            "duration_sec": duration_sec,
            "original_duration_sec": duration_sec,
        }

        print("✅ 최종 결과 일부:", json.dumps(result, ensure_ascii=False)[:300])

        # ─────────────────────────────────
        # 9. 캐시 저장
        # ─────────────────────────────────
        try:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False)
            print("💾 analyze 캐싱 완료:", cache_path)
        except Exception as e:
            print("⚠️ 캐시 저장 실패:", e)

        # ─────────────────────────────────
        # 10. DynamoDB 저장
        # ─────────────────────────────────
        try:
            save_video_metadata(
                url,
                os.path.basename(url),
                "completed",
                result["summary_title"],
                {
                    "recommended_focus": result["recommended_focus"],
                    "recommended_duration": result["recommended_duration"],
                    "summary_title": result["summary_title"],
                    "summary_points": result["summary_points"],
                    "segments": result["segments"],
                    "duration_sec": result["duration_sec"],
                    "full_text": full_text,
                },
            )
        except Exception as e:
            print("⚠️ DynamoDB 저장 실패:", e)

        return result

    except Exception as e:
        print("❌ analyze 내부 오류:", e)
        return JSONResponse({"error": f"analyze failed: {e}"}, status_code=500)

    finally:
        for p in temp_files:
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except:
                pass









def get_video_duration(video_path: str) -> float:
    """
    ffprobe 로 영상 전체 길이(초)를 가져옴
    """
    try:
        result = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nk=1:nw=1",
                video_path,
            ]
        )
        return float(result.decode().strip())
    except Exception:
        return 0.0

def extract_json_from_text(text: str) -> str:
    """
    GPT 응답에서 JSON 배열 부분만 뽑아내기
    """
    # ```json ... ``` 제거
    cleaned = re.sub(r"```json|```", "", text).strip()

    # 대괄호 배열 부분만 추출
    m = re.search(r"\[[\s\S]*\]", cleaned)
    if m:
        return m.group(0)
    return cleaned

def normalize_segments(segments, max_total_duration, video_duration):
    print("\n===== DEBUG: normalize_segments INPUT =====")
    print("type(segments):", type(segments))
    print("segments:", segments)
    print("max_total_duration:", max_total_duration, "video_duration:", video_duration)
    print("==========================================\n")

    valid = []

    if not isinstance(segments, list):
        print("⚠️ segments가 list가 아님, 바로 빈 리스트 반환")
        return []

    for i, seg in enumerate(segments):
        print(f"  -- DEBUG seg[{i}] type={type(seg)} value={seg}")

        if not isinstance(seg, dict):
            print(f"  ⚠️ seg[{i}] 가 dict가 아님 → 스킵")
            continue

        try:
            start_raw = seg.get("start", 0)
            end_raw = seg.get("end", 0)
            print(f"     start_raw={start_raw}, end_raw={end_raw}")
            start = float(start_raw)
            end = float(end_raw)
        except Exception as e:
            print(f"  ❌ seg[{i}] start/end float 변환 실패:", e)
            continue

        if end <= start:
            print(f"  ⚠️ seg[{i}] end <= start ({start} >= {end}) → 스킵")
            continue

        # 영상 길이에 맞게 클램프
        if start < 0:
            start = 0.0
        if video_duration > 0 and end > video_duration:
            end = video_duration
        if end <= start:
            print(f"  ⚠️ seg[{i}] 클램프 후 end <= start → 스킵")
            continue

        reason = seg.get("reason", "")
        valid.append({"start": start, "end": end, "reason": reason})

    print("\n===== DEBUG: valid segments BEFORE SORT =====")
    print(valid)
    print("=============================================\n")

    # 시작 시간 순 정렬
    valid.sort(key=lambda x: x["start"])

    # 전체 duration에 맞게 누적 길이 제한
    normalized = []
    acc = 0.0

    for i, seg in enumerate(valid):
        length = seg["end"] - seg["start"]
        print(f"  -- DEBUG valid[{i}] start={seg['start']} end={seg['end']} length={length}, acc={acc}")

        if acc >= max_total_duration:
            print("  ❗ acc가 max_total_duration을 넘음 → 중단")
            break

        remain = max_total_duration - acc
        if length <= remain:
            normalized.append(seg)
            acc += length
        else:
            # 잘라서 일부만 사용
            new_end = seg["start"] + remain
            normalized.append(
                {
                    "start": seg["start"],
                    "end": new_end,
                    "reason": seg.get("reason", ""),
                }
            )
            acc += remain
            break

    print("\n===== DEBUG: normalized segments RESULT =====")
    print(normalized)
    print("=============================================\n")

    return normalized


def normalize_segments_strict(segments, max_total_duration, video_duration):
    """
    GPT가 준 segments 로 N초를 다 못 채우면
    남은 시간을 뒤쪽 fallback segment로 채우는 버전.
    """
    segs = normalize_segments(segments, max_total_duration, video_duration)

    total = sum(s["end"] - s["start"] for s in segs)
    remain = max_total_duration - total

    if remain <= 0:
        return segs  # 이미 충분하거나 초과 절단됨

    # 🔥 남은 시간을 채울 fallback 생성
    # 영상 뒤에서 남은 시간 잘라오기
    if video_duration > 0:
        fallback_start = segs[-1]["end"] if segs else 0.0
        fallback_end = min(fallback_start + remain, video_duration)

        if fallback_end > fallback_start:
            segs.append({
                "start": fallback_start,
                "end": fallback_end,
                "reason": "auto_fill"
            })

    return segs


def cut_clip(video_path: str, start: float, end: float, out_path: str) -> None:
    """
    ffmpeg 로 구간 자르기
    ffmpeg -i input -ss START -to END -c copy out
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        video_path,
        "-ss",
        f"{start:.3f}",
        "-to",
        f"{end:.3f}",
        "-c",
        "copy",
        out_path,
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

def concat_clips(file_list_path: str, out_path: str) -> None:
    """
    ffmpeg concat demuxer 방식으로 여러 클립 병합
    ffmpeg -f concat -safe 0 -i list.txt -c copy out
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        file_list_path,
        "-c",
        "copy",
        out_path,
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)


def normalize_gpt_sets(all_sets, highlight_count, duration, video_duration):
    print("\n===== DEBUG: normalize_gpt_sets INPUT =====")
    print("type(all_sets):", type(all_sets))
    print("value(all_sets):", all_sets)
    print("highlight_count:", highlight_count, "duration:", duration, "video_duration:", video_duration)
    print("==========================================\n")

    fixed_sets = []

    if isinstance(all_sets, list):
        for idx, item in enumerate(all_sets):
            print(f"\n-- DEBUG: raw item[{idx}] type={type(item)} value={item}")
            cleaned = []

            # 재귀적으로 dict만 뽑아내는 함수
            def extract_dicts(x):
                if isinstance(x, dict):
                    cleaned.append(x)
                    return
                if isinstance(x, (list, tuple)):
                    for v in x:
                        extract_dicts(v)

            extract_dicts(item)

            print(f"   -> cleaned dict list for item[{idx}]:", cleaned)
            if cleaned:
                fixed_sets.append(cleaned)

    print("\n===== DEBUG: fixed_sets AFTER EXTRACT =====")
    print("len(fixed_sets):", len(fixed_sets))
    print("fixed_sets:", fixed_sets)
    print("==========================================\n")

    # 개수 맞추기 (fallback)
    if len(fixed_sets) != highlight_count:
        print("⚠️ 정규화 후 개수 불일치 → fallback 생성")
        fixed_sets = []
        slice_len = duration if video_duration <= 0 else min(duration, video_duration)
        for i in range(highlight_count):
            fs = [{"start": 0.0, "end": float(slice_len), "reason": f"fallback_{i+1}"}]
            fixed_sets.append(fs)

    print("\n===== DEBUG: fixed_sets FINAL =====")
    print("len(fixed_sets):", len(fixed_sets))
    print("fixed_sets:", fixed_sets)
    print("===================================\n")

    return fixed_sets


# -----------------------------
# [3️⃣] 하이라이트 생성
# -----------------------------
import os
import json
import uuid
import subprocess
from fastapi import Form
from fastapi.responses import JSONResponse
from openai import OpenAI

# ★ 필요한 유틸: 반드시 기존 프로젝트에서 import 처리
# download_video_from_s3, get_video_duration, cut_clip, concat_clips
# normalize_segments_strict, extract_json_from_text, get_s3_client, BUCKET_NAME

# 🔥 썸네일 생성 함수 추가
def generate_thumbnail(video_path, output_path, time="00:00:01"):
    cmd = [
        "ffmpeg", "-y",
        "-ss", time,
        "-i", video_path,
        "-frames:v", "1",
        output_path,
    ]
    subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


@app.post("/highlight")
async def highlight(
    focus: str = Form(...),
    duration: int = Form(...),
    highlight_count: int = Form(1),
    url: str = Form(...),
    segments_json: str = Form("[]"),
    full_text: str = Form(""),
):
    """
    최적화 버전:
    - 영상 다운로드
    - STT 없음 (segments_json + full_text 사용)
    - GPT로 다중 하이라이트 구간 생성
    - ffmpeg로 자르기 + 썸네일 생성
    - S3 업로드 (Short-ID 방식)
    """
    video_path = None
    temp_files = []

    try:
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

        print("\n========== FAST /highlight 호출 ==========")
        print("focus:", focus)
        print("duration:", duration)
        print("highlight_count:", highlight_count)
        print("url:", url)
        print("segments_json length:", len(segments_json))
        print("full_text length:", len(full_text))
        print("==========================================\n")

        # 1️⃣ S3 → 로컬 다운로드
        video_path = download_video_from_s3(url)
        print("DEBUG: downloaded video_path =", video_path)

        original_duration = get_video_duration(video_path)
        print("DEBUG: original_duration =", original_duration)

        # 2️⃣ segments 파싱
        try:
            segments = json.loads(segments_json)
        except:
            print("❌ segments_json 파싱 실패 → 빈 배열 사용")
            segments = []

        # 3️⃣ GPT 하이라이트 생성 요청
        highlight_prompt = f"""
너는 영상 편집 도우미 AI야.

사용자가 원하는 조건:
- 초점: "{focus}"
- 각 하이라이트 길이: {duration}초
- 하이라이트 개수: {highlight_count}개

주어진 segments를 바탕으로,
서로 다른 분위기/주제를 가진 하이라이트 묶음을 {highlight_count}개 만들어줘.

반드시 다음 JSON 형식으로만 답변해줘:

[
  [
    {{"start": 10.5, "end": 20.0, "reason": "웃긴 장면"}}
  ],
  [
    {{"start": 100.0, "end": 118.0, "reason": "감동 장면"}}
  ]
]
        """

        gpt_res = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": highlight_prompt}],
            temperature=0.3,
        )

        raw = gpt_res.choices[0].message.content or ""
        print("===== RAW GPT RESPONSE =====")
        print(raw)
        print("============================")

        # JSON 추출
        json_str = extract_json_from_text(raw)

        try:
            all_highlight_sets = json.loads(json_str)
        except:
            all_highlight_sets = []

        # fallback
        if not isinstance(all_highlight_sets, list) or len(all_highlight_sets) != highlight_count:
            fallback_end = float(min(duration, original_duration))
            all_highlight_sets = [
                [{"start": 0.0, "end": fallback_end, "reason": "fallback"}]
                for _ in range(highlight_count)
            ]

        # 4️⃣ Summary 생성
        summary_prompt = f"""
다음 대본을 매우 간단히 요약하고 키워드 5개만 JSON으로 반환해.

형식:
{{
  "summary": "...",
  "keywords": ["...", "..."]
}}

대본:
{full_text[:3000]}
"""
        sum_res = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": summary_prompt}],
            temperature=0.3,
        )

        raw_summary = sum_res.choices[0].message.content or ""
        summary_json_str = extract_json_from_text(raw_summary)

        try:
            summary_info = json.loads(summary_json_str)
        except:
            summary_info = {"summary": raw_summary, "keywords": []}

        if not isinstance(summary_info, dict):
            summary_info = {"summary": raw_summary, "keywords": []}

        print("===== summary_info =====")
        print(summary_info)
        print("========================\n")

        # 5️⃣ Clip 생성 + 썸네일 + S3 업로드
        s3_client = get_s3_client()
        results = []

        for idx, seg_list in enumerate(all_highlight_sets):

            normalized = normalize_segments_strict(
                seg_list,
                max_total_duration=duration,
                video_duration=original_duration,
            )

            merged_path = f"/tmp/hl_{uuid.uuid4()}.mp4"
            clip_paths = []

            # cut
            for seg in normalized:
                start = float(seg["start"])
                end = float(seg["end"])
                if end <= start:
                    continue

                clip_path = f"/tmp/cut_{uuid.uuid4()}.mp4"
                cut_clip(video_path, start, end, clip_path)
                clip_paths.append(clip_path)
                temp_files.append(clip_path)

            # fallback
            if not clip_paths:
                fallback_path = f"/tmp/cut_{uuid.uuid4()}.mp4"
                cut_clip(video_path, 0.0, min(duration, original_duration), fallback_path)
                clip_paths.append(fallback_path)
                temp_files.append(fallback_path)

            # concat
            list_file = f"/tmp/list_{uuid.uuid4()}.txt"
            with open(list_file, "w") as f:
                for cp in clip_paths:
                    f.write(f"file '{cp}'\n")

            concat_clips(list_file, merged_path)
            temp_files.append(list_file)
            temp_files.append(merged_path)

            # ⭐ short-id 생성
            short_id = generate_short_id(10)

            # ⭐ 썸네일 생성
            thumbnail_path = f"/tmp/thumb_{short_id}.jpg"
            generate_thumbnail(merged_path, thumbnail_path)
            temp_files.append(thumbnail_path)

            # ⭐ S3 Key를 short-id 기반으로 구성 (아주 짧음)
            highlight_key = f"hl/hl_{short_id}.mp4"
            thumbnail_key = f"hl/hl_{short_id}.jpg"

            # ⭐ 업로드
            s3_client.upload_file(
                merged_path,
                BUCKET_NAME,
                highlight_key,
                ExtraArgs={"ContentType": "video/mp4"},
            )
            s3_client.upload_file(
                thumbnail_path,
                BUCKET_NAME,
                thumbnail_key,
                ExtraArgs={"ContentType": "image/jpeg"},
            )

            hl_url = f"https://{BUCKET_NAME}.s3.ap-northeast-2.amazonaws.com/{highlight_key}"
            thumbnail_url = f"https://{BUCKET_NAME}.s3.ap-northeast-2.amazonaws.com/{thumbnail_key}"

            print("업로드 완료:", hl_url)
            print("썸네일:", thumbnail_url)

            results.append({
                "index": idx + 1,
                "duration": duration,
                "segments": normalized,
                "summary": summary_info.get("summary", ""),
                "keywords": summary_info.get("keywords", []),
                "highlight_url": hl_url,
                "thumbnail_url": thumbnail_url,
                "short_id": short_id,
            })

        return {
            "count": highlight_count,
            "results": results,
            "focus": focus,
            "requested_duration": duration,
        }

    except Exception as e:
        print("❌ highlight 오류:", e)
        return JSONResponse({"error": str(e)}, status_code=500)

    finally:
        # temp 파일들 삭제
        for f in temp_files:
            if f and os.path.exists(f):
                try: os.remove(f)
                except: pass

        if video_path and os.path.exists(video_path):
            os.remove(video_path)
    

def download_video_from_url(video_url, output_path="/tmp/temp_video.mp4"):
    if os.path.exists(output_path):
        os.remove(output_path)

    ydl_opts = {
        "outtmpl": output_path,
        "format": "bestvideo+bestaudio/best",   # 최고 화질 조합
        "merge_output_format": "mp4",           # ffmpeg로 병합
        "retries": 3,
        "noplaylist": True,
        "quiet": False,
        "cookies_from_browser": True,
        "http_headers": {
            # 👉 YouTube가 봇으로 인식하지 않게 브라우저 UA 지정
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/123.0.0.0 Safari/537.36"
            )
        },
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([video_url])
        print(f"✅ 다운로드 완료: {output_path}")
        return output_path
    except Exception as e:
        print("❌ YouTube 다운로드 실패:", e)
        raise

def generate_short_id(length=10):
    """UUID 기반 short-id 생성"""
    return uuid.uuid4().hex[:length]


# ========== 썸네일 생성 함수 ==========
def generate_thumbnail(video_path, output_path, time="00:00:01"):
    cmd = [
        "ffmpeg", "-y",
        "-ss", time,
        "-i", video_path,
        "-frames:v", "1",
        output_path,
    ]
    subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def upload_to_s3(local_path):
    s3 = get_s3_client()
    key = f"uploads/{uuid.uuid4()}_{os.path.basename(local_path)}"
    s3.upload_file(local_path, BUCKET_NAME, key, ExtraArgs={"ContentType": "video/mp4"})
    s3_url = f"https://{BUCKET_NAME}.s3.ap-northeast-2.amazonaws.com/{key}"
    print(f"✅ 업로드 완료: {s3_url}")
    return s3_url


def handle_youtube_to_s3(video_url):
    tmp_path = "/tmp/temp_video.mp4"
    try:
        local_path = download_video_from_url(video_url, tmp_path)
        s3_url = upload_to_s3(local_path)
        return s3_url
    finally:
        # 🔹 항상 임시 파일 삭제
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
            print("🧹 임시 파일 삭제 완료")


@app.post("/upload-youtube")
async def upload_youtube(video_url: str = Form(...)):
    import yt_dlp, uuid, os
    try:
        ydl_opts = {
            "format": "bestvideo+bestaudio/best",
            "merge_output_format": "mp4",
            "outtmpl": "/tmp/%(id)s.%(ext)s",
            "quiet": False,
            "noplaylist": True,
            "retries": 3,
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/123.0.0.0 Safari/537.36"
                )
            },
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=True)
            downloaded_path = ydl.prepare_filename(info)

        # ✅ S3 업로드
        s3 = get_s3_client()
        key = f"uploads/{uuid.uuid4()}_{os.path.basename(downloaded_path)}"
        s3.upload_file(downloaded_path, BUCKET_NAME, key, ExtraArgs={"ContentType": "video/mp4"})
        s3_url = f"https://{BUCKET_NAME}.s3.ap-northeast-2.amazonaws.com/{key}"

        os.remove(downloaded_path)
        return {"s3_url": s3_url}

    except Exception as e:
        print("❌ upload_youtube 실패:", e)
        return {"error": str(e)}
    

@app.post("/rag/setup")
async def rag_setup_api(url: str = Form(...)):
    """영상 URL을 받아 벡터스토어 생성"""
    try:
        result = rag_setup(video_url=url)
        return JSONResponse(content={"status": "ok", "result": result})
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


import uuid
import time
from boto3.dynamodb.conditions import Key

@app.post("/rag/ask")
async def rag_ask_api(
    question: str = Form(...),
    video_url: str = Form(...),
    user_id: str = Form("default_user")
):
    """질문과 영상URL을 받아 답변 생성 + DynamoDB 세션 누적 저장 (user→ai 정렬 고정)"""
    try:
        # ✅ 1️⃣ 기존 세션 조회 or 생성
        res = video_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
        items = res.get("Items", [])
        item = next((i for i in items if i.get("video_url") == video_url), None)

        if item and "session_id" in item:
            session_id = item["session_id"]
            print(f"🔄 기존 세션 재사용: {session_id}")
        else:
            session_id = f"rag-{int(time.time())}"
            print(f"🆕 새 세션 생성: {session_id}")
            if item:
                video_table.update_item(
                    Key={"user_id": user_id, "uploaded_at": item["uploaded_at"]},
                    UpdateExpression="SET session_id = :sid",
                    ExpressionAttributeValues={":sid": session_id},
                )

        # ✅ 2️⃣ 답변 생성
        answer = rag_ask(question=question, video_url=video_url)
        print(f"💬 RAG 답변: {answer}")

        now_iso = datetime.now(timezone.utc).isoformat()

        # ✅ 3️⃣ SortKey: 시간 + role prefix + UUID (정렬 안정성 보장)
        base_ts = int(time.time() * 1000)
        sk_user = f"{base_ts:013d}#01user#{uuid.uuid4().hex[:6]}"
        sk_ai   = f"{base_ts:013d}#02ai#{uuid.uuid4().hex[:6]}"

        # ✅ 4️⃣ DynamoDB에 저장 (user → ai 순으로 기록)
        with session_table.batch_writer() as batch:
            batch.put_item({
                "session_id": session_id,
                "timestamp": sk_user,
                "user_id": user_id,
                "video_url": video_url,
                "role": "user",
                "message": question,
                "time_full": now_iso, 
            })
            batch.put_item({
                "session_id": session_id,
                "timestamp": sk_ai,
                "user_id": user_id,
                "video_url": video_url,
                "role": "assistant",
                "message": answer,
                "time_full": now_iso, 
            })

        print(f"💾 세션({session_id}) 저장 완료 (user→ai 기록)")
        return JSONResponse(content={"answer": answer, "session_id": session_id, "time_full": now_iso})

    except Exception as e:
        print("❌ rag_ask_api 오류:", e)
        return JSONResponse(content={"error": str(e)}, status_code=500)


# 🎬 최근 영상 목록 조회
@app.get("/list_videos")
async def list_videos(user_id: str = Query(...)):
    """사용자별 업로드된 영상 목록 + 요약/STT + 하이라이트 추천 정보 포함"""
    try:
        res = video_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
        items = res.get("Items", [])
        if not items:
            return {"videos": []}

        # ✅ Decimal → float/int 변환
        items = [from_decimal(i) for i in items]

        videos = []
        for item in sorted(items, key=lambda x: x["uploaded_at"], reverse=True):
            video_info = {
                "file_name": item.get("file_name"),
                "video_url": item.get("video_url"),
                "uploaded_at": item.get("uploaded_at"),
                "status": item.get("status", "unknown"),
            }

            # ✅ 분석 완료된 경우에만 추가 정보 포함
            if item.get("status") == "completed":
                video_info.update({
                    "summary_title": item.get("summary_title", ""),
                    "summary_points": item.get("summary_points", []),
                    "segments": item.get("segments", []),
                    "recommended_focus": item.get("recommended_focus", []),
                    "recommended_duration": item.get("recommended_duration", []),
                    "duration_sec": item.get("duration_sec", 0),
                })

            videos.append(video_info)

        return {"videos": videos}

    except Exception as e:
        print("❌ list_videos 오류:", e)
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.get("/rag/history")
async def get_rag_history(
    video_url: str,
    user_id: str = "default_user"
):
    """
    특정 영상의 RAG 대화 내역 조회 (video_url → session_id → messages)
    """
    try:
        # 1️⃣ 영상 메타데이터에서 session_id 조회 (필터링 최적화)
        res = video_table.query(
            KeyConditionExpression=Key("user_id").eq(user_id),
            FilterExpression=Attr("video_url").eq(video_url)
        )
        items = res.get("Items", [])
        if not items:
            print("⚠️ 해당 영상의 메타데이터 없음:", video_url)
            return {"history": []}

        session_id = items[0].get("session_id")
        if not session_id:
            print("⚠️ 세션 ID 없음:", video_url)
            return {"history": []}

        # 2️⃣ 세션 메시지 전체 조회 (시간순 정렬)
        response = session_table.query(
            KeyConditionExpression=Key("session_id").eq(session_id)
        )
        msgs = sorted(response.get("Items", []), key=lambda x: x.get("timestamp", ""))

        # 3️⃣ 결과 구조 정리
        history = [
            {
                "role": m.get("role", ""),
                "message": m.get("message", ""),
                "timestamp": m.get("timestamp", ""),
                "time_full": m.get("time_full", None),
            }
            for m in msgs
        ]

        print(f"✅ /rag/history 응답: {len(history)}개 메시지 반환 ({session_id})")
        return {"history": history}

    except Exception as e:
        print("❌ get_rag_history 오류:", e)
        return JSONResponse(content={"error": str(e)}, status_code=500)
    

# 🗑️ 영상 + 세션 삭제
@app.delete("/delete_video")
async def delete_video(user_id: str = Form(...), file_name: str = Form(...)):
    """
    1️⃣ S3에서 영상 삭제
    2️⃣ DynamoDB(ai_video_metadata) 메타데이터 삭제
    3️⃣ 연결된 ai_video_session (RAG 대화 로그)까지 모두 삭제
    """
    try:
        s3_client = get_s3_client()

        # 1️⃣ 메타데이터 조회
        res = video_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
        item = next((i for i in res.get("Items", []) if i["file_name"] == file_name), None)

        if not item:
            return JSONResponse({"error": "해당 영상이 존재하지 않습니다."}, status_code=404)

        video_url = item["video_url"]
        session_id = item.get("session_id")
        uploaded_at = item["uploaded_at"]
        s3_key = video_url.split(f"{BUCKET_NAME}/")[-1]

        # 2️⃣ S3 객체 삭제
        try:
            s3_client.delete_object(Bucket=BUCKET_NAME, Key=s3_key)
            print(f"🧹 S3 삭제 완료: {s3_key}")
        except Exception as e:
            print("⚠️ S3 삭제 중 오류:", e)

        # 3️⃣ DynamoDB 메타데이터 삭제
        try:
            video_table.delete_item(Key={"user_id": user_id, "uploaded_at": uploaded_at})
            print(f"🧹 DynamoDB(ai_video_metadata) 삭제 완료: {file_name}")
        except Exception as e:
            print("⚠️ DynamoDB 메타데이터 삭제 오류:", e)

        # 4️⃣ RAG 세션 삭제
        deleted_count = 0
        if session_id:
            try:
                # ✅ session_id 기준 세션 전체 삭제
                session_res = session_table.query(KeyConditionExpression=Key("session_id").eq(session_id))
                for msg in session_res.get("Items", []):
                    session_table.delete_item(
                        Key={
                            "session_id": msg["session_id"],
                            "timestamp": msg["timestamp"],
                        }
                    )
                    deleted_count += 1
                print(f"🧹 세션({session_id}) 기준 삭제 완료 ({deleted_count}건)")
            except Exception as e:
                print("⚠️ 세션 삭제 오류(1차):", e)

        # 5️⃣ 혹시 남아있는 video_url 기반 세션도 제거 (보조 삭제)
        try:
            from boto3.dynamodb.conditions import Attr
            scan_res = session_table.scan(
                FilterExpression=Attr("video_url").eq(video_url)
            )
            extra_deleted = 0
            for msg in scan_res.get("Items", []):
                session_table.delete_item(
                    Key={
                        "session_id": msg["session_id"],
                        "timestamp": msg["timestamp"],
                    }
                )
                extra_deleted += 1
            if extra_deleted > 0:
                print(f"🧹 video_url 기반 세션 추가 삭제 완료 ({extra_deleted}건)")
        except Exception as e:
            print("⚠️ video_url 기반 세션 삭제 오류:", e)

        total_deleted = deleted_count + extra_deleted
        print(f"✅ 총 세션 삭제 건수: {total_deleted}")

        return {"message": f"✅ {file_name} 및 관련 세션 완전 삭제 완료 ({total_deleted}건)"}

    except Exception as e:
        print("❌ delete_video 에러:", e)
        return JSONResponse({"error": str(e)}, status_code=500)


# 🎥 업로드 완료 후 메타데이터 자동 저장
def save_video_metadata(
    url: str,
    file_name: str,
    status: str = "completed",
    summary: str = "",
    extra_fields: dict | None = None
):
    """영상 메타데이터를 DynamoDB에 저장"""
    try:
        item = {
            "user_id": "default_user",
            "uploaded_at": datetime.now().isoformat(),
            "video_url": url,
            "file_name": file_name,
            "status": status,
            "session_id": f"rag-{datetime.now().strftime('%Y%m%d%H%M%S')}",
            "summary": summary,
        }

        if extra_fields:
            item.update(extra_fields)

        # ✅ float → Decimal 변환 (DynamoDB 제한 회피)
        safe_item = to_decimal(item)

        video_table.put_item(Item=safe_item)
        print(f"✅ DynamoDB 저장 완료: {file_name}")

    except Exception as e:
        print("⚠️ DynamoDB 저장 실패:", e)

from fastapi.responses import JSONResponse
from starlette.middleware.cors import CORSMiddleware

@app.exception_handler(Exception)
async def custom_exception_handler(request, exc):
    print("🔥 Unhandled error:", exc)
    return JSONResponse(
        status_code=500,
        content={"error": str(exc)},
        headers={"Access-Control-Allow-Origin": "*"}
    )