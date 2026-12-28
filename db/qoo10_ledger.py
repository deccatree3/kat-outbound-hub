"""
큐텐 통합 채널 주문 ledger (qoo10_order_ledger).

1행 = Qoo10 주문번호(orderNo) 1건. 출고구분(국내/일본)·진행상태·송장을 한 곳에 기록해
대시보드에서 항상 조회하고, cron·버튼이 같은 상태를 보고 움직이게 한다.

상태(앞으로만 진행):
  COLLECTED  수집        QSM 신규주문 수집됨
  HOLD       보류        분류 불일치/매핑 필요 → 운영자 확인 후 COLLECTED 로 해제
  DISPATCHED 출고지시    국내=KSE createOrders 성공(K번호) / 일본=출고요청서 생성
  SHIPPING   배송중      QSM 송장 등록 완료(또는 QSM 상태 4 관측)
  DELIVERED  배송완료    QSM 상태 5 관측 (종료)
  CANCELLED  취소        QSM 취소·클레임 등 (종료)
지연(N일 정체)은 저장하지 않고 조회 시 계산(stuck()).
API 실패는 상태를 바꾸지 않고 last_error / error_count 로 남긴다.

멱등성: transition() 은 UPDATE ... WHERE status = ANY(허용 출발상태) 한 문장 →
같은 전이를 두 번 호출하거나 cron·버튼이 동시에 실행해도 한 번만 적용된다.
"""
import json
from typing import Dict, Iterable, List, Optional

from db import pg

TABLE = 'qoo10_order_ledger'

COLLECTED = 'COLLECTED'
HOLD = 'HOLD'
DISPATCHED = 'DISPATCHED'
SHIPPING = 'SHIPPING'
DELIVERED = 'DELIVERED'
CANCELLED = 'CANCELLED'

STATUS_LABEL = {
    COLLECTED: '수집', HOLD: '보류', DISPATCHED: '출고지시',
    SHIPPING: '배송중', DELIVERED: '배송완료', CANCELLED: '취소',
}
TERMINAL = {DELIVERED, CANCELLED}

# 목적 상태 → 허용되는 출발 상태
_ALLOWED_FROM = {
    COLLECTED: {HOLD},                                  # 보류 해제
    HOLD: {COLLECTED},                                  # 수동 보류
    DISPATCHED: {COLLECTED},                            # 보류 건은 해제 후에만 출고지시
    SHIPPING: {COLLECTED, HOLD, DISPATCHED},            # QSM 배송중 관측은 현실 반영
    DELIVERED: {COLLECTED, HOLD, DISPATCHED, SHIPPING},
    CANCELLED: {COLLECTED, HOLD, DISPATCHED, SHIPPING},
}
# 전이 시 찍을 타임스탬프 컬럼
_TS_COL = {DISPATCHED: 'dispatched_at', SHIPPING: 'shipped_at',
           DELIVERED: 'delivered_at', CANCELLED: 'cancelled_at'}
# 전이와 함께 갱신 가능한 컬럼
_EXTRA_COLS = {'kse_k_no', 'local_tracking_no', 'region', 'waybill', 'shipping_corp',
               'qsm_stat', 'brief_id', 'batch_ref', 'note', 'dispatch_seq', 'dispatch_tag',
               'carrier_override'}   # QSM 택배사가 빈 주문에 운영자가 고른 택배사(분류 때 사용)


def can_transition(frm: str, to: str) -> bool:
    return frm in _ALLOWED_FROM.get(to, set())


