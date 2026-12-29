"""KSE 국내(KR) OMS 공식 REST API 클라이언트.

가이드: https://kseoms.com/kse_api_guide/katchers (KSE-API Guide Ver 1.7.0, 로그인+OTP)
  실서버  POST https://api.kokusai.express/v1/{api}/kr
  테스트  POST https://test.kseoms.com/v1/{api}/kr   (데이터 비정기 삭제, 실서버와 계정·데이터 별개)
  인증    HTTP 헤더  KSE-APIKey: {KSEOMS 발급 키}

※ 일본 OMS(jp.ksewms.com, qoo10/kse_client.py 스크래핑)와는 별개 시스템이다.

기능
  create_orders  배송등록 = KSE OMS '배송접수(국제)' → K번호(TrackingNo) 발급. 1회 최대 500, 권장 20건 단위.
  get_tracking_nos  배송번호조회 — 날짜(접수일/출고일)로 그날 K번호 목록
  get_orders     배송등록조회 — K번호로 상세(상태·현지택배·RegionName 등), 최대 500
  tracking       배송추적조회 — K번호로 추적이력, 최대 20

입력값 근거(2026-12-17 확인)
  - 무게: 필수 항목이지만 현행 KSE 접수분도 실무게 0 → 0 전송(창고 재측정). 테스트서버로 통과 여부 확인 필요.
  - 서비스코드: 현행 전부 'KSE'.
  - MATERIAL: 옷·신발·주류만 필수 → 캐처스(뷰티) 비움.
  - 동일 수취인은 최초 접수 후 24시간 내 추가 접수 제한(KSE 공지) → recipient_key() 로 호출부에서 점검.
"""
import datetime
import json
import os
import re
from typing import Dict, Iterable, List, Optional

import requests

BASE_LIVE = 'https://api.kokusai.express/v1'
BASE_TEST = 'https://test.kseoms.com/v1'
TIMEOUT = 30
CHUNK = 20          # 권장 단위
MAX_CREATE = 500

SERVICE_CODE = 'KSE'
DEFAULT_WEIGHT_KG = 0.0
ORIGIN = 'KR'
CURRENCY = 'JPY'
MARKET = 'qoo10jp'   # KSE OMS(큐텐 API 가져오기) 실서버 접수와 동일 값 (2026-12-18 대조)

CODE_OK = 0
CODE_PARTIAL = 9903010


class KseKrError(RuntimeError):
    pass


# ───────────────────────── 자격증명 ─────────────────────────
# 우선순위: 환경변수 > st.secrets['kse_kr'] > DB kse_kr_credentials(id=1)
#   KSE_KR_API_KEY / KSE_KR_USE_TEST('1'=테스트서버)

_CREDS_DDL = """
CREATE TABLE IF NOT EXISTS kse_kr_credentials (
    id INTEGER PRIMARY KEY,
    api_key TEXT,
    use_test BOOLEAN DEFAULT TRUE,
    updated_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')
);
ALTER TABLE kse_kr_credentials ADD COLUMN IF NOT EXISTS test_api_key TEXT;
"""


def _pg():
    try:
        from db import pg
        return pg
    except Exception:
        return None


