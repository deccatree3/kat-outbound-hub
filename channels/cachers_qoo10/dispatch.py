"""통합 채널 '출고지시' — 버튼 한 번에 국내·일본 출고 결과물까지 (UI 없음, 순수 처리).

대상 = 주문수집으로 저장된 '수집' 상태 주문 중 출고지시 가능한 것(collect.split_ready: 배송준비 확인 + 발송기한 경과)
      · 보류 제외 · 일본은 이전 출고요청서(브리프)에 들어간 주문 제외(중복 출고요청 방지).
순서
  0) QSM 재확인 — 신규주문·배송준비 목록에서 빠진 주문(취소 등)은 제외
  1) 국내: KSE 배송접수(createOrders, 사이드바 서버) → K번호 → 출고지시 상태 + QSM 송장 즉시 전송(실서버만)
          → 다원 발주서·패킹리스트·부착문서·쉽먼트 라벨 → ZIP
  2) 일본: 브리프 저장 → KSE 일본 출고요청서(Outbound_ship_conf_btoc) 생성 → 출고지시 상태
          ※ 미매핑 상품이 있으면 일본 출고요청서는 만들지 않음(기존 일본 채널과 같은 안전장치)
결과 dict 에 다운로드 파일(bytes)과 제외·실패 내역을 담아 돌려준다.
"""
import datetime
from typing import Dict, List

from db import qoo10_ledger as L


def pending(route: str) -> Dict[str, List[dict]]:
    """출고지시 대상/제외. {'ready': [...], 'not_ready': [...], 'held': [...], 'dup': [...]}"""
    from channels.cachers_qoo10.collect import split_ready
    rows = L.list_orders(route=route, statuses=[L.COLLECTED], include_raw=True, limit=2000)
    ready, not_ready = split_ready(rows)
    held = L.list_orders(route=route, statuses=[L.HOLD], limit=2000)
    dup = []
    if route == 'JP' and ready:
        from channels.cachers_qoo10._tab_jp import briefed_keys
        prev = briefed_keys()
        dup = [r for r in ready if prev.get(str(r['order_no'])) or prev.get(str(r.get('pack_no') or ''))]
        ready = [r for r in ready if r not in dup]
    return {'ready': ready, 'not_ready': not_ready, 'held': held, 'dup': dup}


_LOG_DDL = """CREATE TABLE IF NOT EXISTS qoo10_dispatch_log (
    id BIGSERIAL PRIMARY KEY, work_date DATE NOT NULL, sequence INT NOT NULL,
    kr_count INT, jp_count INT, created_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul'))"""


def next_seq(day: datetime.date) -> int:
    """그날 다음 차수 = max(출고지시 기록 차수, 일본 브리프 차수) + 1 — 국내만 출고지시한 날도 1차가 겹치지 않게."""
    from db import pg
    from qoo10 import generator as qgen
    n = 0
    try:
        conn = pg.connect()
        with conn.cursor() as cur:
            cur.execute(_LOG_DDL)
            cur.execute("SELECT COALESCE(MAX(sequence), 0) FROM qoo10_dispatch_log WHERE work_date = %s", (day,))
            n = int(cur.fetchone()[0] or 0)
        conn.commit()
        conn.close()
    except Exception:
        pass
    return max(n + 1, int(qgen.next_brief_sequence(day) or 1))


def _log_run(day, seq, kr_count, jp_count):
    from db import pg
    try:
        conn = pg.connect()
        with conn.cursor() as cur:
            cur.execute(_LOG_DDL)
            cur.execute("INSERT INTO qoo10_dispatch_log (work_date, sequence, kr_count, jp_count) VALUES (%s,%s,%s,%s)",
                        (day, seq, kr_count, jp_count))
        conn.commit()
        conn.close()
    except Exception:
        pass


def run(day: datetime.date = None, seq: int = None, lane: str = '') -> Dict:
    """출고지시. day/seq 미지정 = 오늘 · 그날 다음 차수(자동)."""
    from utils.timezone import kst_today
    day = day or kst_today()
    seq = seq or next_seq(day)
    from channels.cachers_qoo10.collect import gone_from_qsm
    out = {'gone': [], 'kr': {}, 'jp': {}, 'day': day, 'seq': seq}
    kr, jp = pending('KR')['ready'], pending('JP')['ready']
    if not (kr or jp):
        return out
    gone = set(gone_from_qsm([str(r['order_no']) for r in kr + jp]))   # 실패 시 예외 → 호출부에서 중단
    for o in gone:
        L.record_error(o, 'pre_dispatch_check', 'QSM 신규주문·배송준비 목록에 없음 (취소 등 확인 필요)')
    out['gone'] = sorted(gone)
    kr = [r for r in kr if str(r['order_no']) not in gone]
    jp = [r for r in jp if str(r['order_no']) not in gone]
    if kr:
        out['kr'] = _run_kr(kr, day, seq, lane)
    if jp:
        out['jp'] = _run_jp(jp, day, seq)
    _log_run(day, seq, len(out['kr'].get('created', [])) if out['kr'] else 0,
             len(out['jp'].get('orders', [])) if out['jp'] else 0)
    return out


