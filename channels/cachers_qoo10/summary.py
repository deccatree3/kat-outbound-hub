"""통합 채널 상단 요약 (QSM 홈 요약판 같은 현황) — QSM API 읽기만.

집계
  주문/배송  결제대기(QSM 상태1) · 신규주문(2) · 배송준비(3) — 국내/일본 분리
             발송기한: 결제일(일본 비영업일이면 다음 영업일) +1 일본 영업일. 그날까지 QSM 송장이 없으면 큐텐 '발송지연'.
             → 상태 2·3 주문 중 기한 오늘 / 기한 경과
  클레임     최근 14일 QSM 클레임(GetClaimInfo_V3) — claimStatus 문구로 취소/반품/교환 × 요청·진행/완료
  고객문의   CSCenter.GetInquiryMessage S1 미답변 · S2 답변중 (최근 30일), 미답변은 문의 후 경과시간(24h 기한)

시안 A~D 를 골라 볼 수 있게 렌더(채택 후 하나만 남김).
"""
import datetime as _dt
from typing import Dict, List

import streamlit as st

INQ_WARN_HOURS = 18          # 미답변 문의 경고 (큐텐 24시간 기한)
CLAIM_DAYS = 14
INQ_DAYS = 30


# ── 발송기한 (순수 함수) ───────────────────────────────────────────

def _jp_holidays():
    import holidays
    y = _dt.date.today().year
    return holidays.Japan(years=[y - 1, y, y + 1])


def _is_jp_bizday(d: _dt.date, hol) -> bool:
    return d.weekday() < 5 and d not in hol


def ship_deadline(payment_dt: _dt.datetime, hol=None) -> _dt.date:
    """큐텐 발송가능일(발송가능일 설정 1일 기준). 결제일이 일본 비영업일이면 다음 영업일을 기준일로,
    기준일 +1 영업일. (2026-12 실데이터 14건 일치: 평일 결제 +1, 11/23 공휴일 결제 → 11/25)"""
    hol = hol if hol is not None else _jp_holidays()
    d = payment_dt.date()
    while not _is_jp_bizday(d, hol):
        d += _dt.timedelta(days=1)
    d += _dt.timedelta(days=1)
    while not _is_jp_bizday(d, hol):
        d += _dt.timedelta(days=1)
    return d


def _parse(s, fmts=('%Y-%m-%d %H:%M:%S', '%Y%m%d%H%M%S', '%Y-%m-%d %H:%M')):
    s = str(s or '').strip()
    for f in fmts:
        try:
            return _dt.datetime.strptime(s[:19] if '-' in f else s[:14], f)
        except ValueError:
            continue
    return None


def claim_bucket(claim_status: str):
    """('cancel'|'return'|'exchange', 'open'|'done') 또는 None."""
    s = str(claim_status or '')
    kind = ('cancel' if 'キャンセル' in s else 'return' if '返品' in s else 'exchange' if '交換' in s else None)
    if not kind:
        return None
    return kind, ('done' if '完了' in s else 'open')


# ── 수집 ─────────────────────────────────────────────────────────

def _inquiries(status: str) -> List[dict]:
    import json

    import requests

    from qoo10 import api_client as qapi
    from utils.timezone import kst_today
    e = kst_today() + _dt.timedelta(days=1)
    s = e - _dt.timedelta(days=INQ_DAYS)
    r = requests.get(qapi.BASE_URL, params={
        'v': '1.0', 'returnType': 'json', 'method': 'CSCenter.GetInquiryMessage', 'key': qapi.get_sak(),
        'search_start_dt': s.strftime('%Y%m%d'), 'search_end_dt': e.strftime('%Y%m%d'), 'proc_status': status,
    }, timeout=30)
    d = json.loads(r.text)
    if str(d.get('ResultCode')) != '0':
        raise RuntimeError(f"문의 조회 실패 {d.get('ResultCode')} {d.get('ResultMsg')}")
    return d.get('ResultObject') or []


