"""밀크런 2차 결과물 3개 파일 생성.

1) 취합리스트 (서현_밀크런_취합리스트_*_FC.xlsx)
2) 팔레트적재리스트 (밀크런_물류부착문서2 (팔레트적재리스트)_FC_*.xlsx)
3) 재고이동건 (쿠팡 재고이동건_YYYY_MM월.xlsx) — 기존 파일에 새 시트 추가

모두 openpyxl 로 생성. 샘플 형식을 기준으로 컬럼 순서/위치 재현.
"""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from rocketgrowth.coupang_result import LabelInfo
from rocketgrowth.pallet_assign import PalletAssignment, PalletEntry


# 에이지샷 1호 인박스 → 에이지샷 9호 max fit (정리.xlsx Sheet3)
_AGETSHOT_OUTBOX_CAPACITY = 100


def _is_agetshot_bundle_secondary(it: "SecondaryItem") -> bool:
    """에이지샷 번들 SKU 식별. _helpers.is_agetshot_bundle 의 SecondaryItem 버전."""
    pname = it.product_name or ''
    oname = it.option_name or ''
    if '에이지샷' in pname and ('2개' in oname or '3개' in oname):
        return True
    wname = it.wms_product_name or ''
    if '에이지샷' in wname and (it.unit_qty in (2, 3)):
        return True
    return False


# ============================================================================
# 공통 데이터 구조
# ============================================================================
@dataclass
class SecondaryItem:
    """2차 결과물 생성을 위한 SKU 단위 데이터."""

    coupang_option_id: int
    sku_id: int | None              # 거래명세서 상품번호 (= sku_id)
    coupang_product_id: int | None
    product_name: str               # 쿠팡 등록상품명 (팔레트적재리스트용)
    option_name: str | None
    own_wms_barcode: str | None
    coupang_barcode: str | None     # 쿠팡 부착바코드 (S00...)
    parent_wms_barcode: str | None
    unit_qty: int                   # 1, 2, 3, 6 ...
    inbound_qty: int                # 확정 수량 (낱개)
    box_qty: int                    # 박스 입수량
    boxes: int                      # 박스 수
    weight_g: int                   # 단위 중량 (g)
    expiry_date: date | None        # 소비기한
    manufacture_date: date | None   # 제조일자
    shelf_life_days: int | None     # 유통기한일수
    wms_product_name: str | None = None  # WMS 제품명 (취합리스트용)


def attached_barcode_and_type(item: SecondaryItem) -> tuple[str, str]:
    """이 SKU 의 부착바코드와 종류 반환."""
    if item.coupang_barcode and item.coupang_barcode.startswith("S0"):
        return item.coupang_barcode, "쿠팡바코드"
    return (item.own_wms_barcode or ""), "88코드"


def calc_weight_kg(item: SecondaryItem, boxes_in_section: int) -> float:
    """중량 = (단위중량 × 수량 + 500g × 박스수) / 1000 (kg)."""
    qty = boxes_in_section * item.box_qty
    return (item.weight_g * qty + 500 * boxes_in_section) / 1000


def build_share_sheet_tsv(
    items: list[SecondaryItem],
    *,
    request_date: date,
    arrival_date: date,
    company_short: str,
    inbound_id: str,
    status_text: str = "입고생성완료",
    include_header: bool = False,
    pallet_assignment: PalletAssignment | None = None,
) -> str:
    """공유시트 데이터를 탭 구분 텍스트(TSV)로 반환 — 클립보드 복사용.

    헤더 미포함이 기본 (기존 공유시트에 append 용도). include_header=True 면 헤더도 포함.
    pallet_assignment 가 주어지면 취합리스트와 동일한 팔레트 순서로 정렬.
    """
    headers = [
        "요청일", "번들요청일", "채널", "우선순위", "상품명", "유형",
        "수량", "입수량", "박스수", "옵션ID", "소비기한",
        "도착예정일", "입고ID", "처리상태",
    ]
    channel = f"{company_short}컴밀크런"
    rd = request_date.isoformat()
    ad = arrival_date.isoformat()

    # 팔레트 할당이 있으면 취합리스트와 동일 순서 (팔레트1 → 팔레트2 → ...)
    if pallet_assignment is not None:
        item_by_opt = {it.coupang_option_id: it for it in items}
        ordered: list[SecondaryItem] = []
        seen: set[int] = set()
        for pallet in pallet_assignment.pallets:
            for entry in pallet:
                it = item_by_opt.get(entry.key)
                if it and it.coupang_option_id not in seen and it.boxes > 0:
                    ordered.append(it)
                    seen.add(it.coupang_option_id)
        # 팔레트 미할당 / boxes>0 인데 누락된 항목 폴백
        for it in items:
            if it.boxes > 0 and it.coupang_option_id not in seen:
                ordered.append(it)
                seen.add(it.coupang_option_id)
    else:
        ordered = [it for it in items if it.boxes > 0]

    rows: list[list[str]] = []
    if include_header:
        rows.append(headers)
    for it in ordered:
        name = it.wms_product_name or it.product_name or ""
        _uq = int(it.unit_qty or 1)
        type_str = "단품" if _uq <= 1 else f"{_uq}번들"
        exp = it.expiry_date.isoformat() if it.expiry_date else ""
        rows.append([
            rd, rd, channel, "",            # 요청일/번들요청일/채널/우선순위
            name, type_str,                  # 상품명/유형
            str(int(it.inbound_qty)), str(int(it.box_qty)), str(int(it.boxes)),
            str(it.coupang_option_id), exp,
            ad, str(inbound_id), status_text,
        ])
    return "\n".join("\t".join(r) for r in rows)


def build_share_sheet(
    items: list[SecondaryItem],
    *,
    request_date: date,
    arrival_date: date,
    company_short: str,
    inbound_id: str,
    status_text: str = "입고생성완료",
) -> bytes:
    """공유시트 xlsx 생성 — 14컬럼 단일 시트.

    컬럼: 요청일, 번들요청일, 채널, 우선순위, 상품명, 유형, 수량, 입수량, 박스수,
          옵션ID, 소비기한, 도착예정일, 입고ID, 처리상태
    """
    import xlsxwriter as _xw

    headers = [
        "요청일", "번들요청일", "채널", "우선순위", "상품명", "유형",
        "수량", "입수량", "박스수", "옵션ID", "소비기한",
        "도착예정일", "입고ID", "처리상태",
    ]

    buf = BytesIO()
    wb = _xw.Workbook(buf, {"in_memory": True})
    ws = wb.add_worksheet("Sheet1")
    date_fmt = wb.add_format({"num_format": "yyyy-mm-dd"})

    for c, h in enumerate(headers):
        ws.write_string(0, c, h)

    channel = f"{company_short}컴밀크런"
    for r, it in enumerate(items, start=1):
        if it.boxes <= 0:
            continue
        # 상품명: WMS 제품명 우선 (취합리스트와 동일 규칙)
        name = it.wms_product_name or it.product_name or ""
        ws.write_datetime(r, 0, request_date, date_fmt)   # 요청일
        ws.write_datetime(r, 1, request_date, date_fmt)   # 번들요청일
        ws.write_string(r, 2, channel)                    # 채널
        # 우선순위 (3) - 비움
        ws.write_string(r, 4, name)                       # 상품명
        # 유형: WMS 낱개수량(unit_qty) 기준 — 1이면 '단품', 2 이상이면 'N번들'
        _uq = int(it.unit_qty or 1)
        ws.write_string(r, 5, "단품" if _uq <= 1 else f"{_uq}번들")
        ws.write_number(r, 6, int(it.inbound_qty))        # 수량
        ws.write_number(r, 7, int(it.box_qty))            # 입수량
        ws.write_number(r, 8, int(it.boxes))              # 박스수
        ws.write_string(r, 9, str(it.coupang_option_id))  # 옵션ID
        if it.expiry_date:
            ws.write_datetime(r, 10, it.expiry_date, date_fmt)
        ws.write_datetime(r, 11, arrival_date, date_fmt)  # 도착예정일
        ws.write_string(r, 12, str(inbound_id))           # 입고ID
        ws.write_string(r, 13, status_text)               # 처리상태

    ws.set_column(4, 4, 40)  # 상품명 폭
    ws.set_column(0, 1, 12)
    ws.set_column(11, 11, 12)
    ws.set_column(12, 12, 22)
    ws.freeze_panes(1, 0)

    wb.close()
    buf.seek(0)
    return buf.getvalue()