def _ddl(table: str) -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {table} (
    order_no          TEXT PRIMARY KEY,
    pack_no           TEXT,
    route             TEXT NOT NULL,
    carrier           TEXT,
    class_flag        TEXT,
    product_name      TEXT,
    product_option    TEXT,
    qty               INT,
    status            TEXT NOT NULL,
    kse_k_no          TEXT,
    local_tracking_no TEXT,
    region            TEXT,
    waybill           TEXT,
    shipping_corp     TEXT,
    qsm_stat          TEXT,
    brief_id          BIGINT,
    batch_ref         TEXT,
    note              TEXT,
    last_action       TEXT,
    last_error        TEXT,
    error_count       INT NOT NULL DEFAULT 0,
    raw_json          JSONB,
    order_date        TIMESTAMP,
    collected_at      TIMESTAMP DEFAULT (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul'),
    dispatched_at     TIMESTAMP,
    shipped_at        TIMESTAMP,
    delivered_at      TIMESTAMP,
    cancelled_at      TIMESTAMP,
    updated_at        TIMESTAMP DEFAULT (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')
);
ALTER TABLE {table} ADD COLUMN IF NOT EXISTS region TEXT;
ALTER TABLE {table} ADD COLUMN IF NOT EXISTS order_date TIMESTAMP;
ALTER TABLE {table} ADD COLUMN IF NOT EXISTS dispatch_seq INT;
ALTER TABLE {table} ADD COLUMN IF NOT EXISTS dispatch_tag TEXT;
ALTER TABLE {table} ADD COLUMN IF NOT EXISTS carrier_override TEXT;
CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table} (status, route);
CREATE INDEX IF NOT EXISTS idx_{table}_pack ON {table} (pack_no);
CREATE INDEX IF NOT EXISTS idx_{table}_collected ON {table} (collected_at DESC)
"""


_ENSURED = False


def ensure_schema() -> bool:
    global _ENSURED
    if _ENSURED:
        return True
    try:
        conn = pg.connect()
        with conn.cursor() as cur:
            for stmt in _ddl(TABLE).split(';'):
                if stmt.strip():
                    cur.execute(stmt)
        conn.commit()
        conn.close()
        _ENSURED = True
        return True
    except Exception:
        return False


def _parse_dt(v):
    """QSM 주문일 '2026-12-17 04:36:24' → datetime (실패 시 None)."""
    import datetime as _dt
    s = str(v or '').strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y/%m/%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return _dt.datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def upsert_collected(items: Iterable[dict]) -> Dict[str, int]:
    """분류 결과(channels.cachers_qoo10.classify.Classified 또는 그 to_dict) 저장.

    신규 → COLLECTED(자동처리 가능) / HOLD(불일치·매핑필요 등).
    기존 행은 아직 COLLECTED/HOLD 일 때만 분류값·원본을 갱신하고, 진행된 상태는 건드리지 않는다.
    분류 때문에 HOLD 였던 건은 재수집 시 일치로 바뀌면 자동 해제, 운영자 수동 보류
    (transition(..., HOLD, action='manual_hold'))는 유지.
    반환: {'new': n, 'refreshed': n, 'kept': n}
    """
    ensure_schema()
    res = {'new': 0, 'refreshed': 0, 'kept': 0}
    sql = f"""
        INSERT INTO {TABLE} (order_no, pack_no, route, carrier, class_flag, product_name,
                             product_option, qty, status, raw_json, order_date, last_action)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,'collect')
        ON CONFLICT (order_no) DO UPDATE SET
            order_date = COALESCE(EXCLUDED.order_date, {TABLE}.order_date),
            pack_no = EXCLUDED.pack_no, route = EXCLUDED.route, carrier = EXCLUDED.carrier,
            class_flag = EXCLUDED.class_flag, product_name = EXCLUDED.product_name,
            product_option = EXCLUDED.product_option, qty = EXCLUDED.qty,
            raw_json = EXCLUDED.raw_json,
            status = CASE WHEN {TABLE}.status = '{HOLD}' AND {TABLE}.last_action = 'manual_hold'
                          THEN {TABLE}.status ELSE EXCLUDED.status END,
            updated_at = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')
        WHERE {TABLE}.status IN ('{COLLECTED}', '{HOLD}')
        RETURNING (xmax = 0) AS inserted
    """
    conn = pg.connect()
    try:
        with conn.cursor() as cur:
            for it in items:
                d = it.to_dict() if hasattr(it, 'to_dict') else dict(it)
                order_no = str(d.get('order_no') or '').strip()
                if not order_no:
                    continue
                status = COLLECTED if d.get('auto_ok') else HOLD
                raw = d.get('row') or {}
                try:
                    qty = int(raw.get('orderQty') or raw.get('수량') or 0)
                except (TypeError, ValueError):
                    qty = 0
                cur.execute(sql, (
                    order_no, d.get('pack_no'), d.get('route'), d.get('carrier'),
                    d.get('flag'), d.get('product_name'), d.get('option'), qty, status,
                    json.dumps(raw, ensure_ascii=False, default=str),
                    _parse_dt(raw.get('orderDate') or raw.get('주문일')),
                ))
                r = cur.fetchone()
                if r is None:
                    res['kept'] += 1
                elif r[0]:
                    res['new'] += 1
                else:
                    res['refreshed'] += 1
        conn.commit()
    finally:
        conn.close()
    return res


def transition(order_nos: Iterable[str], to_status: str, action: str = '',
               **fields) -> Dict[str, List[str]]:
    """허용된 출발 상태일 때만 to_status 로 전이(멱등). fields 는 _EXTRA_COLS 중에서.
    반환: {'moved': [...], 'skipped': [...]}  (skipped = 이미 처리됐거나 허용 안 되는 상태)
    """
    if to_status not in _ALLOWED_FROM:
        raise ValueError(f'unknown status {to_status}')
    bad = set(fields) - _EXTRA_COLS
    if bad:
        raise ValueError(f'unsupported fields {bad}')
    ensure_schema()
    sets = ['status = %s', 'last_action = %s',
            "updated_at = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')"]
    vals: list = [to_status, action or to_status.lower()]
    ts = _TS_COL.get(to_status)
    if ts:
        sets.append(f"{ts} = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')")
    for k, v in fields.items():
        sets.append(f'{k} = %s')
        vals.append(v)
    sql = (f"UPDATE {TABLE} SET {', '.join(sets)} "
           f"WHERE order_no = %s AND status = ANY(%s) RETURNING order_no")
    allowed = sorted(_ALLOWED_FROM[to_status])
    out = {'moved': [], 'skipped': []}
    conn = pg.connect()
    try:
        with conn.cursor() as cur:
            for o in order_nos:
                cur.execute(sql, vals + [str(o), allowed])
                (out['moved'] if cur.fetchone() else out['skipped']).append(str(o))
        conn.commit()
    finally:
        conn.close()
    return out


def set_fields(order_nos: Iterable[str], action: str = '', clear_error: bool = False, **fields) -> int:
    """상태는 그대로 두고 보조 칸만 갱신(예: qsm_stat='3'). clear_error=True 면 최근 오류도 지움. 갱신 행 수 반환."""
    bad = set(fields) - _EXTRA_COLS
    if bad or not fields:
        raise ValueError(f'unsupported fields {bad or "(none)"}')
    ensure_schema()
    sets = [f'{k} = %s' for k in fields] + [
        'last_action = %s', "updated_at = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')"]
    if clear_error:
        sets.append('last_error = NULL')
    sql = f"UPDATE {TABLE} SET {', '.join(sets)} WHERE order_no = ANY(%s)"
    conn = pg.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, list(fields.values()) + [action or 'set', [str(o) for o in order_nos]])
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return n


def record_error(order_no: str, action: str, message: str) -> None:
    """API 실패 기록(상태 유지)."""
    ensure_schema()
    conn = pg.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                UPDATE {TABLE} SET last_action = %s, last_error = %s,
                       error_count = error_count + 1,
                       updated_at = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul')
                WHERE order_no = %s
            """, (action, (message or '')[:500], str(order_no)))
        conn.commit()
    finally:
        conn.close()


