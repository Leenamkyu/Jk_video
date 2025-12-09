import os
import hashlib
import json
import requests
import tempfile
import subprocess
import glob
import shlex
import shutil
from datetime import datetime
from dotenv import load_dotenv
from openai import OpenAI
from langchain_community.vectorstores import FAISS
from langchain_community.embeddings import OpenAIEmbeddings
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from mcp.server.fastmcp import FastMCP
import boto3

mcp = FastMCP("setup")

# 환경변수 로드
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(dotenv_path=ENV_PATH)

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
VECTOR_DIR = "/tmp/vector_store"
BUCKET_NAME = "ai-class-video-uploads"
DDB_TABLE = "ai_rag_session"

# ------------------------------------------------------
# [유틸] 오디오 추출
# ------------------------------------------------------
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
    return audio_path

# ------------------------------------------------------
# [유틸] Whisper 변환
# ------------------------------------------------------
def transcribe_audio(audio_path):
    with open(audio_path, "rb") as f:
        result = client.audio.transcriptions.create(model="whisper-1", file=f)
    return result.text

# ------------------------------------------------------
# [유틸] Vectorstore → S3 업로드
# ------------------------------------------------------
def upload_vectorstore_to_s3(local_dir: str, session_id: str):
    s3_client = boto3.client(
        "s3",
        region_name="ap-northeast-2",
        aws_access_key_id=os.getenv("ID"),
        aws_secret_access_key=os.getenv("SECRET"),
    )
    for fname in ["index.faiss", "index.pkl"]:
        local_path = os.path.join(local_dir, fname)
        if os.path.exists(local_path):
            s3_client.upload_file(local_path, BUCKET_NAME, f"vector_store/{session_id}/{fname}")
    print(f"✅ Vectorstore 업로드 완료: s3://{BUCKET_NAME}/vector_store/{session_id}/")


def get_fulltext_from_metadata(video_url: str) -> str | None:
    """ai_video_metadata에서 full_text 가져오기"""
    try:
        dynamo = boto3.resource(
            "dynamodb",
            region_name="ap-northeast-2",
            aws_access_key_id=os.getenv("ID"),
            aws_secret_access_key=os.getenv("SECRET"),
        )
        table = dynamo.Table("ai_video_metadata")

        # user_id = "default_user" 고정된 스키마이므로 query로 조회
        res = table.query(
            KeyConditionExpression=boto3.dynamodb.conditions.Key("user_id").eq("default_user")
        )
        items = res.get("Items", [])

        # video_url 매칭되는 row 찾기
        for item in items:
            if item.get("video_url") == video_url:
                extra = item.get("extra_fields", {})
                if "full_text" in extra:
                    return extra["full_text"]
                return None

        return None

    except Exception as e:
        print("❌ ai_video_metadata 조회 실패:", e)
        return None


# ------------------------------------------------------
# [유틸] DynamoDB에 세션 정보 저장
# ------------------------------------------------------
def save_rag_session_to_dynamo(user_id: str, video_url: str, video_hash: str, session_id: str):
    try:
        dynamo = boto3.resource(
            "dynamodb",
            region_name="ap-northeast-2",
            aws_access_key_id=os.getenv("ID"),
            aws_secret_access_key=os.getenv("SECRET"),
        )
        table = dynamo.Table(DDB_TABLE)

        item = {
            "user_id": user_id,
            "session_id": session_id,
            "video_url": video_url,
            "video_hash": video_hash,
            "s3_path": f"vector_store/{video_hash}/",
            "created_at": datetime.now().isoformat(),
        }

        table.put_item(Item=item)
        print("✅ RAG 세션 정보 DynamoDB 기록 완료:", item)
    except Exception as e:
        print("⚠️ DynamoDB 기록 실패:", e)


def get_video_metadata_from_dynamo(video_url: str):
    """video_url 기준으로 DynamoDB에 저장된 메타데이터를 가져옴 (스키마 무관 안전 버전)"""
    try:
        dynamo = boto3.resource(
            "dynamodb",
            region_name="ap-northeast-2",
            aws_access_key_id=os.getenv("ID"),
            aws_secret_access_key=os.getenv("SECRET"),
        )
        table = dynamo.Table(DDB_TABLE)

        # ✅ get_item 대신 scan 사용 (session_id가 PK일 경우 호환)
        response = table.scan(
            FilterExpression=boto3.dynamodb.conditions.Attr("video_url").eq(video_url)
        )

        items = response.get("Items", [])
        if not items:
            print("⚠️ DynamoDB에서 해당 video_url 항목 없음")
            return None

        print(f"✅ DynamoDB에서 {len(items)}개 항목 검색됨")
        return items[0]

    except Exception as e:
        print("❌ DynamoDB 조회 실패:", e)
        return None


