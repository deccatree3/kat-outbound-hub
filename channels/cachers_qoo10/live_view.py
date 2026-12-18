"""⏳ 임시: 주문현황을 QSM·KSE 실시간 조회로 채우기 (통합 채널 화면 확인용, 확인 후 롤백).

새 API ID 전에는 통합 채널 주문수집(ledger 저장)이 막혀 일별 현황·세부 주문내역이 비어 있다.
그래서 기존 채널로 처리 중인 실제 주문을 읽기만 해서 같은 표 형태로 보여준다. DB 저장 없음.

값 대체
  수집날짜  QSM 결제일(결제대기는 주문일)
  출고처    QSM 택배사 (KSE=국내, 그 외=일본)
  출고지시  일본=KSE 일본 OMS 업로드 시각(packNo) / 국내=KSE 접수번호(K+yymmdd…)의 날짜
  배송중    QSM 송장 등록 일시(ShippingDate) / 배송완료 = DeliveredDate
  취소      QSM 클레임 취소 완료(최근 89일)
누적(퍼널) 집계 — ledger stats_by_day 와 같은 규칙.
"""
import datetime as _dt
from typing import Dict, List

import pandas as pd
import streamlit as st

from channels.cachers_qoo10._ui import section, section_title, section_rule

ROUTE_LABEL = {'KR': '국내', 'JP': '일본'}


def _p(s):
    s = str(s or '').strip()
    for f, n in (('%Y-%m-%d %H:%M:%S', 19), ('%Y%m%d%H%M%S', 14), ('%Y-%m-%d', 10)):
        try:
            return _dt.datetime.strptime(s[:n], f)
        except ValueError:
            continue
    return None


def _k_date(k: str):
    """K2611242951301 → 2026-11-24 (KSE 국내 접수번호 앞 6자리 = 접수일 yymmdd)."""
    k = str(k or '')
    if len(k) >= 7 and k[0] == 'K' and k[1:7].isdigit():
        try:
            return _dt.datetime.strptime('20' + k[1:7], '%Y%m%d')
        except ValueError:
            return None
    return None


@st.cache_data(ttl=300, show_spinner=False)
def live_orders(days: int) -> Dict:
    from channels.cachers_qoo10.classify import carrier_route, KR
    from channels.cachers_qoo10.collect import fetch_qsm_orders
    errors = []
    rows: Dict[str, dict] = {}
    stat_label = {'1': '결제대기', '2': '신규주문', '3': '배송준비', '4': '배송중', '5': '배송완료'}
    for stat in ('1', '2', '3', '4', '5'):
        try:
            for o in fetch_qsm_orders(days=days, stats=(stat,)):
                no = str(o.get('orderNo'))
                route = carrier_route(o.get('DeliveryCompany') or '')
                rows[no] = {
                    'order_no': no, 'pack_no': str(o.get('packNo') or ''),
                    'route': 'KR' if route == KR else 'JP',
                    'qsm': stat_label[stat], 'carrier': o.get('DeliveryCompany') or '',
                    'paid': _p(o.get('PaymentDate')) or _p(o.get('orderDate')),
                    'ordered': _p(o.get('orderDate')),
                    'shipped': _p(o.get('ShippingDate')), 'delivered': _p(o.get('DeliveredDate')),
                    'waybill': o.get('TrackingNo') or '', 'product': o.get('itemTitle') or '',
                    'option': o.get('option') or '', 'qty': o.get('orderQty'),
                    'dispatched': None, 'cancelled': None,
                }
        except Exception as ex:
            errors.append(f'QSM 상태{stat} 조회: {ex}')

    # 취소 (클레임 취소 완료)
    try:
        from channels.cachers_qoo10.qsm_sync import fetch_claims, claim_kind
        for c in fetch_claims(days=min(days, 89), stats=tuple(str(i) for i in range(1, 10))):
            if claim_kind(c.get('claimStatus')) != 'cancelled':
                continue
            no = str(c.get('orderNo'))
            r = rows.get(no)
            if r is None:
                route = carrier_route(c.get('deliveryCompany') or '')
                r = rows[no] = {
                    'order_no': no, 'pack_no': str(c.get('packNo') or ''), 'route': 'KR' if route == KR else 'JP',
                    'qsm': '취소', 'carrier': c.get('deliveryCompany') or '',
                    'paid': _p(c.get('PaymentDate')) or _p(c.get('orderDate')), 'ordered': _p(c.get('orderDate')),
                    'shipped': _p(c.get('shippingDate')), 'delivered': _p(c.get('DeliveredDate')),
                    'waybill': c.get('trackingNo') or '', 'product': c.get('itemTitle') or '', 'option': '',
                    'qty': c.get('orderQty'), 'dispatched': None, 'cancelled': None}
            r['qsm'] = '취소'
            r['cancelled'] = _p(c.get('cancelRefundDate')) or _p(c.get('requestDate'))
    except Exception as ex:
        errors.append(f'QSM 취소 조회: {ex}')

    # 출고지시 — 일본: KSE 일본 OMS 업로드 시각
    try:
        from qoo10 import kse_client as K
        from datetime import time
        from utils.timezone import kst_today
        start = kst_today() - _dt.timedelta(days=days + 3)
        kse_rows = K._search_rows(K._resolve_auth(None, None),
                                  _dt.datetime.combine(start, time(0), tzinfo=K.JST),
                                  _dt.datetime.combine(kst_today() + _dt.timedelta(days=1), time(23, 59, 59),
                                                       tzinfo=K.JST),
                                  drop_ifstatus=True)
        ins = {}
        for kr in kse_rows:
            if str(kr.get('or_cancel_yn') or '').upper() == 'Y':
                continue
            t = _p(kr.get('insertdate'))
            if t:
                ins[str(kr.get('externorderkey'))] = t
        for r in rows.values():
            if r['route'] == 'JP' and r['pack_no'] in ins:
                r['dispatched'] = ins[r['pack_no']]
    except Exception as ex:
        errors.append(f'KSE 일본 조회: {ex}')
    # 국내: K번호 날짜
    for r in rows.values():
        if r['route'] == 'KR':
            r['dispatched'] = _k_date(r['waybill'])
    # 배송중 이후인데 출고지시 시각을 못 찾으면 송장 등록 시각으로 (누적 집계용)
    for r in rows.values():
        if r['dispatched'] is None and r['shipped']:
            r['dispatched'] = r['shipped']
    return {'rows': list(rows.values()), 'errors': errors}


