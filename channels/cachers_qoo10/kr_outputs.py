"""통합 채널 — 국내 출고 산출물 (순수 함수, UI 없음).

ledger 행(db.qoo10_ledger.list_orders, raw_json 포함 조회) →
  - KSE createOrders 패키지 (qoo10.kse_kr_client.build_package)
  - 다원 발주서 / 패킹리스트 / KSE 부착문서 (outputs.daone.builder, outputs.packing, outputs.kse_label.attached)
  - 쉽먼트 라벨 (outputs.kse_label.shipment_label)
기존 '국내 출고' 탭이 KSE OMS 주문내역 xlsx 로 하던 일을 API 데이터로 대체한다.
"""
import datetime
from typing import Dict, List, Optional, Tuple

from qoo10 import kse_kr_client as kse

# 쉽먼트 라벨 오른쪽 위 라인코드 — KSE OMS 원본 라벨(캐처스) 표기 'L3' (2026-12-28 원본 대조로 확정)
DEFAULT_LANE = 'L3'


def _raw(r: dict) -> dict:
    raw = r.get('raw_json') or {}
    return raw if isinstance(raw, dict) else {}


def group_rows_by_pack(rows: List[dict]) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for r in rows:
        out.setdefault(str(r.get('pack_no') or r.get('order_no')), []).append(r)
    return out


def build_packages(rows: List[dict]) -> List[Tuple[str, dict, List[str]]]:
    """ledger 행 → [(pack_no, KSE 패키지, [order_no...])]."""
    out = []
    for pack, rs in group_rows_by_pack(rows).items():
        pkg = kse.build_package([_raw(r) for r in rs])
        out.append((pack, pkg, [str(r['order_no']) for r in rs]))
    return out


def recipient_conflicts(packages: List[Tuple[str, dict, List[str]]],
                        recent_raw: Optional[List[dict]] = None) -> Dict[str, str]:
    """KSE 동일 수취인 24시간 제한 점검.
    packages 안에서 같은 수취인이 2개 이상 장바구니 / recent_raw(최근 24시간 출고지시분)와 겹침 → {pack_no: 사유}
    """
    seen: Dict[tuple, str] = {}
    issues: Dict[str, str] = {}
    for raw in recent_raw or []:
        try:
            seen.setdefault(kse.recipient_key(kse.build_package([raw])), 'recent')
        except Exception:
            pass
    for pack, pkg, _ in packages:
        k = kse.recipient_key(pkg)
        if k in seen:
            issues[pack] = ('최근 24시간 내 같은 수취인 접수 있음' if seen[k] == 'recent'
                            else f'같은 수취인 장바구니 {seen[k]} 와 중복')
        else:
            seen[k] = pack
    return issues


def kse_rows_from_ledger(rows: List[dict]) -> List[dict]:
    """다원 빌더(kse_oms_to_daone_with_mapping)가 읽는 키로 변환 (KSE OMS 주문내역 xlsx 대체)."""
    out = []
    for r in rows:
        raw = _raw(r)
        out.append({
            '상품명(판매마켓대표상품명)': r.get('product_name') or raw.get('itemTitle') or '',
            '옵션명': r.get('product_option') or raw.get('option') or '',
            '수량': str(r.get('qty') or raw.get('orderQty') or 1),
            '판매마켓': 'qoo10jp',
            '장바구니번호': str(r.get('pack_no') or ''),
            '주문번호': str(r.get('order_no') or ''),
            '접수번호': r.get('kse_k_no') or '',
            '도착지송장번호': r.get('local_tracking_no') or '',
        })
    return out


def labels_from_ledger(rows: List[dict], date: datetime.date, lane: str = '',
                       shipper: str = '캐처스') -> List[dict]:
    """K번호가 있는 행만, 장바구니 1개 = 라벨 1장."""
    from outputs.kse_label.shipment_label import region_code
    labels = []
    for pack, rs in group_rows_by_pack([r for r in rows if r.get('kse_k_no')]).items():
        h = rs[0]
        labels.append({
            'order_no': h.get('order_no'), 'pack_no': pack, 'box_seq': '1/1',
            'date': date.strftime('%Y-%m-%d'), 'lane': lane or DEFAULT_LANE, 'k_no': h.get('kse_k_no'),
            'shipper': shipper, 'region': region_code(h.get('region') or ''),
            'items': [{'name': r.get('product_name') or '', 'option': r.get('product_option') or '',
                       'qty': r.get('qty') or 1} for r in rs],
        })
    return labels


def build_kr_outputs(rows: List[dict], work_date: datetime.date, sequence,
                     lane: str = '') -> dict:
    """출고지시(K번호 발급)된 국내 행 → 물류센터 전달 파일 묶음.
    반환: {'files': [(name, bytes)], 'unknown': [...], 'incomplete': [...], 'missing_glyphs': {...}}
    """
    from db import mapping as _map
    from outputs.daone.builder import (kse_oms_to_daone_with_mapping, build_kse_kr_order_xlsx,
                                       build_daone_xlsx)
    from outputs.packing.boxes import compute_packing
    from outputs.kse_label.attached import build_kse_attached_pdf
    from outputs.kse_label.shipment_label import build_shipment_label_pdf, missing_glyphs

    res = kse_oms_to_daone_with_mapping(kse_rows_from_ledger(rows),
                                        _map.load_for_channel('cachers_qoo10_kr'))
    daone_rows = res['daone_rows']
    out = {'files': [], 'unknown': res['unknown_rows'], 'incomplete': res['incomplete_rows'],
           'missing_glyphs': {}}
    yymmdd = work_date.strftime('%y%m%d')
    # 파일명 구분자: 정수면 'N차'(기존), 문자열이면 그대로(출고지시 시각 HHMM, 예 '1730')
    tag = f"{sequence}차" if isinstance(sequence, int) else f"{sequence}_"
    if daone_rows and not res['unknown_rows']:
        n_orders = len({r.get('고객주문번호') for r in daone_rows if r.get('고객주문번호')})
        n_qty = sum(int(r.get('주문수량', 0) or 0) for r in daone_rows)
        suffix = f"(주문건수 {n_orders}, 주문수량 {n_qty})"
        out['suffix'] = suffix   # ZIP 폴더명에도 붙인다(기존 국내 채널과 동일)
        out['files'].append((f"{yymmdd}_{tag}발주서_큐텐국내{suffix}.xlsx",
                             build_kse_kr_order_xlsx(daone_rows)))
        out['files'].append((f"{yymmdd}_{tag}패킹리스트_큐텐국내{suffix}.xlsx",
                             build_daone_xlsx(daone_rows, add_packing_columns=True)))
        packed = compute_packing(list(daone_rows))
        out['files'].append((f"{yymmdd}_{tag.rstrip('_')}_KSE_부착문서.pdf",
                             build_kse_attached_pdf(packed, work_date)))
    labels = labels_from_ledger(rows, work_date, lane)
    if labels:
        out['missing_glyphs'] = missing_glyphs(labels)
        out['files'].append((f"{yymmdd}_{tag.rstrip('_')}_KSE쉽먼트라벨.pdf",
                             build_shipment_label_pdf(labels)))
    return out