def load_credentials_from_db() -> Dict:
    """테이블이 없으면 만들지 않고 빈 dict (조회만으로 운영 DB를 바꾸지 않음)."""
    pg = _pg()
    if not pg:
        return {}
    try:
        conn = pg.connect(autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.kse_kr_credentials')")
            if cur.fetchone()[0] is None:
                conn.close()
                return {}
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'kse_kr_credentials' AND column_name = 'test_api_key'")
            has_test_col = cur.fetchone() is not None
            cols = 'api_key, use_test, updated_at' + (', test_api_key' if has_test_col else '')
            cur.execute(f"SELECT {cols} FROM kse_kr_credentials WHERE id = 1")
            row = cur.fetchone()
        conn.close()
        if not row:
            return {}
        return {'api_key': row[0], 'use_test': bool(row[1]), 'updated_at': row[2],
                'test_api_key': row[3] if has_test_col else None}
    except Exception:
        return {}


def save_credentials_to_db(api_key: Optional[str] = None, use_test: Optional[bool] = None,
                           test_api_key: Optional[str] = None) -> bool:
    """api_key=실서버 키, test_api_key=테스트서버 키(테스트서버는 계정이 별도라 키도 별도). 빈 값은 기존 유지."""
    pg = _pg()
    if not pg:
        return False
    cur_v = load_credentials_from_db()
    key = api_key or cur_v.get('api_key')
    tkey = test_api_key or cur_v.get('test_api_key')
    test = cur_v.get('use_test', True) if use_test is None else bool(use_test)
    try:
        conn = pg.connect()
        with conn.cursor() as cur:
            cur.execute(_CREDS_DDL)
            cur.execute("""
                INSERT INTO kse_kr_credentials (id, api_key, test_api_key, use_test, updated_at)
                VALUES (1, %s, %s, %s, (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul'))
                ON CONFLICT (id) DO UPDATE SET api_key = EXCLUDED.api_key,
                    test_api_key = EXCLUDED.test_api_key,
                    use_test = EXCLUDED.use_test,
                    updated_at = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')
            """, (key, tkey, test))
        conn.commit()
        conn.close()
        return True
    except Exception:
        return False


def load_credentials() -> Dict:
    creds = {'api_key': None, 'test_api_key': None, 'use_test': True}
    db = load_credentials_from_db()
    if db:
        creds.update(api_key=db.get('api_key'), test_api_key=db.get('test_api_key'),
                     use_test=db.get('use_test', True))
    try:
        import streamlit as st  # type: ignore
        sec = st.secrets.get('kse_kr', {})
        if sec.get('api_key'):
            creds['api_key'] = sec['api_key']
        if sec.get('test_api_key'):
            creds['test_api_key'] = sec['test_api_key']
        if 'use_test' in sec:
            creds['use_test'] = bool(sec['use_test'])
    except Exception:
        pass
    if os.environ.get('KSE_KR_API_KEY'):
        creds['api_key'] = os.environ['KSE_KR_API_KEY']
    if os.environ.get('KSE_KR_TEST_API_KEY'):
        creds['test_api_key'] = os.environ['KSE_KR_TEST_API_KEY']
    if os.environ.get('KSE_KR_USE_TEST') is not None:
        creds['use_test'] = os.environ['KSE_KR_USE_TEST'] not in ('0', 'false', 'False', '')
    return creds


def active_key(creds: Optional[Dict] = None, use_test: Optional[bool] = None) -> Optional[str]:
    """사용할 서버(테스트/실서버)에 맞는 키."""
    c = creds if creds is not None else load_credentials()
    t = c.get('use_test', True) if use_test is None else use_test
    return c.get('test_api_key') if t else c.get('api_key')


def has_credentials() -> bool:
    return bool(active_key())


# ───────────────────────── 요청 데이터 구성 ─────────────────────────

def _tel(v: str) -> str:
    """QSM '+81-080-4739-4599' → '080-4739-4599' (국가번호 제외, 숫자·'-'만)."""
    s = (v or '').strip()
    s = re.sub(r'^\+?81[-\s]?', '', s)
    s = re.sub(r'[^0-9-]', '', s).strip('-')
    s = re.sub(r'-{2,}', '-', s)
    return s if re.search(r'\d{6,}', s.replace('-', '')) else ''


def _zip(v: str) -> str:
    return re.sub(r'[^0-9]', '', v or '')[:10]


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def build_package(order_rows: List[dict], weight_kg: float = DEFAULT_WEIGHT_KG) -> dict:
    """같은 장바구니(packNo) QSM 주문 행들 → createOrders DataList 원소 1개.

    order_rows: qoo10.api_client.fetch_orders 원본 dict (orderNo/packNo/receiver/...)
    """
    if not order_rows:
        raise ValueError('empty package')
    h = order_rows[0]
    pack_no = str(h.get('packNo') or '').strip()
    addr = (h.get('shippingAddr') or
            f"{h.get('Addr1') or ''} {h.get('Addr2') or ''}").strip()
    goods = []
    for o in order_rows:
        qty = int(_num(o.get('orderQty'), 1) or 1)
        # 단가 = 할인 전 주문금액 기준 (KSE OMS '주문서 가져오기'와 동일, 2026-12-18 실서버 대조: 3480 vs 정산가 3132)
        total = _num(o.get('total'))
        unit = round(total / qty, 2) if total > 0 else _num(o.get('orderPrice'))
        item_code = str(o.get('itemCode') or '').strip()
        goods.append({
            'GoodsOrderNo': str(o.get('orderNo') or ''),
            'GoodsCode': item_code,
            'Title': (o.get('itemTitle') or '').strip(),
            'SKU': (o.get('sellerItemCode') or '').strip(),
            'Qty': qty,
            'UnitPrice': unit,
            'Currency': CURRENCY,
            'GoodsUrl': f'https://www.qoo10.jp/g/{item_code}' if item_code else '',
            'Origin': ORIGIN,
            'OptionCode': (o.get('optionCode') or '').strip(),
            'OptionName': (o.get('option') or '').strip(),
            'ItemType': 'main',
            'Market': MARKET,
        })
    return {
        'PackageNo': pack_no,
        'DeliveryServiceCode': SERVICE_CODE,
        'TrackingNo': '',
        'ToCountry': 'JP',
        'ReceiverName': (h.get('receiver') or '').strip(),
        'ReceiverNameYomigana': (h.get('receiver_gata') or '').strip(),
        'ReceiverTelNo': _tel(h.get('receiverMobile') or h.get('receiverTel') or ''),
        # KSE OMS 는 전화가 비면 휴대폰을 전화2에도 넣음(실서버 대조) → 동일하게
        'ReceiverTelNo2': (_tel(h.get('receiverTel') or '') or _tel(h.get('receiverMobile') or ''))
                          if h.get('receiverMobile') else '',
        'ReceiverZipCode': _zip(h.get('zipCode') or ''),
        'ReceiverFullAddr': addr,
        'RealWeight': float(weight_kg),
        'WeightMeasure': 'KG',
        'Market': MARKET,
        'GoodsList': goods,
    }


def group_by_pack(order_rows: Iterable[dict]) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for o in order_rows:
        out.setdefault(str(o.get('packNo') or o.get('orderNo')), []).append(o)
    return out


def validate_package(pkg: dict) -> List[str]:
    """가이드 필수항목·길이 사전 점검. 빈 리스트면 통과."""
    p = []
    for k in ('PackageNo', 'DeliveryServiceCode', 'ToCountry', 'ReceiverName',
              'ReceiverTelNo', 'ReceiverZipCode', 'ReceiverFullAddr', 'WeightMeasure'):
        if not str(pkg.get(k) or '').strip():
            p.append(f'{k} 비어있음')
    if pkg.get('RealWeight') is None:
        p.append('RealWeight 없음')
    if len(str(pkg.get('PackageNo', ''))) > 255:
        p.append('PackageNo 255자 초과')
    if re.search(r'[\'"\\;]', str(pkg.get('PackageNo', ''))):
        p.append("PackageNo 금지문자(' \" \\ ;)")
    if len(str(pkg.get('ReceiverName', ''))) > 50:
        p.append('ReceiverName 50자 초과')
    if len(str(pkg.get('ReceiverZipCode', ''))) > 10:
        p.append('ReceiverZipCode 10자 초과')
    if len(str(pkg.get('ReceiverFullAddr', ''))) > 255:
        p.append('ReceiverFullAddr 255자 초과')
    goods = pkg.get('GoodsList') or []
    if not goods:
        p.append('GoodsList 비어있음')
    for i, g in enumerate(goods):
        for k in ('Title', 'Currency', 'Origin'):
            if not str(g.get(k) or '').strip():
                p.append(f'GoodsList[{i}].{k} 비어있음')
        if int(g.get('Qty') or 0) <= 0:
            p.append(f'GoodsList[{i}].Qty <= 0')
        if _num(g.get('UnitPrice')) <= 0:
            p.append(f'GoodsList[{i}].UnitPrice <= 0')
    return p


def recipient_key(pkg: dict) -> tuple:
    """동일 수취인 판정 키 (KSE: 최초 접수 후 24시간 내 추가 접수 제한)."""
    name = re.sub(r'\s', '', str(pkg.get('ReceiverName', '')))
    return (name, str(pkg.get('ReceiverZipCode', '')), str(pkg.get('ReceiverTelNo', '')).replace('-', ''))


# ───────────────────────── 호출 ─────────────────────────

def _base(use_test: Optional[bool]) -> str:
    if use_test is None:
        use_test = load_credentials().get('use_test', True)
    return BASE_TEST if use_test else BASE_LIVE


def _post(api: str, body, plaintext: bool = False, api_key: Optional[str] = None,
          use_test: Optional[bool] = None) -> dict:
    c = load_credentials()
    t = c.get('use_test', True) if use_test is None else use_test
    key = api_key or active_key(c, t)
    if not key:
        raise KseKrError(f"KSE 국내 {'테스트서버' if t else '실서버'} API-Key 가 없습니다.")
    url = f'{BASE_TEST if t else BASE_LIVE}/{api}/kr'
    headers = {'KSE-APIKey': key}
    if plaintext:
        headers['Content-Type'] = 'text/plain; charset=utf-8'
        r = requests.post(url, data=str(body).encode('utf-8'), headers=headers, timeout=TIMEOUT)
    else:
        headers['Content-Type'] = 'application/json; charset=utf-8'
        r = requests.post(url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                          headers=headers, timeout=TIMEOUT)
    try:
        return r.json()
    except ValueError:
        raise KseKrError(f'{api} 응답 파싱 실패 http={r.status_code} body={r.text[:300]}')


def parse_create_response(resp: dict, sent: List[dict]) -> List[dict]:
    """createOrders 응답 → 요청 순서대로 건별 결과.
    {'pack_no','ok','code','message','k_no','status','status_desc','region',
     'local_company','local_no'}
    """
    data = resp.get('Data') or []
    out = []
    for i, pkg in enumerate(sent):
        d = data[i] if i < len(data) and isinstance(data[i], dict) else {}
        code = d.get('Code', resp.get('Code'))
        try:
            ok = int(code) == CODE_OK
        except (TypeError, ValueError):
            ok = False
        rd = d.get('ResultData') or {}
        out.append({
            'pack_no': str(rd.get('PackageNo') or pkg.get('PackageNo')),
            'ok': ok and bool(rd.get('TrackingNo')),
            'code': code,
            'message': d.get('Message') or resp.get('Message') or '',
            'k_no': rd.get('TrackingNo') or '',
            'status': rd.get('Status') or '',
            'status_desc': rd.get('StatusDesc') or '',
            'region': rd.get('RegionName') or '',
            'local_company': rd.get('LocalTrackingCompany') or '',
            'local_no': str(rd.get('LocalTrackingNo') or ''),
        })
    return out


def create_orders(packages: List[dict], dry_run: bool = False, **kw) -> List[dict]:
    """배송등록(=배송접수). 20건 단위 분할 전송, 건별 결과 반환.
    dry_run=True 면 전송하지 않고 검증 결과만 돌려준다.
    """
    if len(packages) > MAX_CREATE:
        raise KseKrError(f'1회 최대 {MAX_CREATE}건')
    results = []
    for i in range(0, len(packages), CHUNK):
        chunk = packages[i:i + CHUNK]
        if dry_run:
            for p in chunk:
                prob = validate_package(p)
                results.append({'pack_no': p.get('PackageNo'), 'ok': not prob, 'code': 'DRY_RUN',
                                'message': '; '.join(prob), 'k_no': '', 'status': '',
                                'status_desc': '', 'region': '', 'local_company': '', 'local_no': ''})
            continue
        try:
            resp = _post('createOrders', {'DataList': chunk}, **kw)
            results.extend(parse_create_response(resp, chunk))
        except (requests.RequestException, KseKrError) as e:
            for p in chunk:
                results.append({'pack_no': p.get('PackageNo'), 'ok': False, 'code': 'EXC',
                                'message': str(e)[:300], 'k_no': '', 'status': '',
                                'status_desc': '', 'region': '', 'local_company': '', 'local_no': ''})
    return results


def get_tracking_nos(date: datetime.date, date_type: str = 'Registered',
                     status_codes: Optional[List[str]] = None, **kw) -> dict:
    """배송번호조회. date_type: 'Registered'(접수일) / 'Outbound'(출고일). 응답 원본 반환."""
    body = {'DateType': date_type, 'Date': date.strftime('%Y-%m-%d'),
            'StatusCodes': status_codes or []}
    return _post('getTrackingNos', body, **kw)


PRE_INBOUND = ['A10', 'A30', 'A50', 'A70']   # KSE 창고 입고완료(A99) 전 = KSE OMS 대시보드 '미입고'


def not_received(days: int = 14, today: Optional[datetime.date] = None, **kw) -> List[dict]:
    """최근 days 일 접수분 중 아직 KSE 창고 입고 전인 건. [{'k_no','reg_date','status'}] (접수일 오래된 순).
    물류센터가 '출고완료'라 했는데 실제 택배 집하가 안 된 경우를 잡는다(2026-12-29 CJ 미집하 사례)."""
    from concurrent.futures import ThreadPoolExecutor
    today = today or datetime.date.today()
    dates = [today - datetime.timedelta(days=i) for i in range(days)]

    def one(d):
        r = get_tracking_nos(d, 'Registered', PRE_INBOUND, **kw)
        if str(r.get('Code')) != '0':
            raise KseKrError(f"배송번호조회 실패 {d} {r.get('Code')} {r.get('Message')}")
        return [{'k_no': k, 'reg_date': d, 'status': g.get('StatusCode')}
                for g in (r.get('Data') or []) for k in (g.get('TrackingNos') or [])]

    with ThreadPoolExecutor(max_workers=7) as ex:
        rows = [x for part in ex.map(one, dates) for x in part]
    return sorted(rows, key=lambda x: x['reg_date'])


ISSUE_LABELS = {
    'NEED_REPLY': '답변 필요', 'UNREAD': '새 문의(미열람)', 'CUSTOMS_HOLDING': '통관정보 오류',
    'LOCAL_TRACKING_COMPANY_HOLDING': '현지배송사 보관중', 'ARRIVAL_BONDED_WAREHOUSE_HOLDING': '일본 KSE 보관중',
    'CUSTOMS_REJECTED_RESHIP': '통관불가·반송', 'DISPOSAL': '폐기예정',
    'DAMAGED_DEPARTURE_COUNTRY': '파손(한국 KSE)', 'DAMAGED_ARRIVAL_COUNTRY': '파손(일본 KSE)',
    'DAMAGED_LOCAL_TRACKING_COMPANY': '파손(일본 택배)', 'RETURN_TO_DEPARTURE_COUNTRY': '국내 반송',
}


def issue_overview(days: int = 99, date_type: str = 'Issue', today: Optional[datetime.date] = None,
                   **kw) -> Dict[str, dict]:
    """화물 이슈 현황(KSE OMS 문의관리·CS). {IssueCode: {'count', 'details':[{TrackingNo, PackageNo,...}]}}.
    검색기간 최대 100일. date_type: Issue(CS 등록일)/Registration/Shipping/Arrival."""
    today = today or datetime.date.today()
    r = _post('getIssueOverview', {
        'SearchDateType': date_type, 'FromDate': str(today - datetime.timedelta(days=days)),
        'ToDate': str(today), 'IncludeFields': ['PackageNo', 'GoodsOrderNo'], 'ExcludeCompleted': False}, **kw)
    if str(r.get('Code')) != '0':
        raise KseKrError(f"이슈 현황 조회 실패 {r.get('Code')} {r.get('Message')}")
    out = {}
    for g in r.get('Data') or []:
        try:
            n = int(g.get('Count') or 0)
        except (TypeError, ValueError):
            n = len(g.get('Details') or [])
        out[g.get('IssueCode')] = {'count': n, 'details': g.get('Details') or []}
    return out


def get_orders(k_nos: List[str], **kw) -> Dict[str, dict]:
    """배송등록조회. {K번호: 상세} (최대 500)."""
    out: Dict[str, dict] = {}
    for i in range(0, len(k_nos), MAX_CREATE):
        resp = _post('getOrders', ','.join(k_nos[i:i + MAX_CREATE]), plaintext=True, **kw)
        data = resp.get('Data') or {}
        if isinstance(data, dict):
            out.update(data)
    return out


def tracking(k_nos: List[str], **kw) -> List[dict]:
    """배송추적조회 (20건 단위). 건별 Data 리스트.
    실응답(2026-12-18 실서버 확인) = {K번호: {Code, Message, Data: {TrkNo, Status, StatusDesc,
    LocalTrackingCompany, LocalTrackingNo, TrackingList:[{Status, StatusDesc, Summary, Datetime}]}}}"""
    out: List[dict] = []
    for i in range(0, len(k_nos), CHUNK):
        resp = _post('tracking', ','.join(k_nos[i:i + CHUNK]), plaintext=True, **kw)
        data = resp.get('Data')
        if isinstance(data, list):
            out.extend(data)
        elif isinstance(data, dict):
            out.append(data)
        else:  # K번호 키 구조
            for v in resp.values():
                if isinstance(v, dict) and isinstance(v.get('Data'), dict):
                    out.append(v['Data'])
    return out