def _cutoff(days):
    from utils.timezone import kst_today
    return kst_today() - _dt.timedelta(days=days)


def stats_frame(data: Dict, days: int) -> pd.DataFrame:
    cols = ['수집날짜', '출고처', '수집', '출고지시', '배송중', '배송완료', '취소']
    cut = _cutoff(days)
    agg = {}
    for r in data['rows']:
        if not r['paid'] or r['paid'].date() < cut:
            continue
        k = (r['paid'].date(), ROUTE_LABEL[r['route']])
        a = agg.setdefault(k, [0, 0, 0, 0, 0])
        a[0] += 1
        a[1] += bool(r['dispatched'] or r['shipped'] or r['delivered'])
        a[2] += bool(r['shipped'] or r['delivered'])
        a[3] += bool(r['delivered'])
        a[4] += r['qsm'] == '취소'
    out = [dict(zip(cols, [d, rt] + v)) for (d, rt), v in agg.items()]
    df = pd.DataFrame(out, columns=cols)
    return df.sort_values(['수집날짜', '출고처'], ascending=[False, True]) if len(df) else df


STATUS_ORDER = ['결제대기', '신규주문', '배송준비', '출고지시', '배송중', '배송완료', '취소']


def _status(r):
    if r['qsm'] == '취소':
        return '취소'
    if r['qsm'] in ('배송중', '배송완료'):
        return r['qsm']
    if r['dispatched']:
        return '출고지시'
    return r['qsm']


def detail_frame(data: Dict, days: int, route: str, statuses: List[str]) -> pd.DataFrame:
    from channels.cachers_qoo10.summary import ship_delay, _jp_holidays
    from utils.timezone import kst_today
    hol, today = _jp_holidays(), kst_today()
    cut = _cutoff(days)
    f = lambda t: t.strftime('%Y-%m-%d %H:%M') if t else ''
    out = []
    for r in sorted(data['rows'], key=lambda x: x['paid'] or _dt.datetime.min, reverse=True):
        if not r['paid'] or r['paid'].date() < cut:
            continue
        if route != '전체' and ROUTE_LABEL[r['route']] != route:
            continue
        s = _status(r)
        if statuses and s not in statuses:
            continue
        dl, late, pending = (None, None, False) if s == '취소' else ship_delay(r['paid'], r['shipped'], today, hol)
        out.append({'결제일': f(r['paid']), '주문일': f(r['ordered']), '주문번호': r['order_no'],
                    '장바구니': r['pack_no'], '출고처': ROUTE_LABEL[r['route']], '상태': s,
                    '발송기한': dl.isoformat() if dl else '',
                    '발송지연일': (f"{late}일" + (' (미발송)' if pending else '')) if late else '',
                    '출고지시': f(r['dispatched']), '배송중': f(r['shipped']), '배송완료': f(r['delivered']),
                    '취소': f(r['cancelled']), '상품명': r['product'], '옵션': r['option'], '수량': r['qty'],
                    '택배사': r['carrier'], '송장번호': r['waybill']})
    return pd.DataFrame(out)


def render():
    """일별 현황 + 세부 주문내역 (실시간 보기)."""
    st.info("⏳ **임시 실시간 보기** — 새 API ID 전까지 QSM·KSE 를 직접 읽어 보여줍니다(저장 안 함). "
            "수집날짜=결제일, 출고지시=KSE 업로드/접수일 기준.")
    h1, h2, h3 = st.columns([4, 1, 0.4])
    section_title(h1, "일별 현황")
    stat_days = int(h2.number_input("기간 (최근 N일)", min_value=1, max_value=89, value=30,
                                    key="q10u_live_stat_days"))
    if h3.button("🔄", key="q10u_live_refresh", help="QSM·KSE 다시 조회 (평소 5분 캐시)"):
        live_orders.clear()
    section_rule()
    days_needed = max(stat_days, int(st.session_state.get('q10u_live_st_days', 30)))
    with st.spinner("QSM·KSE 조회 중..."):
        data = live_orders(days_needed)
    for e in data['errors']:
        st.warning(f"⚠️ {e}")
    st.dataframe(stats_frame(data, stat_days), hide_index=True, width="stretch")

    section("세부 주문내역")
    f1, f2, f3 = st.columns([1, 3, 1])
    route = f1.selectbox("출고처", ['전체', '국내', '일본'], key="q10u_live_route")
    statuses = f2.multiselect("상태", STATUS_ORDER, default=STATUS_ORDER, key="q10u_live_status")
    days = int(f3.number_input("기간 (최근 N일)", min_value=1, max_value=89, value=30, key="q10u_live_st_days"))
    if days > days_needed:
        data = live_orders(days)
    df = detail_frame(data, days, route, statuses)
    st.dataframe(df, hide_index=True, width="stretch")
    st.caption(f"{len(df)}건")
