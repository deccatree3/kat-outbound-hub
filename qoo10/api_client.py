"""
Qoo10 QAPI 클라이언트 (정식 모듈).

검증된 호출 흐름:
  - 인증: QSM 발급 인증키(GiosisCertificationKey=api_key)를 그대로 'key' 로 사용
  - 신규 주문: ShippingBasic.GetShippingInfo_v2 (ShippingStat=2 = 배송요청)
  - 송장 등록: ShippingBasic.SetSendingInfo (OrderNo + ShippingCorp + TrackingNo)

⚠️ 2026-12-17 인증 모델 변경 (실파일 검증):
  레거시 CertificationAPI.CreateCertificationKey(user_id+pwd → 단기 SAK) 는
  이제 ResultCode=-2 'システムエラー' 만 반환(비번 정오 무관)하여 폐기됨.
  → get_sak() 은 발급 인증키(api_key)를 그대로 반환하고, 모든 호출은 key=api_key.
  KSE OMS 가 정상 동작하던 이유도 이 직접 키 방식이기 때문.
  user_id/password 는 API 호출에 더 이상 사용되지 않음(DB 보관/만료표시용).

자격증명: config.json (qoo10_api_key / qoo10_user_id / qoo10_password)
또는 환경변수 QOO10_API_KEY / QOO10_USER_ID / QOO10_PASSWORD.
"""
import os
import sys
import json
import datetime
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

import requests

# DB 헬퍼 (지연 import — DB 미사용 환경에서도 import 자체는 동작하도록)
_DB_AVAILABLE = None


def _try_import_pg():
    global _DB_AVAILABLE
    if _DB_AVAILABLE is not None:
        return _DB_AVAILABLE
    try:
        _here = os.path.dirname(os.path.abspath(__file__))
        _base = os.path.dirname(_here)
        if os.path.join(_base, 'db') not in sys.path:
            sys.path.insert(0, os.path.join(_base, 'db'))
        import pg as _pg  # type: ignore
        _DB_AVAILABLE = _pg
    except Exception:
        _DB_AVAILABLE = False
    return _DB_AVAILABLE

BASE_URL = "https://api.qoo10.jp/GMKT.INC.Front.QAPIService/ebayjapan.qapi"
CERT_URL = f"{BASE_URL}/CertificationAPI.CreateCertificationKey"

# ShippingStat 값 매핑 (2026-04-30 검증)
SHIPPING_STAT_REQUEST = "2"   # On request — 배송요청 (KSE 출고요청 전 신규 주문)
SHIPPING_STAT_DELIVERY = "4"  # On delivery — 배송중 (송장 등록 후 자동 전이)
SHIPPING_STAT_DELIVERED = "5" # Delivered — 배송완료 (배송중 이후 전이, 송장 이미 등록됨)

# 배송회사 코드 (Qoo10 측 인식)
SHIPPING_CORP_SAGAWA = "Sagawa"


def _config_path() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), 'config.json')


CREDS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS qoo10_credentials (
    id INTEGER PRIMARY KEY,
    api_key TEXT,
    user_id TEXT,
    password TEXT,
    expires_at DATE,
    updated_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')
);
"""


def _ensure_creds_table():
    pg = _try_import_pg()
    if not pg:
        return False
    try:
        conn = pg.connect()
        with conn.cursor() as cur:
            cur.execute(CREDS_TABLE_DDL)
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False


def archive_api_key(old_key: str) -> bool:
    """이전 API-Key 보관(qoo10_credentials.prev_api_key). 덮어쓰기 전에 호출."""
    pg = _try_import_pg()
    if not pg or not old_key:
        return False
    try:
        _ensure_creds_table()
        conn = pg.connect()
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE qoo10_credentials ADD COLUMN IF NOT EXISTS prev_api_key TEXT")
            cur.execute("ALTER TABLE qoo10_credentials ADD COLUMN IF NOT EXISTS prev_saved_at TIMESTAMP")
            cur.execute("""UPDATE qoo10_credentials SET prev_api_key = %s,
                           prev_saved_at = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul') WHERE id = 1""", (old_key,))
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False