_COLS = ['order_no', 'pack_no', 'route', 'carrier', 'class_flag', 'product_name',
         'product_option', 'qty', 'status', 'kse_k_no', 'local_tracking_no', 'region', 'waybill', 'dispatch_seq', 'dispatch_tag',
         'shipping_corp', 'qsm_stat', 'brief_id', 'batch_ref', 'note', 'carrier_override', 'last_action',
         'last_error', 'error_count', 'order_date', 'collected_at', 'dispatched_at', 'shipped_at',
         'delivered_at', 'cancelled_at', 'updated_at']


def list_orders(route: Optional[str] = None, statuses: Optional[Iterable[str]] = None,
                days: Optional[int] = None, limit: int = 500,
                include_raw: bool = False, order_nos: Optional[Iterable[str]] = None) -> List[dict]:
    """주문현황 조회. route='KR'/'JP', statuses=[...], days=최근 N일 수집분.
    include_raw=True 면 QSM 원본(raw_json, 수취인 포함)도 반환 — 접수 데이터 생성용."""
    ensure_schema()
    cols = _COLS + (['raw_json'] if include_raw else [])
    where, vals = [], []
    if order_nos is not None:
        where.append('order_no = ANY(%s)'); vals.append([str(o) for o in order_nos])
    if route:
        where.append('route = %s'); vals.append(route)
    if statuses:
        where.append('status = ANY(%s)'); vals.append(list(statuses))
    if days:
        where.append("collected_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul') - (%s || ' days')::interval")
        vals.append(str(int(days)))
    sql = f"SELECT {', '.join(cols)} FROM {TABLE}"
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY collected_at DESC LIMIT %s'
    vals.append(int(limit))
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, vals)
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def dispatch_batches(limit: int = 15) -> List[dict]:
    """최근 출고지시 묶음(dispatch_tag='YYYYMMDD_HHMM') — [{'tag','kr','jp','brief_ids'}] 최신순."""
    ensure_schema()
    sql = (f"SELECT dispatch_tag, route, COUNT(*), ARRAY_REMOVE(ARRAY_AGG(DISTINCT brief_id), NULL) "
           f"FROM {TABLE} WHERE dispatch_tag IS NOT NULL GROUP BY dispatch_tag, route "
           f"ORDER BY dispatch_tag DESC")
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()
    finally:
        conn.close()
    out: Dict[str, dict] = {}
    for tag, route, n, bids in rows:
        b = out.setdefault(tag, {'tag': tag, 'kr': 0, 'jp': 0, 'brief_ids': []})
        b['kr' if route == 'KR' else 'jp'] += int(n)
        b['brief_ids'] += [int(x) for x in (bids or [])]
    return sorted(out.values(), key=lambda b: b['tag'], reverse=True)[:limit]


