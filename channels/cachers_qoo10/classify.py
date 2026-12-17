"""Qoo10 주문 출고구분 — 택배사 + 상품 매핑 이중 기준 (순수 함수, UI 없음).

1차 경로 = QSM 주문의 택배사(DeliveryCompany): 'KSE' → 국내(KR), 그 외 → 일본(JP).
  신규주문 단계에 QSM이 이미 셋팅해 둠. 실데이터(2026-11~12, 62건)에서 KSE/佐川急便 이분,
  한 장바구니(packNo)에 택배사가 섞인 건 0건 → Qoo10이 배송사별로 장바구니를 분리.
2차 = 상품 매핑((상품명, 옵션) → jp_map / kr_map, 활성 매핑만). 교차검증 + SKU 전개용.

플래그:
  MATCH        택배사 경로 == 매핑 경로
  MISMATCH     택배사 경로 != 매핑 경로 → 자동처리 보류(운영자 확인)
  NEED_MAPPING 매핑 없음 → 경로는 택배사로 진행, SKU 전개(다원/KSE) 위해 매핑 필요
  CONFLICT     같은 상품이 국내·일본 양쪽 활성 매핑 → 매핑 정리 필요(경로는 택배사로)
  NO_CARRIER   택배사 공란 → 매핑 경로로 대체(매핑도 없으면 UNKNOWN 경로)
"""
from dataclasses import dataclass, asdict
from typing import Dict, Iterable, List, Optional, Tuple

KR = 'KR'
JP = 'JP'
UNKNOWN = 'UNKNOWN'

MATCH = 'MATCH'
MISMATCH = 'MISMATCH'
NEED_MAPPING = 'NEED_MAPPING'
CONFLICT = 'CONFLICT'
NO_CARRIER = 'NO_CARRIER'

FLAG_LABEL = {
    MATCH: '일치',
    MISMATCH: '경로불일치',
    NEED_MAPPING: 'SKU매핑필요',
    CONFLICT: '매핑충돌',
    NO_CARRIER: '택배사없음',
}
ROUTE_LABEL = {KR: '국내', JP: '일본', UNKNOWN: '미정'}

KR_CARRIERS = {'KSE'}  # 화이트리스트: 이 값이면 국내, 나머지는 일본


@dataclass
class Classified:
    order_no: str
    pack_no: str
    carrier: str
    product_name: str
    option: str
    route: str            # 최종 경로 KR/JP/UNKNOWN
    carrier_route: Optional[str]
    mapping_route: Optional[str]   # KR/JP/None(미매핑)/'BOTH'(충돌)
    flag: str
    auto_ok: bool         # 자동처리 가능 여부 (MATCH 만 True)
    row: dict             # 원본 행

    def to_dict(self) -> dict:
        d = asdict(self)
        d['route_label'] = ROUTE_LABEL.get(self.route, self.route)
        d['flag_label'] = FLAG_LABEL.get(self.flag, self.flag)
        return d


def _get(row: dict, *keys) -> str:
    for k in keys:
        v = row.get(k)
        if v not in (None, ''):
            return str(v).strip()
    return ''


def carrier_route(carrier: str) -> Optional[str]:
    c = (carrier or '').strip()
    if not c:
        return None
    return KR if c.upper() in {x.upper() for x in KR_CARRIERS} else JP


def mapping_route(key: Tuple[str, str], jp_map: Dict, kr_map: Dict) -> Optional[str]:
    in_jp = key in jp_map
    in_kr = key in kr_map
    if in_jp and in_kr:
        return 'BOTH'
    if in_kr:
        return KR
    if in_jp:
        return JP
    return None


def classify_one(row: dict, jp_map: Dict, kr_map: Dict) -> Classified:
    """row: QSM API 원본 dict(itemTitle/option/DeliveryCompany/orderNo/packNo)
    또는 api_response_to_qsm_dict 결과(상품명/옵션정보/택배사/주문번호/장바구니번호) 모두 허용."""
    name = _get(row, 'itemTitle', '상품명')
    option = _get(row, 'option', '옵션정보')
    carrier = _get(row, 'DeliveryCompany', '택배사')
    c_route = carrier_route(carrier)
    m_route = mapping_route((name, option), jp_map, kr_map)

    if c_route is None:
        flag = NO_CARRIER
        route = m_route if m_route in (KR, JP) else UNKNOWN
    elif m_route == 'BOTH':
        flag, route = CONFLICT, c_route
    elif m_route is None:
        flag, route = NEED_MAPPING, c_route
    elif m_route == c_route:
        flag, route = MATCH, c_route
    else:
        flag, route = MISMATCH, c_route

    return Classified(
        order_no=_get(row, 'orderNo', '주문번호'),
        pack_no=_get(row, 'packNo', '장바구니번호'),
        carrier=carrier,
        product_name=name,
        option=option,
        route=route,
        carrier_route=c_route,
        mapping_route=m_route,
        flag=flag,
        auto_ok=(flag == MATCH),
        row=row,
    )


def classify_orders(rows: Iterable[dict], jp_map: Dict, kr_map: Dict) -> List[Classified]:
    return [classify_one(r, jp_map, kr_map) for r in rows]


def summarize(items: List[Classified]) -> dict:
    """경로별·플래그별 건수 + 택배사 혼재 장바구니(packNo) 목록."""
    by_route: Dict[str, int] = {}
    by_flag: Dict[str, int] = {}
    pack_routes: Dict[str, set] = {}
    for it in items:
        by_route[it.route] = by_route.get(it.route, 0) + 1
        by_flag[it.flag] = by_flag.get(it.flag, 0) + 1
        if it.pack_no:
            pack_routes.setdefault(it.pack_no, set()).add(it.route)
    mixed_packs = sorted(p for p, rs in pack_routes.items() if len(rs) > 1)
    return {'total': len(items), 'by_route': by_route, 'by_flag': by_flag,
            'mixed_packs': mixed_packs}