# ------------------------------------------------------
# [MCP 툴] RAG Setup
# ------------------------------------------------------
@mcp.tool()
def rag_setup(video_url: str) -> str:
    """영상 URL을 받아 벡터스토어를 생성하고 S3 + DynamoDB에 저장"""
    print(f"🎬 RAG Setup 시작: {video_url}")

    # ---- 세션 및 경로 ----
    video_hash = hashlib.md5(video_url.encode()).hexdigest()[:10]
    session_id = f"rag-{datetime.now().strftime('%Y%m%d%H%M%S')}"
    vector_dir = os.path.join(VECTOR_DIR, video_hash)
    os.makedirs(vector_dir, exist_ok=True)

    # ---- 캐시 존재 시 즉시 반환 ----
    if os.path.exists(os.path.join(vector_dir, "index.faiss")):
        print(f"♻️ 캐시된 벡터스토어 존재: {vector_dir}")
        save_rag_session_to_dynamo("default_user", video_url, video_hash, session_id)
        return json.dumps({"status": "cached", "session_id": session_id, "path": vector_dir})

    # ------------------------------------------------------
    # ① DynamoDB에서 full_text 불러오기 시도
    # ------------------------------------------------------
    def get_text_from_dynamo(url):
        try:
            dynamo = boto3.resource(
                "dynamodb",
                region_name="ap-northeast-2",
                aws_access_key_id=os.getenv("ID"),
                aws_secret_access_key=os.getenv("SECRET"),
            )
            table = dynamo.Table(DDB_TABLE)
            res = table.scan(
                FilterExpression=boto3.dynamodb.conditions.Attr("video_url").eq(url)
            )
            items = res.get("Items", [])
            if not items:
                print("⚠️ DynamoDB에서 해당 video_url 항목 없음")
                return None
            item = items[0]
            if "extra_fields" in item and "full_text" in item["extra_fields"]:
                return item["extra_fields"]["full_text"]
            return None
        except Exception as e:
            print("❌ DynamoDB 조회 실패:", e)
            return None

    text = get_fulltext_from_metadata(video_url)

    # ------------------------------------------------------
    # ② full_text가 없고, URL 입력이면 Whisper STT 실행
    # ------------------------------------------------------
    if not text and video_url.startswith("http"):
        print("🌐 URL 기반 영상 감지 — Whisper STT 실행 시작")
        try:
            import tempfile, requests, subprocess

            # 영상 다운로드
            with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as tmp:
                print(f"📥 영상 다운로드 중... ({video_url})")
                r = requests.get(video_url, stream=True, timeout=60)
                r.raise_for_status()
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        tmp.write(chunk)
                tmp_path = tmp.name

            # 오디오 추출
            audio_path = f"/tmp/{video_hash}.wav"
            cmd = [
                "/usr/bin/ffmpeg", "-y",
                "-i", tmp_path,
                "-acodec", "pcm_s16le",
                "-ac", "1",
                "-ar", "16000",
                audio_path,
            ]
            subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
            print("🎧 오디오 추출 완료")

            # Whisper 변환
            with open(audio_path, "rb") as f:
                result = client.audio.transcriptions.create(model="whisper-1", file=f)
                text = result.text
            print(f"🧠 Whisper STT 완료 (길이: {len(text)})")

            # DynamoDB에 full_text 저장
            dynamo = boto3.resource(
                "dynamodb",
                region_name="ap-northeast-2",
                aws_access_key_id=os.getenv("ID"),
                aws_secret_access_key=os.getenv("SECRET"),
            )
            table = dynamo.Table(DDB_TABLE)
            table.put_item(
                Item={
                    "session_id": session_id,
                    "user_id": "default_user",
                    "video_url": video_url,
                    "video_hash": video_hash,
                    "s3_path": f"vector_store/{video_hash}/",
                    "extra_fields": {"full_text": text},
                    "created_at": datetime.now().isoformat(),
                }
            )
            print("✅ DynamoDB에 Whisper 결과 저장 완료")

        except Exception as e:
            print("❌ Whisper 처리 실패:", e)
            return json.dumps({"status": "error", "error": str(e)})

    # ------------------------------------------------------
    # ③ 여전히 text가 없으면 종료
    # ------------------------------------------------------
    if not text:
        msg = "full_text가 DynamoDB에 없음 (먼저 /analyze 실행 필요)"
        print("❌", msg)
        return json.dumps({"status": "error", "error": msg})

    # ------------------------------------------------------
    # ④ 텍스트 분할 + 임베딩 + 업로드
    # ------------------------------------------------------
    print("📚 벡터스토어 생성 중...")
    splitter = RecursiveCharacterTextSplitter(chunk_size=1200, chunk_overlap=100)
    docs = [Document(page_content=c) for c in splitter.split_text(text)]
    print(f"✂️ 총 {len(docs)}개 청크")

    embeddings = OpenAIEmbeddings(model="text-embedding-3-small")
    vectorstore = FAISS.from_documents(docs, embeddings)
    vectorstore.save_local(vector_dir)
    print("✅ 로컬 벡터스토어 저장 완료:", vector_dir)

    # S3 업로드 & DynamoDB 기록
    upload_vectorstore_to_s3(vector_dir, video_hash)
    save_rag_session_to_dynamo("default_user", video_url, video_hash, session_id)

    result = {"status": "ok", "chunks": len(docs), "path": vector_dir, "session_id": session_id}
    print("✅ RAG 벡터스토어 생성 완료:", result)
    return json.dumps(result)