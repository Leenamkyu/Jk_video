import os
import json
import hashlib
import boto3
from dotenv import load_dotenv
from openai import OpenAI
from langchain_community.vectorstores import FAISS
from langchain_community.embeddings import OpenAIEmbeddings
from mcp.server.fastmcp import FastMCP
from boto3.dynamodb.conditions import Key

mcp = FastMCP("ask")

# 환경변수 로드
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(dotenv_path=ENV_PATH)

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
VECTOR_DIR = "/tmp/vector_store"
BUCKET_NAME = "ai-class-video-uploads"
DDB_TABLE = "ai_rag_session"

# ------------------------------------------------------
# [유틸] DynamoDB에서 vectorstore 경로 조회
# ------------------------------------------------------
def get_vectorstore_path_from_dynamo(video_url):
    try:
        dynamo = boto3.resource(
            "dynamodb",
            region_name="ap-northeast-2",
            aws_access_key_id=os.getenv("ID"),
            aws_secret_access_key=os.getenv("SECRET"),
        )
        table = dynamo.Table(DDB_TABLE)
        video_hash = hashlib.md5(video_url.encode()).hexdigest()[:10]

        res = table.scan(
            FilterExpression=Key("video_hash").eq(video_hash)
        )
        items = res.get("Items", [])
        if items:
            s3_path = items[0]["s3_path"]
            return s3_path, video_hash
        return f"vector_store/{video_hash}/", video_hash
    except Exception as e:
        print("⚠️ DynamoDB 조회 실패:", e)
        return f"vector_store/{hashlib.md5(video_url.encode()).hexdigest()[:10]}/", None

# ------------------------------------------------------
# [유틸] S3 → 로컬 복원
# ------------------------------------------------------
def restore_vectorstore_from_s3(s3_path: str, session_id: str):
    """S3에서 vectorstore를 복원 (없으면 에러)"""
    s3_client = boto3.client(
        "s3",
        region_name="ap-northeast-2",
        aws_access_key_id=os.getenv("ID"),
        aws_secret_access_key=os.getenv("SECRET"),
    )
    local_dir = os.path.join(VECTOR_DIR, session_id)
    os.makedirs(local_dir, exist_ok=True)

    for fname in ["index.faiss", "index.pkl"]:
        local_path = os.path.join(local_dir, fname)
        s3_key = f"{s3_path}{fname}" if not s3_path.endswith("/") else f"{s3_path}{fname}"
        if not os.path.exists(local_path):
            try:
                s3_client.download_file(BUCKET_NAME, s3_key, local_path)
                print(f"✅ S3에서 복원 완료: {fname}")
            except Exception as e:
                print(f"❌ S3 복원 실패 ({fname}):", e)
                return False
    return True

# ------------------------------------------------------
# [MCP 툴] RAG Ask
# ------------------------------------------------------
@mcp.tool()
def rag_ask(question: str, video_url: str) -> str:
    """FAISS 기반 RAG 질의 응답"""
    if not video_url:
        return json.dumps({"error": "❌ video_url is required"})

    s3_path, video_hash = get_vectorstore_path_from_dynamo(video_url)
    vector_dir = os.path.join(VECTOR_DIR, video_hash)
    index_path = os.path.join(vector_dir, "index.faiss")

    # ❗ 없으면 S3에서 복원 시도
    if not os.path.exists(index_path):
        print(f"⚠️ {index_path} 없음 → S3({s3_path})에서 복원 시도")
        success = restore_vectorstore_from_s3(s3_path, video_hash)
        if not success:
            return json.dumps({"error": f"❌ Vectorstore not found for {video_hash} (S3/DynamoDB에도 없음)"})

    embeddings = OpenAIEmbeddings(model="text-embedding-3-small")
    vectorstore = FAISS.load_local(vector_dir, embeddings, allow_dangerous_deserialization=True)

    # 🔍 검색
    docs = vectorstore.similarity_search(question, k=3)
    context = "\n\n".join([d.page_content for d in docs])

    prompt = f"""
너는 영상의 자막 내용을 기반으로 질문에 답변하는 AI야.
다음은 영상의 일부 대본이야:

{context}

질문: {question}

위 내용을 참고해 자연스럽고 정확하게 대답해줘.
"""

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
    )

    answer = response.choices[0].message.content.strip()
    print(f"💬 RAG 답변: {answer}")
    return answer
