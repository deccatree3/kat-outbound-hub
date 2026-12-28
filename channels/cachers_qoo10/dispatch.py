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


def run(lane: str = '') -> Dict:
    """출고지시. 날짜·시각 = 지금(KST). 국내 파일명 = 기존 국내 채널과 동일('N차' = 그날 국내 출고지시 순번),
    일본 출고요청서 파일명은 출고지시 시각(HHMM)."""
    from utils.timezone import kst_now
    now = kst_now()
    day, seq = now.date(), now.strftime('%H%M')
    tag = now.strftime('%Y%m%d_%H%M')   # 출고지시 묶음 표시(다시 받기용)
    from channels.cachers_qoo10.collect import gone_from_qsm
    out = {'gone': [], 'kr': {}, 'jp': {}, 'day': day, 'seq': seq, 'tag': tag}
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
        out['kr'] = _run_kr(kr, day, seq, lane, tag)
    if jp:
        out['jp'] = _run_jp(jp, day, seq, tag)
    return out


def _run_kr(rows: List[dict], day, seq, lane, tag) -> Dict:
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
                             batch_ref=server_ref, dispatch_tag=tag)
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
        n = L.day_seq(tag, 'KR')   # 파일명 'N차' = 그날 국내 출고지시 몇 번째(기존 국내 채널과 동일 이름)
        built = KO.build_kr_outputs(done, day, n, lane)
        res['unknown'] = built.get('unknown') or []
        res['missing_glyphs'] = built.get('missing_glyphs') or {}
        if built.get('files'):
            from channels._bulk_download import build_zip
            folder = f"{day.strftime('%y%m%d')}_{n}차_큐텐국내{built.get('suffix', '')}"
            res['zip'] = (f"{folder}.zip", build_zip(built['files'], folder=folder))
            res['files'] = [n for n, _ in built['files']]
    return res


def _run_jp(rows: List[dict], day, seq, tag) -> Dict:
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
    brief_name = f"API_DeliveryManagement_brief_{ts}_{seq}.csv"
    brief_seq = int(qgen.next_brief_sequence(day) or 1)   # 브리프 DB 칸은 정수 — 화면·파일명엔 안 씀
    bid = qgen.save_pending_brief(brief, brief_name, len(api_orders), work_date=day, sequence=brief_seq)
    if not bid:
        res['error'] = '브리프 저장 실패 (DB 연결 확인)'
        return res
    xlsx = qgen.build_outbound_xlsx(out_rows)
    name = f"Outbound_ship_conf_btoc_{ts}_{seq}.xlsx"
    try:
        qgen.save_outbound_log(qsm_rows, out_rows, mappings, f"API_DeliveryManagement_detail_{ts}_{seq}.csv")
    except Exception:
        pass
    qgen.save_brief_outbound(bid, xlsx, name)
    orders = [str(r['order_no']) for r in rows]
    L.transition(orders, L.DISPATCHED, action='jp_outbound', brief_id=bid, dispatch_tag=tag)
    res.update({'orders': orders, 'brief_id': bid, 'file': (name, xlsx),
                'audit': qgen.compute_audit(qsm_rows, out_rows, mappings)})
    return res


def rebuild(tag: str) -> Dict:
    """최근 출고지시 다시 받기 — tag('YYYYMMDD_HHMM') 묶음을 주문 기록으로 다시 만든다.
    국내 ZIP·일본 출고요청서 모두 현재 양식·현재 상품 매핑 기준(일본도 2026-12-28부터 재생성 — 저장 파일 사용 안 함)."""
    from channels.cachers_qoo10 import kr_outputs as KO
    from channels._bulk_download import build_zip
    from db import mapping as M
    from qoo10 import api_client as qapi
    from qoo10 import generator as qgen
    day = datetime.datetime.strptime(tag[:8], '%Y%m%d').date()
    hhmm = tag[9:13]
    out = {'kr_zip': None, 'jp_files': [], 'unknown': [], 'jp_missing': []}
    kr_rows = L.list_by_tag(tag, 'KR')
    if kr_rows:
        n = L.day_seq(tag, 'KR')
        built = KO.build_kr_outputs(kr_rows, day, n, '')
        out['unknown'] = built.get('unknown') or []
        if built.get('files'):
            folder = f"{day.strftime('%y%m%d')}_{n}차_큐텐국내{built.get('suffix', '')}"
            out['kr_zip'] = (f"{folder}.zip", build_zip(built['files'], folder=folder))
    api_orders = [r['raw_json'] for r in L.list_by_tag(tag, 'JP') if r.get('raw_json')]
    if api_orders:
        qsm_rows = qgen.parse_qsm_csv(qapi.build_detail_csv_bytes(api_orders))
        out_rows, errors, _ = qgen.generate_outbound_rows(qsm_rows, qgen.load_mappings(), ship_date=day)
        kr_active = M.load_for_channel('cachers_qoo10_kr', active_only=True)
        out['jp_missing'] = [e for e in errors if e['원인'] == '상품 매핑 없음'
                             and (e['상품명'], e['옵션정보']) not in kr_active]
        if out_rows and not out['jp_missing']:
            out['jp_files'].append((f"Outbound_ship_conf_btoc_{day.strftime('%Y%m%d')}_{hhmm}.xlsx",
                                    qgen.build_outbound_xlsx(out_rows)))
    return out