def load_prev_key() -> Optional[str]:
    pg = _try_import_pg()
    if not pg:
        return None
    try:
        conn = pg.connect(autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_name='qoo10_credentials' AND column_name='prev_api_key'")
            if not cur.fetchone():
                return None
            cur.execute("SELECT prev_api_key FROM qoo10_credentials WHERE id = 1")
            row = cur.fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None


def save_pending_key(api_key: str) -> bool:
    """새 API-Key 시험용 칸(qoo10_credentials.pending_api_key)에 저장 — 운영 키(api_key)는 그대로.
    새 키 사용법(키 단독 / 키+QSM ID·비번 등) 확인 전까지 기존 채널·자동 송장등록이 멈추지 않게."""
    pg = _try_import_pg()
    if not pg:
        return False
    try:
        _ensure_creds_table()
        conn = pg.connect()
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE qoo10_credentials ADD COLUMN IF NOT EXISTS pending_api_key TEXT")
            cur.execute("ALTER TABLE qoo10_credentials ADD COLUMN IF NOT EXISTS pending_saved_at TIMESTAMP")
            cur.execute("""INSERT INTO qoo10_credentials (id, pending_api_key, pending_saved_at)
                           VALUES (1, %s, (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul'))
                           ON CONFLICT (id) DO UPDATE SET pending_api_key = EXCLUDED.pending_api_key,
                               pending_saved_at = EXCLUDED.pending_saved_at""", (api_key,))
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False


def load_pending_key() -> Optional[str]:
    pg = _try_import_pg()
    if not pg:
        return None
    try:
        conn = pg.connect(autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_name='qoo10_credentials' AND column_name='pending_api_key'")
            if not cur.fetchone():
                return None
            cur.execute("SELECT pending_api_key FROM qoo10_credentials WHERE id = 1")
            row = cur.fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None


def load_credentials_from_db() -> Dict:
    """DB에서 단일 자격증명 행 로드. 없으면 빈 dict 반환."""
    pg = _try_import_pg()
    if not pg:
        return {}
    try:
        _ensure_creds_table()
        conn = pg.connect(autocommit=True)
        with conn.cursor() as cur:
            cur.execute("""
                SELECT api_key, user_id, password, expires_at, updated_at
                FROM qoo10_credentials WHERE id = 1
            """)
            row = cur.fetchone()
        conn.close()
        if not row:
            return {}
        return {
            'api_key': row[0], 'user_id': row[1], 'password': row[2],
            'expires_at': row[3], 'updated_at': row[4],
        }
    except Exception:
        return {}


def save_credentials_to_db(api_key: Optional[str] = None,
                           user_id: Optional[str] = None,
                           password: Optional[str] = None,
                           expires_at: Optional[datetime.date] = None) -> bool:
    """DB에 자격증명 upsert. 빈 값(None/'')은 기존 값 유지.
    True/False 반환.
    """
    pg = _try_import_pg()
    if not pg:
        return False
    _ensure_creds_table()
    existing = load_credentials_from_db()
    new_api = api_key if api_key else existing.get('api_key')
    # 운영 키를 바꾸면 이전 키는 지우지 않고 보관 칸(prev_api_key)에 남긴다(나중에 복사해 쓸 수 있게)
    if existing.get('api_key') and new_api != existing.get('api_key'):
        archive_api_key(existing['api_key'])
    new_uid = user_id if user_id else existing.get('user_id')
    new_pw = password if password else existing.get('password')
    new_exp = expires_at if expires_at is not None else existing.get('expires_at')
    try:
        conn = pg.connect()
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO qoo10_credentials (id, api_key, user_id, password, expires_at, updated_at)
                VALUES (1, %s, %s, %s, %s, (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul'))
                ON CONFLICT (id) DO UPDATE SET
                    api_key = EXCLUDED.api_key,
                    user_id = EXCLUDED.user_id,
                    password = EXCLUDED.password,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')
            """, (new_api, new_uid, new_pw, new_exp))
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False


def get_credentials_status() -> Dict:
    """UI 표시용 상태 dict.
    반환: {'configured': bool, 'expires_at': date|None, 'updated_at': str|None,
           'days_remaining': int|None, 'level': 'green'/'yellow'/'red'/'expired'/None}
    """
    db = load_credentials_from_db()
    creds = load_credentials()
    configured = bool(creds.get('api_key'))   # 새 API ID 는 키만 발급(아이디·비번 불필요)
    exp = db.get('expires_at')
    days = None
    level = None
    if exp:
        # exp가 datetime.date 또는 str일 수 있음
        if isinstance(exp, str):
            try:
                exp = datetime.datetime.strptime(exp[:10], '%Y-%m-%d').date()
            except ValueError:
                exp = None
        if exp:
            days = (exp - datetime.date.today()).days
            if days < 0:
                level = 'expired'
            elif days <= 30:
                level = 'red'
            elif days <= 60:
                level = 'yellow'
            else:
                level = 'green'
    return {
        'configured': configured,
        'expires_at': exp,
        'updated_at': db.get('updated_at'),
        'days_remaining': days,
        'level': level,
    }


def load_credentials() -> Dict[str, str]:
    """자격증명 로드 우선순위: 환경변수 > Streamlit secrets > DB > config.json.
    - 운영 배포: 환경변수 또는 Streamlit secrets에 직접 주입
    - 사용자 입력: DB (사이드바 UI에서 저장)
    - 로컬 개발: config.json
    """
    creds = {'api_key': None, 'user_id': None, 'password': None}

    # 1) config.json (로컬 개발 환경)
    cfg = _config_path()
    if os.path.exists(cfg):
        try:
            with open(cfg, 'r', encoding='utf-8') as f:
                data = json.load(f)
            creds['api_key'] = data.get('qoo10_api_key')
            creds['user_id'] = data.get('qoo10_user_id')
            creds['password'] = data.get('qoo10_password')
        except (OSError, json.JSONDecodeError):
            pass

    # 2) DB (사용자가 사이드바 UI에서 저장한 값)
    db_creds = load_credentials_from_db()
    if db_creds.get('api_key'):
        creds['api_key'] = db_creds['api_key']
    if db_creds.get('user_id'):
        creds['user_id'] = db_creds['user_id']
    if db_creds.get('password'):
        creds['password'] = db_creds['password']

    # 3) Streamlit secrets (Cloud 환경 또는 .streamlit/secrets.toml)
    try:
        import streamlit as _st  # type: ignore
        try:
            sec = _st.secrets
            for key, dest in (('QOO10_API_KEY', 'api_key'),
                              ('QOO10_USER_ID', 'user_id'),
                              ('QOO10_PASSWORD', 'password')):
                v = None
                try:
                    v = sec.get(key) if hasattr(sec, 'get') else sec[key]
                except (KeyError, FileNotFoundError, Exception):
                    v = None
                if v:
                    creds[dest] = v
        except (FileNotFoundError, Exception):
            pass
    except ImportError:
        pass

    # 4) 환경변수 (최우선 — 명시적 override 의도로 간주)
    creds['api_key'] = os.environ.get('QOO10_API_KEY') or creds['api_key']
    creds['user_id'] = os.environ.get('QOO10_USER_ID') or creds['user_id']
    creds['password'] = os.environ.get('QOO10_PASSWORD') or creds['password']
    return creds


def is_reissued_key(api_key: Optional[str] = None) -> bool:
    """재발급된 새 큐텐 API ID 인지. 큐텐 공지: 기존 인증키(Certification Key)는 100자 이상 → 사용 불가,
    새 API ID 는 그보다 짧다(Bh…로 시작). 통합 채널·신규 cron 은 새 키일 때만 운영한다."""
    key = api_key if api_key is not None else (load_credentials().get('api_key') or '')
    return bool(key) and len(key.strip()) < 100


def has_credentials() -> bool:
    """API 호출 가능 여부. 새 API Key(100자 미만)는 QSM ID·비밀번호까지 있어야 인증키 발급 가능."""
    c = load_credentials()
    if not c.get('api_key'):
        return False
    if is_reissued_key(c['api_key']):
        return bool(c.get('user_id') and c.get('password'))
    return True


_SAK_CACHE: Dict[str, tuple] = {}   # api_key → (sak, 발급 시각)
SAK_TTL_SEC = 3600


def issue_sak(api_key: str, user_id: str, password: str) -> str:
    """CertificationAPI.CreateCertificationKey: API Key + QSM ID + QSM 비밀번호 → 인증키(SAK).
    2026-12-18 실검증: 새 API Key(Bh…g_3_, 52자)로 발급 code=0 → 132자 SAK → 조회 SUCCESS
    (새 키를 key 로 직접 쓰면 인식 안 됨). 구형 128자 키로는 이 메서드가 -2."""
    r = requests.get(BASE_URL, params={
        'v': '1.0', 'returnType': 'json', 'method': 'CertificationAPI.CreateCertificationKey',
        'key': api_key, 'user_id': user_id, 'pwd': password}, timeout=30)
    try:
        d = json.loads(r.text)
    except json.JSONDecodeError:
        raise RuntimeError(f"인증키 발급 응답 오류 HTTP {r.status_code}")
    sak = d.get('ResultObject')
    if str(d.get('ResultCode')) != '0' or not isinstance(sak, str) or not sak:
        raise RuntimeError(f"인증키 발급 실패: {d.get('ResultCode')} {d.get('ResultMsg')}")
    return sak


def get_sak(api_key: Optional[str] = None,
            user_id: Optional[str] = None,
            password: Optional[str] = None) -> str:
    """API 호출용 인증키(key) 반환.

    - 새 API Key(100자 미만, Bh…g_3_): QSM ID·비밀번호로 CreateCertificationKey → SAK 발급(1시간 캐시).
      KSE OMS 가 큐텐 쓰기에 성공하는 방식과 같다(키+ID/비번).
    - 구형 인증키(100자 이상): 예전처럼 그대로 key 로 사용(읽기만 되고 쓰기는 -10016 거부 관측).
    인자 미지정 시 load_credentials() 에서 로드. api_key 없으면 RuntimeError.
    """
    import time
    c = None
    if not api_key:
        c = load_credentials()
        api_key = c.get('api_key')
    if not api_key:
        raise RuntimeError("Qoo10 API 인증키(api_key)가 없습니다")
    if not is_reissued_key(api_key):
        return api_key
    cached = _SAK_CACHE.get(api_key)
    if cached and time.time() - cached[1] < SAK_TTL_SEC:
        return cached[0]
    if not (user_id and password):
        c = c or load_credentials()
        user_id, password = user_id or c.get('user_id'), password or c.get('password')
    if not (user_id and password):
        raise RuntimeError("새 Qoo10 API Key 는 QSM ID·비밀번호가 있어야 인증키를 발급받을 수 있습니다")
    sak = issue_sak(api_key, user_id, password)
    _SAK_CACHE[api_key] = (sak, time.time())
    return sak


def fetch_orders(sak: str,
                 start_date: str,
                 end_date: str,
                 shipping_stat: str = SHIPPING_STAT_REQUEST) -> List[Dict]:
    """주문 조회. start_date/end_date는 YYYYMMDD.
    응답 ResultObject 리스트 그대로 반환 (orderNo, packNo, itemTitle 등 포함).
    """
    params = {
        "v": "1.0",
        "returnType": "json",
        "ShippingStat": shipping_stat,
        "method": "ShippingBasic.GetShippingInfo_v2",
        "key": sak,
        "search_Sdate": start_date,
        "search_Edate": end_date,
    }
    r = requests.get(BASE_URL, params=params, timeout=60)
    r.raise_for_status()
    try:
        data = json.loads(r.text)
    except json.JSONDecodeError:
        return []
    return data.get('ResultObject') or []


def fetch_order_by_no(sak: str, order_no: str,
                      start_date: str, end_date: str) -> Tuple[Optional[str], Optional[Dict]]:
    """모든 ShippingStat에서 특정 OrderNo를 검색. (stat, item) 반환.
    상태 검증용 (등록 전후 비교).
    """
    for stat in ("1", "2", "3", "4", "5"):
        for item in fetch_orders(sak, start_date, end_date, stat):
            if str(item.get('orderNo')) == str(order_no):
                return stat, item
    return None, None


def register_waybill(sak: str,
                     order_no: str,
                     tracking_no: str,
                     shipping_corp: str = SHIPPING_CORP_SAGAWA) -> Dict:
    """단일 주문 송장번호 등록.
    성공 시: {'ok': True, 'order_no': ..., 'tracking_no': ..., 'msg': 'SUCCESS'}
    실패 시: {'ok': False, 'order_no': ..., 'tracking_no': ..., 'code': ..., 'msg': ...}
    """
    params = {
        "v": "1.0",
        "returnType": "json",
        "method": "ShippingBasic.SetSendingInfo",
        "key": sak,
        "OrderNo": str(order_no),
        "ShippingCorp": shipping_corp,
        "TrackingNo": str(tracking_no),
    }
    r = requests.get(BASE_URL, params=params, timeout=30)
    body = r.text
    try:
        data = json.loads(body)
        rcode = data.get('ResultCode')
        rmsg = data.get('ResultMsg', '')
    except json.JSONDecodeError:
        return {
            'ok': False, 'order_no': order_no, 'tracking_no': tracking_no,
            'code': r.status_code, 'msg': body[:200],
        }
    return {
        'ok': rcode == 0 or rcode == '0',
        'order_no': order_no,
        'tracking_no': tracking_no,
        'code': rcode,
        'msg': rmsg,
    }


def register_waybills_batch(sak: str,
                            mappings: List[Tuple[str, str]],
                            shipping_corp: str = SHIPPING_CORP_SAGAWA) -> List[Dict]:
    """여러 (order_no, tracking_no) 일괄 등록.
    각 호출 결과 dict 리스트 반환.
    """
    results = []
    for order_no, tracking_no in mappings:
        results.append(register_waybill(sak, order_no, tracking_no, shipping_corp))
    return results


def set_seller_check_yn(sak: str,
                        order_nos: List[str],
                        ship_date: str) -> Dict:
    """ShippingBasic.SetSellerCheckYN_V2 — 신규주문(stat=2) → 배송준비(stat=3) 전이.

    Args:
        sak: 인증키 (Authcode)
        order_nos: **주문번호(orderNo) list**. 빈 list 면 즉시 반환.
        ship_date: 발송예정일 'YYYYMMDD' (8자리)

    구현 주의: 원본(POST + OrderNo)은 **단건일 때 라이브 동작 검증됨**
    (사용자 QSM 상태변경 확인). 실패는 **다건 콤마조인**(`OrderNo="a,b"`)
    뿐 — SetSellerCheckYN_V2 는 OrderNo 1건만 받음. 따라서 POST 유지하고
    **OrderNo 1건씩 루프**(콤마 제거). orderNo/packNo 값 무관(둘 다 콤마면
    `-10001 OrderNo format error`).

    Returns:
        {'ok': bool, 'count': 성공건수, 'code': 실패코드|0, 'msg': 실패메시지|SUCCESS,
         'order_nos': 시도 전체 csv, 'fail_order_nos': 실패 csv}
    """
    cleaned = [str(o).strip() for o in (order_nos or []) if str(o).strip()]
    if not cleaned:
        return {'ok': True, 'count': 0, 'code': 0, 'msg': 'no orders',
                'order_nos': '', 'fail_order_nos': ''}

    sd = str(ship_date).strip()
    results = []
    for ono in cleaned:
        params = {
            "v": "1.0",
            "returnType": "json",
            "method": "ShippingBasic.SetSellerCheckYN_V2",
            "key": sak,
            "OrderNo": ono,
            "EstShipDt": sd,   # 사양서 항목명(발송예정일). 12/8부터 필수 — 누락 시 -10010(-10016)
        }
        try:
            # 원본(POST)이 단건일 때 실제 동작 검증됨(QSM 상태 변경 확인).
            # 실패 원인은 다건 콤마조인뿐이라 콤마만 제거(건별 호출).
            r = requests.post(BASE_URL, data=params, timeout=30)
            body = r.text
            data = json.loads(body)
            rcode = data.get('ResultCode')
            rmsg = data.get('ResultMsg', '')
            ok = (rcode == 0 or rcode == '0')
        except json.JSONDecodeError:
            rcode, rmsg, ok = r.status_code, body[:200], False
        except Exception as ex:
            rcode, rmsg, ok = -1, str(ex)[:200], False
        results.append({'order_no': ono, 'ok': ok, 'code': rcode, 'msg': rmsg})

    fails = [x for x in results if not x['ok']]
    return {
        'ok': not fails,
        'count': sum(1 for x in results if x['ok']),
        'code': fails[0]['code'] if fails else 0,
        'msg': fails[0]['msg'] if fails else 'SUCCESS',
        'order_nos': ','.join(cleaned),
        'fail_order_nos': ','.join(x['order_no'] for x in fails),
    }


def api_response_to_qsm_dict(api_order: Dict) -> Dict:
    """
    API 응답 1행 → QSM detail.csv DictReader 호환 키 형태.
    generator.generate_outbound_rows 가 기대하는 키만 채움.

    주의:
      - 주소: shippingAddr (Addr1+Addr2 합본, API 응답에 공백 1칸 포함될 수 있음)
              → clean_special_chars가 다운스트림에서 적용되므로 그대로 전달.
      - 전화: receiverMobile / receiverTel (둘 다 +81 prefix 포함됨)
              → 사용자 검증 결과 KSE OMS 통과 확인됨, 변환 없이 그대로 전달.
    """
    return {
        '배송상태': api_order.get('shippingStatus', ''),
        '주문번호': str(api_order.get('orderNo', '')),
        '장바구니번호': str(api_order.get('packNo', '')),
        '상품명': api_order.get('itemTitle', '') or '',
        '옵션정보': api_order.get('option', '') or '',
        '수량': str(api_order.get('orderQty', 1) or 1),
        '수취인명': api_order.get('receiver', '') or '',
        '수취인전화번호': api_order.get('receiverTel', '') or '',
        '수취인핸드폰번호': api_order.get('receiverMobile', '') or '',
        '주소': api_order.get('shippingAddr', '') or '',
        '우편번호': api_order.get('zipCode', '') or '',
        '주문일': api_order.get('orderDate', '') or '',
        '판매자상품코드': api_order.get('sellerItemCode', '') or '',
        '상품코드': str(api_order.get('itemCode', '') or ''),
        '택배사': api_order.get('DeliveryCompany', '') or '',
    }


_DETAIL_HEADERS = [
    '배송상태', '주문번호', '장바구니번호', '택배사', '송장번호',
    '발송일', '주문일', '입금일', '배달희망일', '발송예정일',
    '배송완료일', '배송방식', '상품코드', '상품명', '수량',
    '옵션정보', '판매자옵션코드', '사은품', '수취인명', '수취인명(음성표기)',
    '수취인전화번호', '수취인핸드폰번호', '주소', '우편번호', '국가',
    '배송비결제', '주문국가', '통화', '구매자결제금', '판매가',
    '할인액 ', '총주문액', '총공급원가', '구매자명', '구매자명(발음표기)',
    '배송요청사항', '구매자전화번호', '구매자핸드폰번호', '판매자상품코드', 'JAN코드',
    '규격번호', '(선물)보내는사람', '수화물 보관함 서비스', '외부광고', '소재',
    '선물하기주문',
]
_BRIEF_HEADERS = [
    '배송상태', '주문번호', '장바구니번호', '택배사', '송장번호',
    '발송일', '발송예정일', '상품명', '수량', '옵션정보',
    '판매자옵션코드', '수취인명', '판매자상품코드', '외부광고',
    '주문국가', '선물하기주문',
]

# CSV 헤더 → API 응답 키 매핑 (없으면 빈 문자열)
_HEADER_TO_API = {
    '배송상태': lambda o: '배송요청',
    '주문번호': lambda o: o.get('orderNo'),
    '장바구니번호': lambda o: o.get('packNo'),
    '택배사': lambda o: o.get('DeliveryCompany'),
    '송장번호': lambda o: o.get('TrackingNo') or '',
    '발송일': lambda o: o.get('ShippingDate') or '',
    '주문일': lambda o: o.get('orderDate'),
    '입금일': lambda o: o.get('PaymentDate'),
    '배달희망일': lambda o: o.get('hopeDate') or '',
    '발송예정일': lambda o: o.get('EstShippingDate') or '',
    '배송완료일': lambda o: o.get('DeliveredDate') or '',
    '배송방식': lambda o: 'API取込',
    '상품코드': lambda o: o.get('itemCode'),
    '상품명': lambda o: o.get('itemTitle'),
    '수량': lambda o: o.get('orderQty'),
    '옵션정보': lambda o: o.get('option') or '',
    '판매자옵션코드': lambda o: o.get('optionCode') or '',
    '수취인명': lambda o: o.get('receiver'),
    '수취인명(음성표기)': lambda o: o.get('receiver_gata') or '',
    '수취인전화번호': lambda o: o.get('receiverTel') or '',
    '수취인핸드폰번호': lambda o: o.get('receiverMobile') or '',
    '주소': lambda o: o.get('shippingAddr') or '',
    '우편번호': lambda o: o.get('zipCode') or '',
    '국가': lambda o: o.get('shippingCountry') or 'JP',
    '배송비결제': lambda o: o.get('shippingRateType') or '',
    '주문국가': lambda o: o.get('PaymentNation') or 'JP',
    '통화': lambda o: o.get('Currency') or 'JPY',
    '구매자결제금': lambda o: o.get('SettlePrice') or '',
    '판매가': lambda o: o.get('orderPrice') or '',
    '총주문액': lambda o: o.get('total') or '',
    '구매자명': lambda o: o.get('buyer') or '',
    '구매자명(발음표기)': lambda o: o.get('buyer_gata') or '',
    '배송요청사항': lambda o: o.get('ShippingMsg') or '',
    '구매자전화번호': lambda o: o.get('buyerTel') or '',
    '구매자핸드폰번호': lambda o: o.get('buyerMobile') or '',
    '판매자상품코드': lambda o: o.get('sellerItemCode') or '',
    '(선물)보내는사람': lambda o: o.get('senderName') or '',
    '선물하기주문': lambda o: o.get('Gift') or 'N',
}


def _build_csv_bytes(api_orders: List[Dict], headers: List[str]) -> bytes:
    """API 응답 → UTF-8 BOM CSV bytes (모든 필드 따옴표)."""
    import csv as _csv
    import io as _io
    out = _io.StringIO()
    w = _csv.writer(out, quoting=_csv.QUOTE_ALL, lineterminator='\r\n')
    w.writerow(headers)
    for o in api_orders:
        row = []
        for h in headers:
            fn = _HEADER_TO_API.get(h)
            v = fn(o) if fn else ''
            row.append('' if v is None else str(v))
        w.writerow(row)
    return b'\xef\xbb\xbf' + out.getvalue().encode('utf-8')


def build_detail_csv_bytes(api_orders: List[Dict]) -> bytes:
    """API 응답 → DeliveryManagement_detail*.csv 호환 bytes."""
    return _build_csv_bytes(api_orders, _DETAIL_HEADERS)


def build_brief_csv_bytes(api_orders: List[Dict]) -> bytes:
    """API 응답 → DeliveryManagement_brief*.csv 호환 bytes."""
    return _build_csv_bytes(api_orders, _BRIEF_HEADERS)


def fetch_orders_as_qsm_dicts(sak: Optional[str] = None,
                              start_date: Optional[str] = None,
                              end_date: Optional[str] = None,
                              shipping_stat: str = SHIPPING_STAT_REQUEST,
                              days: int = 3) -> Tuple[List[Dict], List[Dict]]:
    """
    편의 함수: SAK 발급 → 주문 조회 → QSM 호환 dict 리스트로 변환.
    반환: (qsm_compatible_dicts, raw_api_objects)
    """
    if sak is None:
        sak = get_sak()
    today = datetime.date.today()
    if end_date is None:
        end_date = today.strftime('%Y%m%d')
    if start_date is None:
        start_date = (today - datetime.timedelta(days=days)).strftime('%Y%m%d')
    raw = fetch_orders(sak, start_date, end_date, shipping_stat)
    return [api_response_to_qsm_dict(o) for o in raw], raw