@st.cache_data(ttl=300, show_spinner=False)
def collect_summary() -> Dict:
    from channels.cachers_qoo10.classify import carrier_route, KR, JP
    from channels.cachers_qoo10.collect import fetch_qsm_orders
    from utils.timezone import kst_now
    now = kst_now().replace(tzinfo=None)
    today = now.date()
    out = {'at': now, 'errors': []}

    # 주문/배송
    try:
        hol = _jp_holidays()
        o = {k: {KR: 0, JP: 0} for k in ('wait', 'new', 'ready', 'due_today', 'overdue')}
        for stat, key in (('1', 'wait'), ('2', 'new'), ('3', 'ready')):
            for r in fetch_qsm_orders(days=30, stats=(stat,)):
                route = carrier_route(r.get('DeliveryCompany') or '')
                route = route if route in (KR, JP) else JP
                o[key][route] += 1
                if stat in ('2', '3'):
                    pay = _parse(r.get('PaymentDate'))
                    if pay:
                        dl = ship_deadline(pay, hol)
                        if dl < today:
                            o['overdue'][route] += 1
                        elif dl == today:
                            o['due_today'][route] += 1
        out['orders'] = o
    except Exception as ex:
        out['errors'].append(f'주문 조회: {ex}')

    # 클레임
    try:
        from channels.cachers_qoo10.qsm_sync import fetch_claims
        c = {(k, s): 0 for k in ('cancel', 'return', 'exchange') for s in ('open', 'done')}
        for cl in fetch_claims(days=CLAIM_DAYS, stats=tuple(str(i) for i in range(1, 10))):
            b = claim_bucket(cl.get('claimStatus'))
            if b:
                c[b] += 1
        out['claims'] = c
    except Exception as ex:
        out['errors'].append(f'클레임 조회: {ex}')

    # 고객문의
    try:
        s1, s2 = _inquiries('S1'), _inquiries('S2')
        ages = []
        for q in s1:
            t = _parse(q.get('INQ_DT'))
            if t:
                ages.append((now - t).total_seconds() / 3600)
        out['inq'] = {'unanswered': len(s1), 'in_progress': len(s2),
                      'oldest_h': max(ages) if ages else 0,
                      'warn': sum(1 for a in ages if a >= INQ_WARN_HOURS)}
    except Exception as ex:
        out['errors'].append(f'문의 조회: {ex}')
    return out


# ── 화면 ─────────────────────────────────────────────────────────

def _sum2(d):
    return sum(d.values()) if d else 0


def _todo(s) -> List[tuple]:
    """(레벨, 문구) — 0 이 아닌 할 일만, 급한 순."""
    items = []
    o, c, q = s.get('orders'), s.get('claims'), s.get('inq')
    if o:
        if _sum2(o['overdue']):
            items.append(('red', f"발송기한 경과 {_sum2(o['overdue'])}건 (국내 {o['overdue']['KR']} · 일본 {o['overdue']['JP']})"))
        if _sum2(o['due_today']):
            items.append(('red', f"발송기한 오늘 {_sum2(o['due_today'])}건 (국내 {o['due_today']['KR']} · 일본 {o['due_today']['JP']})"))
    if q and q['unanswered']:
        lv = 'red' if q['warn'] else 'yellow'
        items.append((lv, f"미답변 문의 {q['unanswered']}건 (가장 오래된 것 {q['oldest_h']:.0f}시간 경과 · 24시간 기한)"))
    if c:
        opens = c[('cancel', 'open')] + c[('return', 'open')] + c[('exchange', 'open')]
        if opens:
            items.append(('red', f"클레임 처리 필요 {opens}건 (취소 {c[('cancel', 'open')]} · 반품 {c[('return', 'open')]} · 교환 {c[('exchange', 'open')]})"))
    if o and _sum2(o['new']):
        items.append(('yellow', f"신규주문 {_sum2(o['new'])}건 (국내 {o['new']['KR']} · 일본 {o['new']['JP']})"))
    return items


_DOT = {'red': '🔴', 'yellow': '🟡'}


def _row(label, val, alert=False):
    color = '#e5484d' if (alert and val) else ('#5b5bd6' if val else '#8b8d98')
    return (f"<div style='display:flex;justify-content:space-between;padding:3px 0'>"
            f"<span>{label}</span><b style='color:{color}'>{val}</b></div>")


def _sub(title):
    return f"<div style='color:#8b8d98;font-size:0.8em;margin-top:8px'>{title}</div>"


