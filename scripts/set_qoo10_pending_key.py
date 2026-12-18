"""새 Qoo10 API-Key 를 시험용 칸(qoo10_credentials.pending_api_key)에 저장 — 운영 키는 그대로.

사용: python scripts/set_qoo10_pending_key.py <키 파일>   (파일은 저장 후 직접 삭제)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if __name__ == '__main__':
    if len(sys.argv) < 2:
        sys.exit('사용: python scripts/set_qoo10_pending_key.py <키 파일>')
    key = open(sys.argv[1], encoding='utf-8').read().strip()
    if len(key) < 20:
        sys.exit('키 파일이 비었거나 형식이 이상합니다')
    from qoo10 import api_client as qapi
    ok = qapi.save_pending_key(key)
    print(f"시험용 키 저장 {'완료' if ok else '실패'} (길이 {len(key)}). 키 파일은 삭제하세요: {sys.argv[1]}")