def list_by_tag(tag: str, route: Optional[str] = None) -> List[dict]:
    ensure_schema()
    cols = _COLS + ['raw_json']
    sql = f"SELECT {', '.join(cols)} FROM {TABLE} WHERE dispatch_tag = %s" + (" AND route = %s" if route else "")
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, [tag] + ([route] if route else []))
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def day_seq(tag: str, route: str) -> int:
    """그 날짜(tag 앞 8자리) route 출고지시 묶음 중 tag 가 몇 번째인지(1부터) = 파일명 'N차'.
    tag 가 아직 없으면 마지막+1."""
    ensure_schema()
    sql = (f"SELECT DISTINCT dispatch_tag FROM {TABLE} "
           f"WHERE route = %s AND dispatch_tag LIKE %s AND dispatch_tag <= %s")
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, [route, tag[:8] + '\\_%', tag])
            tags = {r[0] for r in cur.fetchall()}
    finally:
        conn.close()
    tags.add(tag)
    return len(tags)


def stuck(days: int = 2, statuses: Iterable[str] = (COLLECTED, DISPATCHED)) -> List[dict]:
    """지연 감지: 해당 상태로 마지막 변경 후 N일 이상 정체된 건."""
    ensure_schema()
    sql = (f"SELECT {', '.join(_COLS)} FROM {TABLE} WHERE status = ANY(%s) "
           f"AND updated_at < (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul') - (%s || ' days')::interval "
           f"ORDER BY updated_at")
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (list(statuses), str(int(days))))
            return [dict(zip(_COLS, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def stats_by_day(days: int = 30) -> List[dict]:
    """출고처 × 수집날짜별 누적(퍼널) 건수.
    수집=그날 수집 전체 / 출고지시·배송중·배송완료=그 단계에 도달한 건(건너뛴 경우 포함) / 취소.
    [{'route','collected_date','collected','dispatched','shipping','delivered','cancelled'}]
    """
    ensure_schema()
    sql = f"""
        SELECT route, collected_at::date AS d,
               COUNT(*),
               COUNT(*) FILTER (WHERE dispatched_at IS NOT NULL OR shipped_at IS NOT NULL
                                OR delivered_at IS NOT NULL),
               COUNT(*) FILTER (WHERE shipped_at IS NOT NULL OR delivered_at IS NOT NULL),
               COUNT(*) FILTER (WHERE delivered_at IS NOT NULL),
               COUNT(*) FILTER (WHERE status = '{CANCELLED}')
        FROM {TABLE}
        WHERE collected_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul') - (%s || ' days')::interval
        GROUP BY route, d
        ORDER BY d DESC, route
    """
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (str(int(days)),))
            keys = ('route', 'collected_date', 'collected', 'dispatched', 'shipping',
                    'delivered', 'cancelled')
            return [dict(zip(keys, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def last_collected_at():
    """가장 최근 수집(저장) 시각, 없으면 None."""
    ensure_schema()
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT MAX(updated_at) FROM {TABLE} WHERE last_action = 'collect'")
            return cur.fetchone()[0]
    finally:
        conn.close()


def counts(route: Optional[str] = None) -> Dict[str, int]:
    """상태별 건수(진행 중 + 최근 30일 종료)."""
    ensure_schema()
    sql = (f"SELECT status, COUNT(*) FROM {TABLE} WHERE "
           f"(status NOT IN ('{DELIVERED}','{CANCELLED}') OR "
           f"updated_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul') - interval '30 days')")
    vals = []
    if route:
        sql += ' AND route = %s'; vals.append(route)
    sql += ' GROUP BY status'
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, vals)
            return {s: n for s, n in cur.fetchall()}
    finally:
        conn.close()