def _render_cards(s):
    o, c, q = s.get('orders'), s.get('claims'), s.get('inq')
    cols = st.columns(3)
    with cols[0].container(border=True):
        st.markdown("**주문/배송**")
        if o:
            st.markdown(_sub('주문') + _row('결제대기', _sum2(o['wait'])) + _row('신규주문', _sum2(o['new']), True)
                        + _sub('배송') + _row('배송준비', _sum2(o['ready']))
                        + _row('발송기한 오늘', _sum2(o['due_today']), True)
                        + _row('발송기한 경과', _sum2(o['overdue']), True), unsafe_allow_html=True)
        else:
            st.caption('조회 실패')
    with cols[1].container(border=True):
        st.markdown(f"**클레임** <span style='color:#8b8d98;font-size:0.8em'>최근 {CLAIM_DAYS}일</span>",
                    unsafe_allow_html=True)
        if c:
            st.markdown(_sub('요청·진행') + _row('취소', c[('cancel', 'open')], True)
                        + _row('반품', c[('return', 'open')], True) + _row('교환', c[('exchange', 'open')], True)
                        + _sub('완료') + _row('취소', c[('cancel', 'done')]) + _row('반품', c[('return', 'done')])
                        + _row('교환', c[('exchange', 'done')]), unsafe_allow_html=True)
        else:
            st.caption('조회 실패')
    with cols[2].container(border=True):
        st.markdown("**고객 문의**")
        if q:
            st.markdown(_row('미답변', q['unanswered'], True) + _row('답변중', q['in_progress'])
                        + _row(f'{INQ_WARN_HOURS}시간 넘은 미답변', q['warn'], True), unsafe_allow_html=True)
            if q['unanswered']:
                st.caption(f"가장 오래된 미답변 {q['oldest_h']:.0f}시간 경과 (24시간 기한)")
        else:
            st.caption('조회 실패')


def _render_todo(s):
    items = _todo(s)
    if not items:
        st.success("🟢 지금 처리할 일 없음 (발송기한·미답변 문의·클레임 모두 0)")
        return
    for lv, msg in items:
        (st.error if lv == 'red' else st.warning)(f"{_DOT[lv]} {msg}")


def _render_split(s):
    import pandas as pd
    o, c, q = s.get('orders'), s.get('claims'), s.get('inq')
    if o:
        rows = [('결제대기', 'wait'), ('신규주문', 'new'), ('배송준비', 'ready'),
                ('발송기한 오늘', 'due_today'), ('발송기한 경과', 'overdue')]
        st.dataframe(pd.DataFrame([{'구분': lab, '국내': o[k]['KR'], '일본': o[k]['JP']} for lab, k in rows]),
                     hide_index=True, width="content")
    parts = []
    if c:
        parts.append(f"취소요청 {c[('cancel', 'open')]} · 반품요청 {c[('return', 'open')]} · 교환요청 {c[('exchange', 'open')]}")
    if q:
        parts.append(f"미답변 문의 {q['unanswered']} · 답변중 {q['in_progress']}")
    if parts:
        st.caption('공통 — ' + ' · '.join(parts))


def render():
    c1, c2, c3 = st.columns([3, 1.2, 0.8])
    variant = c1.radio("요약 시안", ["A. 3칸 카드", "B. 오늘 할 일", "C. 국내/일본 표", "D. 할 일 + 카드"],
                       index=3, horizontal=True, key="q10u_sum_variant",
                       help="시안 비교용 — 하나 고르면 그것만 남깁니다.")
    if c3.button("🔄", key="q10u_sum_refresh", help="QSM 다시 조회 (평소 5분마다 갱신)"):
        collect_summary.clear()
    with st.spinner("QSM 현황 조회 중..."):
        s = collect_summary()
    c2.caption(f"기준 {s['at']:%m-%d %H:%M}")
    for e in s['errors']:
        st.warning(f"⚠️ {e}")
    if variant.startswith('A'):
        _render_cards(s)
    elif variant.startswith('B'):
        _render_todo(s)
    elif variant.startswith('C'):
        _render_split(s)
    else:
        _render_todo(s)
        with st.expander("전체 현황", expanded=False):
            _render_cards(s)