def _run_kr(rows: List[dict], day, seq, lane) -> Dict:
    from channels.cachers_qoo10 import kr_outputs as KO
    from channels.cachers_qoo10 import qsm_sync as QS
    from qoo10 import kse_kr_client as kse
    res = {'created': [], 'failed': [], 'invalid': [], 'waybill': None, 'files': [], 'unknown': [],
           'server': None}
    creds = kse.load_credentials()
    if not kse.active_key(creds):
        res['error'] = 'KSE 국내 API-Key 미등록(사이드바)'
        return res
    server_ref = QS.KSE_TEST if creds.get('use_test', True) else QS.KSE_LIVE
    res['server'] = '테스트서버' if server_ref == QS.KSE_TEST else '실서버'
    packages = KO.build_packages(rows)
    ok_pk = []
    for pack, pkg, orders in packages:
        probs = kse.validate_package(pkg)
        (res['invalid'].append((pack, orders, '; '.join(probs))) if probs else ok_pk.append((pack, pkg, orders)))
    if ok_pk:
        by_pack = {p: o for p, _, o in ok_pk}
        for r in kse.create_orders([pkg for _, pkg, _ in ok_pk]):
            orders = by_pack.get(str(r['pack_no']), [])
            if r['ok']:
                L.transition(orders, L.DISPATCHED, action='kse_create', kse_k_no=r['k_no'],
                             local_tracking_no=r['local_no'] or None, region=r['region'] or None,
                             batch_ref=server_ref, dispatch_seq=int(seq))
                res['created'] += orders
            else:
                for o in orders:
                    L.record_error(o, 'kse_create', f"{r['code']} {r['message']}")
                res['failed'].append((r['pack_no'], orders, f"{r['code']} {r['message']}"))
    if res['created'] and server_ref == QS.KSE_LIVE:
        try:
            res['waybill'] = QS.send_kr_waybills(res['created'])
        except Exception as ex:
            res['waybill'] = {'error': str(ex)}
    if res['created']:
        done = L.list_orders(route='KR', order_nos=res['created'], include_raw=True, limit=2000)
        built = KO.build_kr_outputs(done, day, int(seq), lane)
        res['unknown'] = built.get('unknown') or []
        res['missing_glyphs'] = built.get('missing_glyphs') or {}
        if built.get('files'):
            from channels._bulk_download import build_zip
            folder = f"{day.strftime('%y%m%d')}_{int(seq)}차_큐텐국내"
            res['zip'] = (f"{folder}.zip", build_zip(built['files'], folder=folder))
            res['files'] = [n for n, _ in built['files']]
    return res


def _run_jp(rows: List[dict], day, seq) -> Dict:
    from db import mapping as M
    from qoo10 import api_client as qapi
    from qoo10 import generator as qgen
    res = {'orders': [], 'missing': [], 'addr_changes': [], 'audit': None}
    api_orders = [r['raw_json'] for r in rows if r.get('raw_json')]
    ts = day.strftime('%Y%m%d')
    detail = qapi.build_detail_csv_bytes(api_orders)
    brief = qapi.build_brief_csv_bytes(api_orders)
    qsm_rows = qgen.parse_qsm_csv(detail)
    mappings = qgen.load_mappings()
    out_rows, errors, addr_changes = qgen.generate_outbound_rows(qsm_rows, mappings)
    kr_active = M.load_for_channel('cachers_qoo10_kr', active_only=True)
    missing = [e for e in errors if e['원인'] == '상품 매핑 없음' and (e['상품명'], e['옵션정보']) not in kr_active]
    res['addr_changes'] = addr_changes
    if missing:
        res['missing'] = missing
        res['error'] = '신규 상품 매핑 필요 — 일본 출고요청서를 만들지 않았습니다(상품 매핑 등록 후 다시 출고지시)'
        return res
    brief_name = f"API_DeliveryManagement_brief_{ts}_{int(seq)}.csv"
    bid = qgen.save_pending_brief(brief, brief_name, len(api_orders), work_date=day, sequence=int(seq))
    if not bid:
        res['error'] = '브리프 저장 실패 (DB 연결 확인)'
        return res
    xlsx = qgen.build_outbound_xlsx(out_rows)
    name = f"Outbound_ship_conf_btoc_{ts}_{int(seq)}.xlsx"
    try:
        qgen.save_outbound_log(qsm_rows, out_rows, mappings, f"API_DeliveryManagement_detail_{ts}_{int(seq)}.csv")
    except Exception:
        pass
    qgen.save_brief_outbound(bid, xlsx, name)
    orders = [str(r['order_no']) for r in rows]
    L.transition(orders, L.DISPATCHED, action='jp_outbound', brief_id=bid, dispatch_seq=int(seq))
    res.update({'orders': orders, 'brief_id': bid, 'file': (name, xlsx),
                'audit': qgen.compute_audit(qsm_rows, out_rows, mappings)})
    return res
