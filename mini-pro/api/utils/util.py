# 맨 위 import들 근처에 추가
from decimal import Decimal

# 🔹 float → Decimal 변환 (DynamoDB 저장용)
def to_decimal(obj):
    if isinstance(obj, float):
        return Decimal(str(obj))
    elif isinstance(obj, list):
        return [to_decimal(x) for x in obj]
    elif isinstance(obj, dict):
        return {k: to_decimal(v) for k, v in obj.items()}
    return obj


# 🔹 Decimal → float/int 변환 (API 응답용)
def from_decimal(obj):
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    elif isinstance(obj, list):
        return [from_decimal(x) for x in obj]
    elif isinstance(obj, dict):
        return {k: from_decimal(v) for k, v in obj.items()}
    return obj