# ============================================================================
# 1) 취합리스트 (서현_밀크런_취합리스트_*_FC.xlsx)
# ============================================================================
def build_consolidation_list(
    items: list[SecondaryItem],
    pallet_assignment: PalletAssignment,
    fc_name: str,
    work_date: date,
    company_short: str = "서현",
    milkrun_id: str | None = None,
) -> bytes:
    """취합리스트 엑셀 생성 (밀크런).

    컬럼:
        1(A): 상품명           2(B): 바코드(WMS)     3(C): 바코드(부착)
        4(D): 확정수량         5(E): 소비기한        6(F): 제조일자
        7(G): 박스 입수량      8(H): 박스수
        9(I): 인박스           10(J): 아웃박스       ← 에이지샷 번들만 채움, 그 외 '-'
       11(K): 파레트번호       12(L): 파레트수       ← 같은 팔레트 행들의 셀 병합
       13(M): 중량kg
    상단 요약 헤더는 F1~M1 (NO/요청ID/FC/SKU수/총수량/총박스수/총팔레트수/총중량).
    우측 번들작업표: P7 마커 + P~T (바코드WMS/바코드부착/상품명/수량/소비기한).
    짝수 팔레트(2,4,...) 행은 옅은 빨강(살구색) 배경.
    """
    from outputs.packing.boxes import select_outbox_for as _select_outbox

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "상품리스트"

    thin = Side(border_style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    bold = Font(bold=True)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_align = Alignment(horizontal="left", vertical="center", wrap_text=True)
    yellow = PatternFill("solid", fgColor="FFFF00")
    green = PatternFill("solid", fgColor="92D050")
    gray = PatternFill("solid", fgColor="E8E8E8")
    even_pallet_fill = PatternFill("solid", fgColor="FBE2D5")  # 옅은 빨강

    # ===== 상단 요약 헤더 (R1) — 회색, F~M =====
    summary_headers = ["NO", "요청ID", "FC", "SKU 수", "총 수량", "총 박스수", "총 팔레트수", "총 중량"]
    for i, h in enumerate(summary_headers, start=6):  # F~M
        c = ws.cell(row=1, column=i, value=h)
        c.font = bold
        c.alignment = center
        c.border = border
        c.fill = gray

    # 합계 데이터 (R2)
    sku_count = sum(1 for it in items if it.boxes > 0)
    total_qty = sum(it.inbound_qty for it in items if it.boxes > 0)
    total_boxes = sum(it.boxes for it in items)
    total_pallets = pallet_assignment.pallet_count
    total_weight_kg = sum(
        (it.weight_g * it.inbound_qty + 500 * it.boxes) / 1000 for it in items if it.boxes > 0
    )

    row2 = [1, milkrun_id or "", fc_name, sku_count, total_qty, total_boxes, total_pallets, round(total_weight_kg, 2)]
    for i, v in enumerate(row2, start=6):
        c = ws.cell(row=2, column=i, value=v)
        c.alignment = center
        c.border = border

    # Total 행 (R5) — "total" 은 H(col 8), 그 뒤 I~M 에 5개 합계
    tc = ws.cell(row=5, column=8, value="total")
    tc.font = bold
    tc.alignment = center
    for i, v in enumerate([sku_count, total_qty, total_boxes, total_pallets, round(total_weight_kg, 2)], start=9):
        c = ws.cell(row=5, column=i, value=v)
        c.alignment = center
        c.border = border
        c.font = bold

    # ===== 좌측 블록 헤더 (R8) — 팔레트 적재용 =====
    bundle_header = [
        fc_name,             # 1 A
        "바코드(WMS)",       # 2 B
        "바코드(부착)",      # 3 C
        "확정수량",          # 4 D
        "소비기한",          # 5 E
        "제조일자",          # 6 F
        "박스\n입수량",      # 7 G
        "박스수",            # 8 H
        "인박스",            # 9 I — NEW
        "아웃박스",          # 10 J — NEW
        "파레트번호",        # 11 K
        "파레트수",          # 12 L
        "중량kg",            # 13 M
    ]
    for i, h in enumerate(bundle_header, start=1):
        c = ws.cell(row=8, column=i, value=h)
        c.font = bold
        c.alignment = center
        c.border = border
        # 첫 3개는 초록, 나머지는 노랑 (샘플 패턴)
        c.fill = green if i <= 3 else yellow

    # ===== 우측 번들 정보 (P7 marker, R8 headers, R9~) =====
    marker = ws.cell(row=7, column=16, value="■ 번들작업표")
    marker.font = Font(bold=True, size=12)
    marker.alignment = Alignment(horizontal="left", vertical="center")

    bundle_right_headers = [
        ("바코드(WMS)", 16),  # P
        ("바코드(부착)", 17),  # Q
        ("상품명", 18),        # R
        ("수량", 19),          # S
        ("소비기한", 20),      # T
    ]
    for label, col in bundle_right_headers:
        c = ws.cell(row=8, column=col, value=label)
        c.font = bold
        c.alignment = center
        c.border = border
        c.fill = green if col <= 18 else yellow

    # ===== 데이터 (R9~) =====
    item_by_opt = {it.coupang_option_id: it for it in items}
    rows_to_write: list[tuple[int, PalletEntry, SecondaryItem]] = []
    for p_idx, pallet in enumerate(pallet_assignment.pallets, start=1):
        for entry in pallet:
            it = item_by_opt.get(entry.key)
            if it:
                rows_to_write.append((p_idx, entry, it))

    pallet_row_ranges: dict[int, list[int]] = {}

    # 스키니퓨리티 선물세트 합포장 쇼핑백
    GIFT_SET_BC = "8809744301273"
    GIFT_BAG_BC = "8809744301525"
    GIFT_BAG_NAME = "스키니퓨리티 선물세트 쇼핑백 - 스키니퓨리티 선물세트(7T*4종) 박스에 합포장"

    r = 9
    for pallet_no, entry, it in rows_to_write:
        boxes_here = entry.boxes
        qty_here = boxes_here * it.box_qty
        weight = round((it.weight_g * qty_here + 500 * boxes_here) / 1000, 2)

        # 인박스/아웃박스 — 에이지샷 번들만 채움, 그 외 '-'
        if _is_agetshot_bundle_secondary(it):
            inbox_label = "에이지샷 1호"
            obox, _fit = _select_outbox(inbox_label, it.box_qty or 1)
            outbox_label = obox or "-"
        else:
            inbox_label = "-"
            outbox_label = "-"

        row_data = [
            it.wms_product_name or it.product_name,    # 1 A
            it.own_wms_barcode or "",                 # 2 B
            attached_barcode_and_type(it)[0],         # 3 C
            qty_here,                                 # 4 D
            it.expiry_date.strftime("%Y-%m-%d") if it.expiry_date else "",   # 5 E
            it.manufacture_date.strftime("%Y-%m-%d") if it.manufacture_date else "",  # 6 F
            it.box_qty,                               # 7 G
            boxes_here,                               # 8 H
            inbox_label,                              # 9 I
            outbox_label,                             # 10 J
            pallet_no,                                # 11 K
            None,                                     # 12 L — 병합 후 채움
            weight,                                   # 13 M
        ]
        for i, v in enumerate(row_data, start=1):
            c = ws.cell(row=r, column=i, value=v)
            c.alignment = left_align if i == 1 else center
            c.border = border
            if pallet_no % 2 == 0:
                c.fill = even_pallet_fill

        pallet_row_ranges.setdefault(pallet_no, []).append(r)
        r += 1

        # 선물세트면 쇼핑백 합포장 행 1개 추가
        if str(it.own_wms_barcode or "") == GIFT_SET_BC:
            bag_row = [
                GIFT_BAG_NAME,  # 1 A
                GIFT_BAG_BC,    # 2 B
                GIFT_BAG_BC,    # 3 C
                qty_here,       # 4 D
                "", "", "", "",  # 5~8 (소비기한~박스수)
                "-", "-",        # 9~10 (인박스/아웃박스)
                "", "", "",      # 11~13 (파레트번호/수/중량)
            ]
            for i, v in enumerate(bag_row, start=1):
                c = ws.cell(row=r, column=i, value=v)
                c.alignment = left_align if i == 1 else center
                c.border = border
                if pallet_no % 2 == 0:
                    c.fill = even_pallet_fill
            r += 1

    # 파레트수 컬럼 (12, L) 병합 + 값 = 1
    for pallet_no, rows in pallet_row_ranges.items():
        if not rows:
            continue
        first, last = rows[0], rows[-1]
        ws.cell(row=first, column=12, value=1).alignment = center
        ws.cell(row=first, column=12).border = border
        if pallet_no % 2 == 0:
            ws.cell(row=first, column=12).fill = even_pallet_fill
        if last > first:
            ws.merge_cells(start_row=first, end_row=last, start_column=12, end_column=12)

    # ===== 우측 번들 데이터 (R9~ col 16-20 = P~T) =====
    bundle_items = [
        it for it in items
        if it.unit_qty and it.unit_qty >= 2 and (it.inbound_qty or 0) > 0
    ]
    bundle_items.sort(key=lambda x: x.product_name or "")
    rb = 9
    for it in bundle_items:
        attached, _ = attached_barcode_and_type(it)
        right_data = [
            (it.own_wms_barcode or "", 16),  # P
            (attached, 17),                   # Q
            (it.wms_product_name or it.product_name, 18),  # R
            (it.inbound_qty, 19),             # S
            (it.expiry_date.strftime("%Y-%m-%d") if it.expiry_date else "", 20),  # T
        ]
        for v, col in right_data:
            c = ws.cell(row=rb, column=col, value=v)
            # R열(18, 상품명) 좌측, 나머지 가운데
            c.alignment = left_align if col == 18 else center
            c.border = border
        rb += 1

    # ===== 컬럼 너비 =====
    # A, R = 70 / B, C, P, Q = 16 / I, J(인박스/아웃박스) = 13 / 나머지 = 10.7
    width_map = {
        "A": 70, "B": 16, "C": 16,
        "D": 10.7, "E": 10.7, "F": 10.7, "G": 10.7, "H": 10.7,
        "I": 13, "J": 13,
        "K": 10.7, "L": 10.7, "M": 10.7,
        "P": 16, "Q": 16, "R": 70, "S": 10.7, "T": 10.7,
    }
    for col_letter, w in width_map.items():
        ws.column_dimensions[col_letter].width = w

    buf = BytesIO()
    wb.save(buf)
    wb.close()
    buf.seek(0)
    return buf.getvalue()


def parcel_box_rows(
    items: list[SecondaryItem],
    fc_name: str,
    sku_order: list[str] | None = None,
    brand: str | None = None,
) -> list[dict]:
    """택배 박스 단위 분할 + 아웃박스NO 부여 (취합리스트·출고요청서 공통).

    반환 dict 키: fc, option_id, product_name, wms_barcode, attached_barcode,
    qty, expiry, in_box, out_box, out_box_no.

    박스 NO 는 sku_order(부착문서 SKU 나열 순서) → 같은 SKU 내 수량 적은 것
    먼저 순으로 1 부터 순차 부여. 취합리스트와 출고요청서가 동일 박스 순서를
    공유하도록 두 빌더가 모두 이 함수를 사용한다.
    """
    # ─── 박스 단위 분할 ─────
    # SKU별 박스 entry 리스트 (qty, inbox, outbox) + 매칭 SKU
    # 일반 SKU: box_qty 기준 분할, 인박스/아웃박스 = '-'
    # 에이지샷 번들 (캐처스 only): 100단위 분할, 인박스='에이지샷 1호', 아웃박스 best-fit
    from outputs.packing.boxes import select_outbox_for as _select_outbox

    sku_to_boxes: dict[str, tuple[SecondaryItem, list[tuple[int, str, str]]]] = {}
    for it in items:
        if (it.inbound_qty or 0) <= 0:
            continue
        q = int(it.inbound_qty)
        is_agetshot = (brand == 'cachers') and _is_agetshot_bundle_secondary(it)
        if is_agetshot:
            # 1번들 = 1 에이지샷 1호 인박스, 100단위 = 1 에이지샷 9호 아웃박스
            full = q // _AGETSHOT_OUTBOX_CAPACITY
            rem = q % _AGETSHOT_OUTBOX_CAPACITY
            entries: list[tuple[int, str, str]] = []
            for _ in range(full):
                obox, _fit = _select_outbox('에이지샷 1호', _AGETSHOT_OUTBOX_CAPACITY)
                entries.append((_AGETSHOT_OUTBOX_CAPACITY, '에이지샷 1호', obox or '-'))
            if rem > 0:
                obox, _fit = _select_outbox('에이지샷 1호', rem)
                entries.append((rem, '에이지샷 1호', obox or '-'))
            entries.sort(key=lambda e: e[0])
        else:
            bq = max(int(it.box_qty or 1), 1)
            if q <= bq:
                comps = [(q, 1)]
            else:
                full = q // bq
                rem = q % bq
                if rem == 0:
                    comps = [(bq, full)]
                else:
                    comps = [(bq, full), (rem, 1)]
            box_qtys: list[int] = []
            for per_box, num_boxes in comps:
                box_qtys.extend([per_box] * num_boxes)
            box_qtys.sort()
            entries = [(qty, '-', '-') for qty in box_qtys]
        # 매칭 키 = 부착바코드 (단품/번들 모두 부착문서에 표기되는 값)
        key = it.coupang_barcode or it.own_wms_barcode or str(it.coupang_option_id)
        sku_to_boxes[key] = (it, entries)

    # ─── SKU 순서 결정 (부착문서 SKU 순서 우선) ─────
    ordered_keys: list[str] = []
    if sku_order:
        for sku in sku_order:
            if sku in sku_to_boxes and sku not in ordered_keys:
                ordered_keys.append(sku)
    for k in sku_to_boxes:
        if k not in ordered_keys:
            ordered_keys.append(k)

    # ─── 박스 NO 순차 부여 ─────
    box_rows: list[dict] = []
    box_no = 1
    for key in ordered_keys:
        it, entries = sku_to_boxes[key]
        prod_name = (it.wms_product_name or it.product_name or "").strip()
        for qty, inbox, outbox in entries:
            box_rows.append({
                "fc": fc_name,
                "option_id": it.coupang_option_id,
                "product_name": prod_name,
                "wms_barcode": it.own_wms_barcode or "",
                "attached_barcode": it.coupang_barcode or it.own_wms_barcode or "",
                "qty": qty,
                "expiry": it.expiry_date,
                "in_box": inbox,
                "out_box": outbox,
                "out_box_no": box_no,
            })
            box_no += 1
    return box_rows


# ============================================================================
# 1b) 택배 취합리스트 (단일 FC)
# ============================================================================
def build_parcel_consolidation_list(
    items: list[SecondaryItem],
    fc_name: str,
    work_date: date,
    company_short: str = "서현",
    sku_order: list[str] | None = None,
    brand: str | None = None,
) -> bytes:
    """택배 취합리스트 엑셀 생성 (단일 FC).

    구조 (sample 기반):
      - Row 1 (col H~J): 'FC' | 'SKU' | '총 수량'
      - Row 2: fc_name | sku_count | total_qty
      - Row 6: 'total' | sku_count | total_qty
      - Row 8 (col A): '■ 상품목록' / Row 8 (col L): '■ 번들작업표'
      - Row 9: 컬럼 헤더
      - Row 10+: 박스별 데이터 (좌) + 번들 작업표 (우)

    박스 NO 부여:
      - sku_order (부착문서 SKU 나열 순서) 따라 정렬
      - 같은 SKU 내 여러 박스: 수량 적은 것 먼저
      - 1, 2, 3, ... 순차 부여
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "상품리스트"

    # 스타일
    bold = Font(bold=True)
    center = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    yellow = PatternFill("solid", fgColor="FFFF00")  # 상단 요약 헤더 + 우측 헤더 그룹
    green = PatternFill("solid", fgColor="92D050")   # 좌측 헤더 그룹 (FC/옵션ID/상품명/바코드)
    even_box_fill = PatternFill("solid", fgColor="FBE2D5")  # 짝수 아웃박스NO 행 (옅은 빨강)

    # 박스 단위 분할 + 아웃박스NO — 출고요청서와 공유 (동일 박스 순서 보장)
    box_rows = parcel_box_rows(items, fc_name, sku_order=sku_order, brand=brand)

    # ─── 번들작업표 (번들 SKU 만, 각 1행, 총 수량) ─────
    # 번들 판정 = unit_qty >= 2. (이전 휴리스틱 'coupang_barcode != own_wms_barcode' 은
    # 단품인데 두 바코드가 다른 SKU 를 잘못 번들로 분류하는 문제 있어 제거.)
    bundle_rows: list[dict] = []
    for it in items:
        if (it.inbound_qty or 0) <= 0:
            continue
        is_bundle = bool(it.unit_qty and it.unit_qty >= 2)
        if is_bundle:
            bundle_rows.append({
                "wms_barcode": it.own_wms_barcode or "",
                "attached_barcode": it.coupang_barcode or "",
                "product_name": (it.wms_product_name or it.product_name or "").strip(),
                "qty": int(it.inbound_qty),
                "expiry": it.expiry_date,
            })

    # ===== Row 1 (col H~J): 요약 헤더 (yellow) =====
    for col, val in [(8, "FC"), (9, "SKU"), (10, "총 수량")]:
        c = ws.cell(1, col, val)
        c.font = bold
        c.alignment = center
        c.fill = yellow
    sku_count = len({r["option_id"] for r in box_rows})
    total_qty = sum(r["qty"] for r in box_rows)
    # Row 2: 데이터 (center)
    for col, val in [(8, fc_name), (9, sku_count), (10, total_qty)]:
        c = ws.cell(2, col, val)
        c.alignment = center
    # Row 6: total (bold center)
    for col, val in [(8, "total"), (9, sku_count), (10, total_qty)]:
        c = ws.cell(6, col, val)
        c.font = bold
        c.alignment = center

    # ===== Row 8: 섹션 마커 (bold left) =====
    ws.cell(8, 1, "■ 상품목록").font = bold
    ws.cell(8, 1).alignment = left_align
    ws.cell(8, 12, "■ 번들작업표").font = bold
    ws.cell(8, 12).alignment = left_align

    # ===== Row 9: 컬럼 헤더 — 좌측 1~5 green, 6~10 yellow, 우측 12~16 no fill =====
    main_headers = [
        "FC", "옵션ID", "상품명", "바코드(WMS)", "바코드(부착)",
        "수량", "소비기한", "인박스", "아웃박스", "아웃박스NO",
    ]
    for i, h in enumerate(main_headers, start=1):
        c = ws.cell(9, i, h)
        c.font = bold
        c.alignment = center
        c.fill = green if i <= 5 else yellow
    bundle_headers = ["바코드(WMS)", "바코드(부착)", "상품명", "수량", "소비기한"]
    for i, h in enumerate(bundle_headers, start=12):
        c = ws.cell(9, i, h)
        c.font = bold
        c.alignment = center
        c.fill = yellow

    # ===== Row 10+: 좌측 상품목록 — 짝수 아웃박스NO 행에 옅은 색상 =====
    for ri, r in enumerate(box_rows, start=10):
        is_even = (r["out_box_no"] % 2 == 0)
        row_fill = even_box_fill if is_even else None
        ws.cell(ri, 1, r["fc"])
        ws.cell(ri, 2, r["option_id"])
        ws.cell(ri, 3, r["product_name"])
        ws.cell(ri, 4, r["wms_barcode"])
        ws.cell(ri, 5, r["attached_barcode"])
        c_qty = ws.cell(ri, 6, r["qty"])
        c_qty.alignment = center
        if r["expiry"]:
            c_exp = ws.cell(ri, 7, r["expiry"])
            c_exp.number_format = "YYYY-MM-DD"
            c_exp.alignment = center
        ws.cell(ri, 8, r["in_box"]).alignment = center
        ws.cell(ri, 9, r["out_box"]).alignment = center
        ws.cell(ri, 10, r["out_box_no"]).alignment = center
        if row_fill:
            for col in range(1, 11):  # A~J
                ws.cell(ri, col).fill = row_fill

    # ===== Row 10+: 우측 번들작업표 (배경색 X) =====
    for ri, r in enumerate(bundle_rows, start=10):
        ws.cell(ri, 12, r["wms_barcode"])
        ws.cell(ri, 13, r["attached_barcode"])
        ws.cell(ri, 14, r["product_name"])
        ws.cell(ri, 15, r["qty"]).alignment = center
        if r["expiry"]:
            c_bexp = ws.cell(ri, 16, r["expiry"])
            c_bexp.number_format = "YYYY-MM-DD"
            c_bexp.alignment = center

    # 컬럼 폭 조정
    widths = {1: 12, 2: 14, 3: 40, 4: 18, 5: 18, 6: 8, 7: 14, 8: 8, 9: 10, 10: 12,
              11: 4, 12: 18, 13: 18, 14: 40, 15: 8, 16: 14}
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ============================================================================
# 2) 팔레트적재리스트
# ============================================================================
def build_pallet_loading_list(
    items: list[SecondaryItem],
    pallet_assignment: PalletAssignment,
    fc_name: str,
    arrival_date: date,
    milkrun_request_id: str | None = None,
    company_full: str = "㈜서현커머스",
    pallet_size: int = 19,
) -> bytes:
    """팔레트적재리스트 엑셀 — 레퍼런스 서식 100% 재현.

    레퍼런스: sample/4. 2차결과물/밀크런_물류부착문서2 (팔레트적재리스트)_동탄1_20260414.xlsx
    - 전체 폰트 14pt (제목만 22pt bold)
    - 헤더 NOT bold
    - 한 섹션 = 27행 (라벨~빈 데이터 슬롯 포함)
    - 병합: A:F + G:M (라벨/날짜), A:M (업체/요청), C:K (상품명 헤더)
    """
    from rocketgrowth.pallet_storage import assert_pa_within_pallet_size
    assert_pa_within_pallet_size(pallet_assignment, pallet_size)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet3"

    thin = Side(border_style="thin", color="000000")
    no_side = Side(border_style=None)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)        # A,B,L,M,N용
    border_c = Border(left=thin, right=no_side, top=thin, bottom=thin)   # C용 (오른쪽 없음)
    border_hz = Border(left=no_side, right=no_side, top=thin, bottom=thin)  # D~K용 (가로만)
    font14 = Font(size=14)
    font14b = Font(bold=True, size=14)
    font22b = Font(bold=True, size=22)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_a = Alignment(horizontal="left", vertical="center", wrap_text=False)

    # ===== 컬럼 너비 (레퍼런스 동일) =====
    ws.column_dimensions["A"].width = 7.5
    ws.column_dimensions["B"].width = 18.375
    ws.column_dimensions["C"].width = 9.5
    # D~K: default (openpyxl default ~8.43)
    ws.column_dimensions["L"].width = 11.25
    # M: default
    ws.column_dimensions["N"].width = 19.5

    # ===== 확대/축소 비율 70% =====
    ws.sheet_view.zoomScale = 70

    # ===== R1: 제목 (A1:M2 병합, 22pt bold center) =====
    ws.merge_cells("A1:M2")
    title_cell = ws.cell(row=1, column=1, value="쿠팡 파렛트 적재리스트(필수작성)")
    title_cell.font = font22b
    title_cell.alignment = center
    ws.row_dimensions[1].height = 16.5
    ws.row_dimensions[2].height = 16.5

    item_by_opt = {it.coupang_option_id: it for it in items}
    total_pallets = pallet_assignment.pallet_count

    SECTION_HEIGHT = 27
    SECTION_START = 4
    MAX_DATA_ROWS = 17  # R(start+8+1) ~ R(start+8+17) = 빈 슬롯 포함

    for p_idx, pallet in enumerate(pallet_assignment.pallets, start=1):
        s = SECTION_START + (p_idx - 1) * SECTION_HEIGHT  # 섹션 시작 행
        boxes_in_pallet = sum(e.boxes for e in pallet)

        # --- 행 높이 (레퍼런스 동일) ---
        ws.row_dimensions[s - 1].height = 11.25 if s > 4 else 11.25  # gap
        ws.row_dimensions[s].height = 20.25      # 라벨
        ws.row_dimensions[s + 1].height = 11.25  # gap
        ws.row_dimensions[s + 2].height = 20.25  # 도착일
        ws.row_dimensions[s + 3].height = 11.25  # gap
        ws.row_dimensions[s + 4].height = 20.25  # 업체명
        ws.row_dimensions[s + 5].height = 11.25  # gap
        ws.row_dimensions[s + 6].height = 39.95  # 요청ID
        ws.row_dimensions[s + 7].height = 11.25  # gap
        ws.row_dimensions[s + 8].height = 44.25  # 헤더

        # --- 라벨 + 박스수량 (병합 A:F, G:M) ---
        ws.merge_cells(start_row=s, end_row=s, start_column=1, end_column=6)
        ws.merge_cells(start_row=s, end_row=s, start_column=7, end_column=13)
        ws.cell(row=s, column=1, value=f"{total_pallets}-{p_idx}").font = font14b
        ws.cell(row=s, column=1).alignment = left_a
        ws.cell(
            row=s, column=7,
            value=f" /      박스수량.   (      {boxes_in_pallet}   BOX)",
        ).font = font14b
        ws.cell(row=s, column=7).alignment = left_a

        # --- 도착일 + 납품센터 (병합) ---
        ws.merge_cells(start_row=s + 2, end_row=s + 2, start_column=1, end_column=6)
        ws.merge_cells(start_row=s + 2, end_row=s + 2, start_column=7, end_column=13)
        ws.cell(
            row=s + 2, column=1,
            value=f"물류센터 도착 예정일자.  ( {arrival_date.month:02d}월 {arrival_date.day:02d}일 )",
        ).font = font14b
        ws.cell(row=s + 2, column=1).alignment = left_a
        ws.cell(row=s + 2, column=7, value=f"납품센터명.  ( {fc_name} 센터 )").font = font14b
        ws.cell(row=s + 2, column=7).alignment = left_a

        # --- 업체명 (A:M 병합) ---
        ws.merge_cells(start_row=s + 4, end_row=s + 4, start_column=1, end_column=13)
        ws.cell(row=s + 4, column=1, value=f"업체명.  ( {company_full} )").font = font14b
        ws.cell(row=s + 4, column=1).alignment = left_a

        # --- 요청ID (A:M 병합) ---
        ws.merge_cells(start_row=s + 6, end_row=s + 6, start_column=1, end_column=13)
        if milkrun_request_id:
            ws.cell(row=s + 6, column=1, value=f"요청ID ({milkrun_request_id})").font = font14b
        ws.cell(row=s + 6, column=1).alignment = left_a

        # --- 헤더 (NOT bold, 14pt, center, border) ---
        hr = s + 8
        # C:K 병합 (상품명 헤더)
        ws.merge_cells(start_row=hr, end_row=hr, start_column=3, end_column=11)
        hdr_data = [
            (1, "NO"),
            (2, "거래명세서의\n상품번호"),
            (3, "물류 입고용 상품명 + 옵션명"),
            (12, "BOX수량"),
            (13, "수량"),
            (14, "소비기한/\n제조일자"),
        ]
        for col, label in hdr_data:
            c = ws.cell(row=hr, column=col, value=label)
            c.font = font14  # NOT bold (레퍼런스 동일)
            c.alignment = center
            c.border = border_c if col == 3 else border
        # 병합 안 된 헤더 셀(D~K): 가로만
        for col in range(4, 12):
            ws.cell(row=hr, column=col).border = border_hz

        # --- 데이터 행 (14pt, not bold, 행높이 34.5) ---
        for slot_idx in range(MAX_DATA_ROWS):
            dr = hr + 1 + slot_idx
            ws.row_dimensions[dr].height = 34.5

            if slot_idx < len(pallet):
                entry = pallet[slot_idx]
                it = item_by_opt.get(entry.key)
                if it:
                    qty = entry.boxes * it.box_qty
                    expiry_str = (
                        f"{it.expiry_date.strftime('%Y-%m-%d')}\n{it.manufacture_date.strftime('%Y-%m-%d')}"
                        if it.expiry_date and it.manufacture_date
                        else ""
                    )
                    name = ", ".join(filter(None, [it.product_name, it.option_name])).strip()

                    ws.cell(row=dr, column=1, value=slot_idx + 1).font = font14
                    ws.cell(row=dr, column=1).alignment = center
                    ws.cell(row=dr, column=2, value=str(it.sku_id) if it.sku_id else "").font = font14
                    ws.cell(row=dr, column=2).alignment = center
                    ws.cell(row=dr, column=3, value=name).font = font14
                    ws.cell(row=dr, column=3).alignment = left_a
                    ws.cell(row=dr, column=12, value=entry.boxes).font = font14
                    ws.cell(row=dr, column=12).alignment = center
                    ws.cell(row=dr, column=13, value=qty).font = font14
                    ws.cell(row=dr, column=13).alignment = center
                    ws.cell(row=dr, column=14, value=expiry_str).font = font14
                    ws.cell(row=dr, column=14).alignment = center

            # 테두리: A,B,L,M,N = 전체 / C = 오른쪽 없음 / D~K = 가로만
            for col in [1, 2, 12, 13, 14]:
                ws.cell(row=dr, column=col).border = border
            ws.cell(row=dr, column=3).border = border_c
            for col in range(4, 12):
                ws.cell(row=dr, column=col).border = border_hz

    buf = BytesIO()
    wb.save(buf)
    wb.close()
    buf.seek(0)
    return buf.getvalue()


# ============================================================================
# 3) 재고이동건 (월별 누적 파일에 시트 추가)
# ============================================================================
def update_inventory_movement(
    existing_xlsx_bytes: bytes,
    items: list[SecondaryItem],
    work_date: date,
    fc_name: str,
    company_short: str = "서현",
    ship_label: str = "밀크런",
) -> bytes:
    """재고이동건: 숨겨진 'form' 시트를 복사 → 시트명 변경 → 입고수량 채움 → 불필요 행 삭제.

    form 시트 구조 (수식 포함):
        A: 바코드     B: 상품명     C: 출고수량(=SUMIFS 수식)
        D: 입고수량    E: #(unit_qty)  F: #(=D*E)  G: #(부모상품명)
    - 단품: C = SUMIFS($F:$F,$G:$G,B) → 자식 번들의 F합을 자동 집계
    - 번들: D = 우리가 채울 값, F = D*E (수식)

    절차:
      1. 'form' 시트 복사
      2. 시트명: MMDD(서현, {ship_label}, FC) — ship_label = 밀크런|택배 (출고유형)
      3. 번들 상품의 D열에 입고수량 채움 (바코드 매칭)
      4. 관련 없는 행 삭제 (입고도 출고도 없을 행)
      5. A~G 필터 적용
    """
    wb = openpyxl.load_workbook(BytesIO(existing_xlsx_bytes))
    sheet_name = f"{work_date.month:02d}{work_date.day:02d}({company_short}, {ship_label}, {fc_name})"

    # 동일명 시트 제거
    if sheet_name in wb.sheetnames:
        del wb[sheet_name]

    # form 시트 복사
    if "form" not in wb.sheetnames:
        raise ValueError("재고이동건 파일에 'form' 시트가 없습니다. form 시트를 만들어주세요.")
    form_ws = wb["form"]
    ws = wb.copy_worksheet(form_ws)
    ws.title = sheet_name
    ws.sheet_state = "visible"

    # 시트 순서: 맨 앞으로 이동 + 활성 시트로 설정
    wb.move_sheet(ws, offset=-(len(wb.sheetnames) - 1))
    wb.active = wb.sheetnames.index(ws.title)
    for other_ws in wb.worksheets:
        for sv in other_ws.views.sheetView:
            sv.tabSelected = other_ws.title == ws.title

    # 번들 입고수량 매핑
    # 필터 기준 = inbound_qty > 0. (이전 'boxes > 0' 은 qty<box_qty 인 번들 — 예: qty=5,
    # box_qty=50 — 을 boxes=0 이라 누락시킴.)
    bundle_qty_by_bc: dict[str, int] = {}
    for it in items:
        if (it.inbound_qty or 0) <= 0:
            continue
        if it.unit_qty and it.unit_qty >= 2 and it.own_wms_barcode:
            bundle_qty_by_bc[str(it.own_wms_barcode)] = it.inbound_qty

    # 관련 바코드 셋 — 필터 결과와 동일하게 행 숨기기용
    # C>0 이 될 바코드 = 번들의 부모 바코드 (SUMIFS가 >0 반환)
    # D에 값이 있는 바코드 = 번들 바코드
    relevant_barcodes: set[str] = set(bundle_qty_by_bc.keys())  # 번들 자신
    for it in items:
        if (it.inbound_qty or 0) <= 0:
            continue
        if it.unit_qty and it.unit_qty >= 2 and it.parent_wms_barcode:
            relevant_barcodes.add(str(it.parent_wms_barcode))  # 번들의 부모

    # D열에 번들 입고수량 채움 + 비관련 행 숨기기 (필터 결과 재현)
    # C열은 수식 전용 — 건드리지 않음
    for r in range(2, ws.max_row + 1):
        barcode_val = ws.cell(row=r, column=1).value
        if barcode_val is None:
            ws.row_dimensions[r].hidden = True
            continue
        bc_str = str(barcode_val).strip()
        if bc_str in bundle_qty_by_bc:
            ws.cell(row=r, column=4, value=bundle_qty_by_bc[bc_str])
        # 관련 없는 행 숨김 (필터 해제하면 보임)
        if bc_str not in relevant_barcodes:
            ws.row_dimensions[r].hidden = True

    # A~G 자동 필터 + 조건
    from openpyxl.worksheet.filters import FilterColumn, CustomFilter, CustomFilters

    last_row = ws.max_row
    ws.auto_filter.ref = f"A1:G{last_row}"

    # C열(colId=2): "#"과 1이상만 노출
    ws.auto_filter.filterColumn.append(
        FilterColumn(
            colId=2,
            customFilters=CustomFilters(
                _and=True,
                customFilter=[
                    CustomFilter(operator="notEqual", val="0"),
                    CustomFilter(operator="notEqual", val="-"),
                ],
            ),
        )
    )
    # D열(colId=3): 빈 값 제외
    ws.auto_filter.filterColumn.append(
        FilterColumn(
            colId=3,
            customFilters=CustomFilters(
                customFilter=[CustomFilter(operator="notEqual", val="")]
            ),
        )
    )

    buf = BytesIO()
    wb.save(buf)
    wb.close()
    buf.seek(0)
    return buf.getvalue()


# ============================================================================
# 4) 로켓그로스(서현커머스) 발주서양식
# ============================================================================
# 발주서양식은 이지어드민 재고차감용 가상 발주 — 실제 배송 안 함. 배송지 정보는
# FC 와 무관하게 고정값 사용 (수령인 이름 템플릿만 FC 별로 다름).
RECEIVER_NAME_FMT = "[밀크런]로켓그로스_{fc}"
RECEIVER_PHONE = "010-1234-1234"
RECEIVER_ADDRESS = "충남 아산시 염치읍 서원리 72-16 2층 다원로지스틱스 아산센터"


# ---------------------------------------------------------------------------
# openpyxl 3.x 는 문자열을 inlineStr 로 저장. 이지어드민 파서는 sharedStrings
# 만 인식하므로 생성 xlsx 를 후처리해서 inlineStr → sharedStrings 로 변환.
# ---------------------------------------------------------------------------
_INLINE_STR_RE = re.compile(
    r'<c\s+([^>]*?)t="inlineStr"([^>]*)>\s*<is>\s*<t(?:\s[^>]*)?>(.*?)</t>\s*</is>\s*</c>',
    re.DOTALL,
)


def _convert_inline_to_shared_strings(xlsx_bytes: bytes) -> bytes:
    """openpyxl 이 inlineStr 로 저장한 xlsx 를 sharedStrings 포맷으로 변환."""
    with zipfile.ZipFile(BytesIO(xlsx_bytes)) as zin:
        files = {name: zin.read(name) for name in zin.namelist()}

    # sharedStrings 가 이미 있으면 그대로 반환 (다른 경로 xlsx 호환)
    if "xl/sharedStrings.xml" in files and b"inlineStr" not in files.get(
        "xl/worksheets/sheet1.xml", b""
    ):
        return xlsx_bytes

    # 워크시트 파일별로 inlineStr 을 sharedStrings 로 치환
    shared: dict[str, int] = {}

    def _register(text: str) -> int:
        if text not in shared:
            shared[text] = len(shared)
        return shared[text]

    def _replace_cell(m: re.Match) -> str:
        pre_attrs = m.group(1) or ""
        post_attrs = m.group(2) or ""
        raw = m.group(3) or ""
        # <t> 내부 텍스트 unescape — 이미 XML 이스케이프된 상태
        text = (
            raw.replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&quot;", '"')
            .replace("&apos;", "'")
            .replace("&amp;", "&")
        )
        idx = _register(text)
        attrs = (pre_attrs + post_attrs).strip()
        return f'<c {attrs} t="s"><v>{idx}</v></c>' if attrs else f'<c t="s"><v>{idx}</v></c>'

    for name in list(files.keys()):
        if name.startswith("xl/worksheets/") and name.endswith(".xml"):
            text = files[name].decode("utf-8")
            new_text = _INLINE_STR_RE.sub(_replace_cell, text)
            files[name] = new_text.encode("utf-8")

    if not shared:
        return xlsx_bytes

    # sharedStrings.xml 생성 (성공 샘플 포맷에 맞춤 — xml:space 속성 불필요)
    items_xml = "".join(
        f"<si><t>{_xml_escape(s)}</t></si>" for s, _ in sorted(shared.items(), key=lambda x: x[1])
    )
    total = len(shared)
    files["xl/sharedStrings.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{total}" uniqueCount="{total}">{items_xml}</sst>'
    ).encode("utf-8")

    # [Content_Types].xml 에 sharedStrings override 추가
    ct_name = "[Content_Types].xml"
    ct = files[ct_name].decode("utf-8")
    if "sharedStrings.xml" not in ct:
        override = (
            '<Override PartName="/xl/sharedStrings.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        )
        ct = ct.replace("</Types>", f"{override}</Types>")
        files[ct_name] = ct.encode("utf-8")

    # workbook.xml.rels 에 sharedStrings relationship 추가
    rels_name = "xl/_rels/workbook.xml.rels"
    rels = files[rels_name].decode("utf-8")
    if "sharedStrings.xml" not in rels:
        # 기존 Relationship Id 중 최대값 찾아 +1
        ids = re.findall(r'Id="rId(\d+)"', rels)
        next_id = max([int(x) for x in ids], default=0) + 1
        new_rel = (
            f'<Relationship Id="rId{next_id}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
            'Target="sharedStrings.xml"/>'
        )
        rels = rels.replace("</Relationships>", f"{new_rel}</Relationships>")
        files[rels_name] = rels.encode("utf-8")

    # 재압축
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in files.items():
            zout.writestr(name, data)
    buf.seek(0)
    return buf.getvalue()


def order_form_sequence(
    items: list[SecondaryItem],
    pallet_assignment: PalletAssignment,
) -> list[SecondaryItem]:
    """취합리스트와 동일한 순서로 SKU 1회씩 배열 (팔레트 순회 기준 첫 등장 순서)."""
    item_by_opt = {it.coupang_option_id: it for it in items}
    seen: set[int] = set()
    ordered: list[SecondaryItem] = []
    for pallet in pallet_assignment.pallets:
        for entry in pallet:
            if entry.key in seen:
                continue
            it = item_by_opt.get(entry.key)
            if it and it.inbound_qty > 0:
                seen.add(entry.key)
                ordered.append(it)
    return ordered


def build_order_form(
    items: list[SecondaryItem],
    fc_name: str,
    order_number_base: str,
    pallet_assignment: PalletAssignment | None = None,
) -> bytes:
    """로켓그로스(서현커머스) 발주서양식 생성.

    컬럼: 순서, 주문번호, 상품명, 수량, 수령인, 연락처, 주소, 비고
    주문번호 = f"{요청ID}_{seq}"
    행 순서 = 취합리스트와 동일 (팔레트 순회 기준 SKU 첫 등장 순서)

    xlsxwriter 사용 — Excel-native 포맷 출력. openpyxl 기본 출력은 workbook.xml
    의 XML 선언 누락 등으로 이지어드민 파서가 거부하는 경우 있음.
    """
    import xlsxwriter  # noqa: WPS433

    receiver = RECEIVER_NAME_FMT.format(fc=fc_name)
    phone = RECEIVER_PHONE
    address = RECEIVER_ADDRESS

    ordered = (
        order_form_sequence(items, pallet_assignment)
        if pallet_assignment else [it for it in items if it.inbound_qty > 0]
    )

    buf = BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws = wb.add_worksheet("Sheet1")

    headers = ["순서", "주문번호", "상품명", "수량", "수령인", "연락처", "주소", "비고"]
    for c, h in enumerate(headers):
        ws.write_string(0, c, h)

    for seq, it in enumerate(ordered, start=1):
        r = seq  # 0-indexed row in xlsxwriter; header is row 0
        # 상품명: 취합리스트와 동일 — WMS 제품명 우선, 없으면 쿠팡 product_name
        name = it.wms_product_name or it.product_name or ""
        ws.write_number(r, 0, seq)
        ws.write_string(r, 1, f"{order_number_base}_{seq}" if order_number_base else str(seq))
        ws.write_string(r, 2, name)
        ws.write_number(r, 3, int(it.inbound_qty))
        ws.write_string(r, 4, receiver)
        ws.write_string(r, 5, phone)
        ws.write_string(r, 6, address)

    wb.close()
    buf.seek(0)
    return buf.getvalue()


# ============================================================================
# 4b) 택배용 이지어드민 발주서 (박스 단위)
# ============================================================================
def _parcel_box_assignments(
    items: list[SecondaryItem],
    sku_order: list[str] | None = None,
) -> list[tuple[SecondaryItem, int, int]]:
    """택배 박스 분할 + NO 부여. (item, qty_in_box, box_no) 리스트 반환.

    build_parcel_consolidation_list 와 동일한 알고리즘.
    """
    sku_to_boxes: dict[str, tuple[SecondaryItem, list[int]]] = {}
    for it in items:
        if (it.inbound_qty or 0) <= 0:
            continue
        bq = max(int(it.box_qty or 1), 1)
        q = int(it.inbound_qty)
        if q <= bq:
            comps = [(q, 1)]
        else:
            full = q // bq
            rem = q % bq
            if rem == 0:
                comps = [(bq, full)]
            else:
                comps = [(bq, full), (rem, 1)]
        boxes_qty: list[int] = []
        for per_box, num_boxes in comps:
            boxes_qty.extend([per_box] * num_boxes)
        boxes_qty.sort()  # 같은 SKU 내 수량 적은 것 먼저
        key = it.coupang_barcode or it.own_wms_barcode or str(it.coupang_option_id)
        sku_to_boxes[key] = (it, boxes_qty)

    ordered_keys: list[str] = []
    if sku_order:
        for sku in sku_order:
            if sku in sku_to_boxes and sku not in ordered_keys:
                ordered_keys.append(sku)
    for k in sku_to_boxes:
        if k not in ordered_keys:
            ordered_keys.append(k)

    rows: list[tuple[SecondaryItem, int, int]] = []
    box_no = 1
    for key in ordered_keys:
        it, boxes_qty = sku_to_boxes[key]
        for qty in boxes_qty:
            rows.append((it, qty, box_no))
            box_no += 1
    return rows


def build_parcel_eza_order_form(
    items: list[SecondaryItem],
    fc_name: str,
    fc_address: str,
    fc_phone: str,
    itr_id: str,
    sku_order: list[str] | None = None,
) -> bytes:
    """택배 입고 시 이지어드민 발주서 생성 (박스 단위).

    각 박스 = 1행. 컬럼: 순서/주문번호/상품명/수량/수령인/연락처/주소/비고
    - 주문번호 = '{itr_id}_{box_no}'
    - 수령인 = '[택배]로켓그로스_{fc_name}_{box_no}'  (수령인 같으면 합포장 시스템)
    - 연락처/주소 = CoupangFcInfo 의 phone/address
    - 박스 NO 순서 = 부착문서 SKU 순서 + 같은 SKU 내 수량 적은 것 먼저
    """
    import xlsxwriter  # noqa: WPS433

    box_rows = _parcel_box_assignments(items, sku_order=sku_order)

    buf = BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws = wb.add_worksheet("Sheet1")

    headers = ["순서", "주문번호", "상품명", "수량", "수령인", "연락처", "주소", "비고"]
    for c, h in enumerate(headers):
        ws.write_string(0, c, h)

    for seq, (it, qty, box_no) in enumerate(box_rows, start=1):
        name = it.wms_product_name or it.product_name or ""
        ws.write_number(seq, 0, seq)
        ws.write_string(seq, 1, f"{itr_id}_{box_no}" if itr_id else f"_{box_no}")
        ws.write_string(seq, 2, name)
        ws.write_number(seq, 3, qty)
        ws.write_string(seq, 4, f"[택배]로켓그로스_{fc_name}_{box_no}")
        ws.write_string(seq, 5, fc_phone)
        ws.write_string(seq, 6, fc_address)
        # 비고: 빈값

    wb.close()
    buf.seek(0)
    return buf.getvalue()


# ============================================================================
# 4c) 택배용 다원 출고요청서 (캐처스 — 박스 단위, 19컬럼)
# ============================================================================
# 캐처스는 EZA↔다원 자동연동이 없어 다원에 직접 출고요청서를 보낸다.
# (네뉴는 build_parcel_eza_order_form 으로 이지어드민에 올림 → 다원 자동전달.)
_PARCEL_REQ_MALL_CODE = "000000000001"
_PARCEL_REQ_ITR_NO = "[택배] 캐처스-로켓그로스"
_PARCEL_REQ_SENDER_NAME = "캐처스물류"
_PARCEL_REQ_SENDER_PHONE = "01074923214"
_PARCEL_REQ_HEADERS = [
    "몰명(또는 몰코드)", "출하의뢰번호", "출하의뢰항번", "고객주문번호",
    "상품명", "제품코드", "주문수량", "주문자명",
    "주문자연락처1", "주문자연락처2", "수취인명", "수취인연락처1",
    "수취인연락처2", "수취인우편번호", "수취인주소1", "주소2",
    "배송메시지", "송장번호", "택배사명",
]


def prev_business_day(arrival: date) -> date:
    """입고일 기준 직전 영업일 (= 출고일). 주말 + 한국 공휴일·대체공휴일 스킵.

    holidays.SouthKorea() 는 조회 시 해당 연도를 자동 확장하므로 연도 경계도
    안전. 예) 입고 2026-05-11(月) → D-1 일요일 → 토 → 금 2026-05-08.
    """
    import holidays as _holidays
    kr = _holidays.SouthKorea()
    cur = arrival - timedelta(days=1)
    while cur.weekday() >= 5 or cur in kr:
        cur -= timedelta(days=1)
    return cur


def build_parcel_outbound_request(
    items: list[SecondaryItem],
    fc_name: str,
    fc_phone: str,
    fc_postal: str,
    fc_address: str,
    arrival_date: date,
    sku_order: list[str] | None = None,
    brand: str | None = None,
) -> bytes:
    """캐처스 택배 입고 시 다원 출고요청서 생성 (박스 단위, 다원 발주서 19컬럼).

    - 박스 분할/순서는 취합리스트와 동일 (parcel_box_rows 공유) — 박스NO 일치.
    - 출하의뢰항번/고객주문번호 = '{출고일 yymmdd}-{박스NO}'
      (출고일 = 입고일 직전 영업일).
    - 수취인 = FC, 주문자 = 캐처스물류(고정).
    - 단일 시트 'Sheet1' 만 생성 (전달양식 등 보조 시트는 다원 매핑용 — 제외).
    """
    box_rows = parcel_box_rows(items, fc_name, sku_order=sku_order, brand=brand)

    ship_yymmdd = prev_business_day(arrival_date).strftime("%y%m%d")

    _postal = (fc_postal or "").strip()
    postal_val: int | str = int(_postal) if _postal.isdigit() else _postal

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"

    for c, h in enumerate(_PARCEL_REQ_HEADERS, start=1):
        ws.cell(1, c, h)

    for ri, r in enumerate(box_rows, start=2):
        bn = r["out_box_no"]
        order_no = f"{ship_yymmdd}-{bn}"
        ws.cell(ri, 1, _PARCEL_REQ_MALL_CODE)
        ws.cell(ri, 2, _PARCEL_REQ_ITR_NO)
        ws.cell(ri, 3, order_no)
        ws.cell(ri, 4, order_no)
        ws.cell(ri, 5, r["product_name"])
        ws.cell(ri, 6, r["wms_barcode"])
        ws.cell(ri, 7, int(r["qty"]))
        ws.cell(ri, 8, _PARCEL_REQ_SENDER_NAME)
        ws.cell(ri, 9, _PARCEL_REQ_SENDER_PHONE)
        ws.cell(ri, 10, _PARCEL_REQ_SENDER_PHONE)
        ws.cell(ri, 11, f"{fc_name}-쿠팡물류_{bn}")
        ws.cell(ri, 12, fc_phone)
        ws.cell(ri, 13, fc_phone)
        ws.cell(ri, 14, postal_val)
        ws.cell(ri, 15, fc_address)
        ws.cell(ri, 16, fc_address)
        # 17 배송메시지 / 18 송장번호 / 19 택배사명 = 빈값

    widths = {1: 17, 2: 23, 3: 18, 4: 20, 5: 28, 6: 15, 7: 9, 8: 11,
              9: 13, 10: 13, 11: 18, 12: 14, 13: 14, 14: 14, 15: 36, 16: 36}
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ============================================================================
# 4d) 밀크런용 다원 출고요청서 (캐처스 — SKU 단위, 19컬럼)
# ============================================================================
# 도착지는 FC 가 아니라 다원 아산센터 고정(밀크런은 다원→쿠팡 픽업 흐름).
_MILKRUN_REQ_MALL_CODE = "000000000001"
_MILKRUN_REQ_ITR_NO = "[밀크런] 캐처스-로켓그로스"
_MILKRUN_REQ_SENDER_NAME = "캐처스물류"
_MILKRUN_REQ_SENDER_PHONE = "01074923214"
_MILKRUN_REQ_RECEIVER_PHONE = "010-1234-1234"  # 사용자 확정 — 다원 시스템 접수용 더미
_MILKRUN_REQ_RECEIVER_POSTAL = 31442
_MILKRUN_REQ_RECEIVER_ADDRESS = (
    "충남 아산시 염치읍 서원리 72-16 2층 다원로지스틱스 아산센터"
)


def build_milkrun_outbound_request(
    items: list[SecondaryItem],
    fc_name: str,
    arrival_date: date,
) -> bytes:
    """캐처스 밀크런 출고요청서 (단일 발주서 시트, 19컬럼).

    - SKU 단위 1행 (`inbound_qty > 0` 만 포함). 박스 단위 아님.
    - 출고일 = **입고일(arrival_date) 그대로** (사용자 확정 — 영업일 D-N 룰 아님).
    - C 출하의뢰항번 = D 고객주문번호 = '{입고일yymmdd}-{순번}' (1..N).
    - K 수취인명 = '[밀크런]로켓그로스_{fc}'.
    - O/P 수취인주소 = 다원 아산센터 고정 (밀크런 다원 픽업 흐름).
    - L/M 수취인연락처 = '010-1234-1234' 고정 (다원 접수 더미).
    """
    sku_rows = [it for it in items if (it.inbound_qty or 0) > 0]
    ship_yymmdd = arrival_date.strftime("%y%m%d")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "발주서"

    # 헤더 (parcel 과 동일 19컬럼 사용)
    for c, h in enumerate(_PARCEL_REQ_HEADERS, start=1):
        ws.cell(1, c, h)

    for idx, it in enumerate(sku_rows, start=1):
        order_no = f"{ship_yymmdd}-{idx}"
        prod_name = (it.wms_product_name or it.product_name or "").strip()
        ws.cell(idx + 1, 1, _MILKRUN_REQ_MALL_CODE)
        ws.cell(idx + 1, 2, _MILKRUN_REQ_ITR_NO)
        ws.cell(idx + 1, 3, order_no)
        ws.cell(idx + 1, 4, order_no)
        ws.cell(idx + 1, 5, prod_name)
        ws.cell(idx + 1, 6, it.own_wms_barcode or "")
        ws.cell(idx + 1, 7, int(it.inbound_qty))
        ws.cell(idx + 1, 8, _MILKRUN_REQ_SENDER_NAME)
        ws.cell(idx + 1, 9, _MILKRUN_REQ_SENDER_PHONE)
        ws.cell(idx + 1, 10, _MILKRUN_REQ_SENDER_PHONE)
        ws.cell(idx + 1, 11, f"[밀크런]로켓그로스_{fc_name}")
        ws.cell(idx + 1, 12, _MILKRUN_REQ_RECEIVER_PHONE)
        ws.cell(idx + 1, 13, _MILKRUN_REQ_RECEIVER_PHONE)
        ws.cell(idx + 1, 14, _MILKRUN_REQ_RECEIVER_POSTAL)
        ws.cell(idx + 1, 15, _MILKRUN_REQ_RECEIVER_ADDRESS)
        ws.cell(idx + 1, 16, _MILKRUN_REQ_RECEIVER_ADDRESS)
        # 17 배송메시지 / 18 송장번호 / 19 택배사명 = 빈값

    widths = {1: 17, 2: 25, 3: 12, 4: 12, 5: 32, 6: 15, 7: 9, 8: 11,
              9: 13, 10: 13, 11: 25, 12: 14, 13: 14, 14: 14, 15: 48, 16: 48}
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ============================================================================
# 5) 재고차감 — 확장주문검색 파싱 / 검수 / 3차결과물 생성
# ============================================================================
@dataclass
class OrderSearchRow:
    order_no: str
    mgmt_no: str
    product_name: str
    barcode: str | None
    qty: int


def _normalize_cell_str(value) -> str:
    """xlrd 셀 → 문자열. 숫자(float) 셀은 int 변환 ('796902.0'→'796902').
    텍스트 셀은 strip 후 그대로 (Python float() 가 underscore 를 천단위 구분자로
    해석하지 않도록 string 변환 시 float 시도 금지 — 예: '131128510_1')."""
    if value in ('', None):
        return ''
    if isinstance(value, (int, float)):
        try:
            return str(int(value))
        except (ValueError, TypeError):
            return str(value)
    return str(value).strip()


def parse_order_search_file(content: bytes) -> list[OrderSearchRow]:
    """확장주문검색_*.xls 파싱 (header-based lookup).

    컬럼 매핑 (alias 폴백):
      mgmt_no (관리번호) ← '관리번호' (legacy) / '고객주문번호' (신 양식)
      order_no (주문번호) ← '주문번호' (legacy) / '출하의뢰항번' (신 양식)
      product_name ← '판매상품명' / '판매처 상품명' / '상품명'
      barcode ← '바코드'
      qty ← '상품수량' / '주문수량'
    """
    import xlrd
    wb = xlrd.open_workbook(file_contents=content)
    ws = wb.sheet_by_index(0)
    if ws.nrows < 2:
        return []
    headers = [str(ws.cell_value(0, c)).strip() for c in range(ws.ncols)]

    def find_idx(*names):
        for n in names:
            if n in headers:
                return headers.index(n)
        return None

    mgmt_i = find_idx('관리번호', '고객주문번호')
    order_i = find_idx('주문번호', '출하의뢰항번')
    pname_i = find_idx('판매상품명', '판매처 상품명', '상품명')
    bc_i = find_idx('바코드')
    qty_i = find_idx('상품수량', '주문수량')

    rows: list[OrderSearchRow] = []
    for r in range(1, ws.nrows):
        mgmt = _normalize_cell_str(ws.cell_value(r, mgmt_i)) if mgmt_i is not None else ""
        order_no = _normalize_cell_str(ws.cell_value(r, order_i)) if order_i is not None else ""
        pname = _normalize_cell_str(ws.cell_value(r, pname_i)) if pname_i is not None else ""
        bc = _normalize_cell_str(ws.cell_value(r, bc_i)) if bc_i is not None else ""
        try:
            qty = int(float(ws.cell_value(r, qty_i))) if qty_i is not None and ws.cell_value(r, qty_i) != "" else 0
        except (ValueError, TypeError):
            qty = 0
        if not order_no and not mgmt:
            continue
        rows.append(OrderSearchRow(
            order_no=order_no, mgmt_no=mgmt, product_name=pname,
            barcode=bc or None, qty=qty,
        ))
    return rows


@dataclass
class StockDeductionCheck:
    status: str
    issues: list[str] = field(default_factory=list)
    matched_pairs: list[dict] = field(default_factory=list)


def validate_order_search(
    order_rows: list[OrderSearchRow],
    items: list[SecondaryItem],
    order_number_base: str,
    pallet_assignment: PalletAssignment | None = None,
    invoice_qty_by_sku: dict[str, int] | None = None,
) -> StockDeductionCheck:
    """확장주문검색 파일을 쿠팡 결과(거래명세서) 또는 발주확정 데이터와 비교 검수.

    우선순위:
      1) invoice_qty_by_sku (쿠팡 거래명세서 상품번호→확정수량) 제공 시 → 쿠팡 결과 기준
      2) 없으면 items 의 inbound_qty (발주확정 계획 기준)
    """
    issues: list[str] = []
    matched: list[dict] = []
    order_items = (
        order_form_sequence(items, pallet_assignment)
        if pallet_assignment else [it for it in items if it.inbound_qty > 0]
    )
    if len(order_rows) != len(order_items):
        issues.append(f"행수 불일치: 업로드 {len(order_rows)}건 / 기준 {len(order_items)}건")
    by_order_no = {r.order_no: r for r in order_rows}

    basis_label = "쿠팡결과" if invoice_qty_by_sku else "발주확정"

    for seq, it in enumerate(order_items, start=1):
        expected = f"{order_number_base}_{seq}" if order_number_base else str(seq)
        # 기준 수량 결정
        if invoice_qty_by_sku is not None:
            key = str(it.sku_id) if it.sku_id else None
            basis_qty = invoice_qty_by_sku.get(key) if key else None
            if basis_qty is None:
                issues.append(f"쿠팡결과 매칭 실패 (sku_id={key}): {it.product_name}")
                basis_qty = int(it.inbound_qty)
        else:
            basis_qty = int(it.inbound_qty)

        r = by_order_no.get(expected)
        if r is None:
            issues.append(f"주문번호 누락: {expected} ({it.product_name})")
            continue
        if int(r.qty) != int(basis_qty):
            issues.append(f"수량 불일치 {expected}: 업로드 {r.qty} / {basis_label} {basis_qty}")
        matched.append({
            "순서": seq, "주문번호": expected, "관리번호": r.mgmt_no,
            "상품명": it.product_name,
            f"{basis_label}수량": basis_qty, "업로드수량": r.qty,
        })
    return StockDeductionCheck(
        status="ok" if not issues else "fail",
        issues=issues, matched_pairs=matched,
    )


def _invoice_no(mgmt_no: str) -> str:
    """관리번호 → 송장번호: 관리번호 뒤에 '000000' 부착."""
    return f"{mgmt_no}000000"


def build_shipping_bulk_form(order_rows: list[OrderSearchRow]) -> bytes:
    """배송일괄처리양식 — 1컬럼 (송장번호). xlsxwriter 사용 (이지어드민 호환)."""
    import xlsxwriter  # noqa: WPS433

    buf = BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws = wb.add_worksheet("Sheet1")
    ws.write_string(0, 0, "송장번호")
    for i, r in enumerate(order_rows, start=1):
        ws.write_string(i, 0, _invoice_no(r.mgmt_no))
    wb.close()
    buf.seek(0)
    return buf.getvalue()


def build_invoice_upload_form(order_rows: list[OrderSearchRow]) -> bytes:
    """송장업로드양식 — 택배사/송장번호/관리번호 (A, D, E). xlsxwriter 사용."""
    import xlsxwriter  # noqa: WPS433

    buf = BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    ws = wb.add_worksheet("Sheet1")
    ws.write_string(0, 0, "택배사")
    ws.write_string(0, 3, "송장번호")
    ws.write_string(0, 4, "관리번호")
    for i, r in enumerate(order_rows, start=1):
        ws.write_string(i, 0, "CJ대한통운")
        ws.write_string(i, 3, _invoice_no(r.mgmt_no))
        ws.write_string(i, 4, r.mgmt_no)
    wb.close()
    buf.seek(0)
    return buf.getvalue()
