"""통합 채널 상단 요약 (QSM 홈 요약판 같은 현황) — QSM API 읽기만.

집계
  주문/배송  결제대기(QSM 상태1) · 신규주문(2) · 배송준비(3) · 배송중(4) — 국내/일본 분리
             발송기한: 결제일(일본 비영업일이면 다음 영업일) +1 일본 영업일. 그날까지 QSM 송장이 없으면 큐텐 '발송지연'.
             → 상태 2·3 주문 중 기한 오늘 / 기한 경과
  클레임     현재 요청·진행 중인 취소/반품/교환(완료 제외) — GetClaimInfo_V3, 조회기간 89일(API 한도)
  고객문의   현재 미답변(S1) — CSCenter.GetInquiryMessage, 문의 후 경과시간(24h 기한)
  KSE 국내   새 문의(미열람)·답변 필요·기타 화물 이슈(getIssueOverview, CS 등록일 99일)
             미입고(입고지연 추정) = 최근 14일 접수 중 KSE 창고 입고 전(A10~A70)이고 접수일+2 한국 영업일이 된 건
             → 빨강 + K번호 표시 (inbound_late_from)
             (물류센터 '출고완료' 보고 후 실제 택배 집하 안 된 경우 — 12-29 CJ 미집하 사례)
  ※ QSM API 는 조회기간이 필수라 '현재 기준'을 최근 89일로 덮는다.

화면: 3칸 카드(시안 A 채택, 2026-12-18). 숫자만 색 표시(줄 강조·배지는 12-28 롤백).
"""
import datetime as _dt
from typing import Dict, List

import streamlit as st

from channels.cachers_qoo10._ui import section, tool_row, refresh_button, SPIN_HTML, status_text

INQ_WARN_HOURS = 18          # 미답변 문의 경고 (큐텐 24시간 기한)
LOOKBACK = 89               # QSM 조회기간 필수(클레임 최대 90일 미만) → '현재 열려 있는 건'을 넉넉히 덮는 기간
KSE_NR_DAYS = 14            # KSE 미입고 조회 범위(접수일 최근 14일)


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


def ship_delay(payment_dt, shipped_dt=None, today=None, hol=None):
    """(발송기한, 발송지연일, 미발송여부). 지연일 = 송장 등록일 − 발송기한(달력일, 0 이상).
    송장 없이 기한이 지났으면 오늘 − 발송기한(진행 중 지연). 큐텐 '발송지연' 목록 14건과 같은 셈
    (단 금요일 결제 2건은 큐텐이 하루 더 준 것으로 보임 — 상품 설정 변경 추정, 미확인)."""
    if not payment_dt:
        return None, None, False
    dl = ship_deadline(payment_dt, hol)
    if shipped_dt:
        return dl, max(0, (shipped_dt.date() - dl).days), False
    today = today or _dt.date.today()
    return dl, max(0, (today - dl).days), True


# ── 배송준수(정시발송) — 큐텐 판매자 평가 (API 없음 → QSM 주문으로 계산, QSM 화면과 대조하며 보정) ──
# 대조 이력: 12-21 화면(표시 11/21~12/20) 정시 25/전체 39, 전체일반발송 56, 발송지연 CSV 14건
#            12-22 화면(표시 11/22~12/21) 정시 25/전체 39, 전체일반발송 53
#            12-28 화면(표시 11/28~12/27) 정시 14/전체 25, 전체일반발송 32 — 전체일반발송은 미발송 주문 포함으로 일치.
#              ⚠️ 전체발송 25 는 미일치(우리 31, 지연 11 은 일치 → 정시 6건 차이, 기준 미확인)
#   · 실제로 세는 기간 = 결제일(또는 주문일 — 아직 구분 안 됨)이 '표시 기간보다 하루 앞선 30일'.
#     (12-21: 11/20~12/19 → 56, 12-22: 11/21~12/20 → 53 둘 다 일치. 송장등록일·발송가능일 기준은 12-22 에 56 이라 탈락)
#   · 정시발송 평가 대상 = 그중 송장 등록일이 EVAL_FIXED_START(11/26) 이후 (양일 39 일치).
#     '표시 시작일+5일' 가설은 12-22 에 34 가 나와야 해서 탈락.
#   · 지연 = 송장 등록 '날짜' > 큐텐 발송가능일 (시각 무관). 단위 = 주문번호. CSV 14건 주문번호까지 일치.
#   · 금요일 결제는 큐텐이 하루 더 줌(관찰 2건, 반례 0건, 이유 미확인) → 평가 계산에만 반영.
#     운영용 기한(ship_deadline)은 엄격한 쪽 그대로.
ONTIME_WINDOW_DAYS = 30
ONTIME_TARGET = 0.95
ONTIME_COUNT_LAG = 1                         # 실제 집계 = 표시 기간보다 1일 앞
EVAL_FIXED_START = _dt.date(2026, 11, 26)    # 정시발송 평가 대상 시작(송장 등록일)


def judged_deadline(payment_dt: _dt.datetime, hol=None) -> _dt.date:
    """큐텐이 평가에 쓰는 것으로 보이는 발송가능일 (금요일 결제 +1 영업일 추가)."""
    hol = hol if hol is not None else _jp_holidays()
    d = ship_deadline(payment_dt, hol)
    if payment_dt.weekday() == 4:
        d += _dt.timedelta(days=1)
        while not _is_jp_bizday(d, hol):
            d += _dt.timedelta(days=1)
    return d


def ontime_metrics(rows: List[dict], today: _dt.date, hol=None) -> Dict:
    """QSM 주문(신규주문·배송준비·배송중·배송완료) → 큐텐 배송준수. 순수 함수."""
    hol = hol if hol is not None else _jp_holidays()
    end = today - _dt.timedelta(days=1)                       # QSM 표시 기간
    start = end - _dt.timedelta(days=ONTIME_WINDOW_DAYS - 1)
    lag = _dt.timedelta(days=ONTIME_COUNT_LAG)
    c_start, c_end = start - lag, end - lag                   # 실제 세는 기간(결제일)
    seen, total, evals, late = set(), 0, 0, []
    for r in rows:
        no = str(r.get('orderNo'))
        shp, pay = _parse(r.get('ShippingDate')), _parse(r.get('PaymentDate'))
        if no in seen or not pay or not (c_start <= pay.date() <= c_end):
            continue
        seen.add(no)
        total += 1                      # 전체일반발송: 미발송(신규주문·배송준비)도 포함 (12-28 QSM 32 일치)
        if not shp or shp.date() < EVAL_FIXED_START:
            continue
        evals += 1
        dl = judged_deadline(pay, hol)
        if shp.date() > dl:
            late.append({'주문번호': no, '장바구니': str(r.get('packNo') or ''),
                         '택배사': r.get('DeliveryCompany') or '', '결제일': f"{pay:%Y-%m-%d %H:%M}",
                         '발송가능일': dl.isoformat(), '송장 등록일': f"{shp:%Y-%m-%d %H:%M}",
                         '지연일': (shp.date() - dl).days,
                         '집계 제외 예정일': (pay.date() + lag + _dt.timedelta(days=ONTIME_WINDOW_DAYS + 1)).isoformat(),
                         '상품명': r.get('itemTitle') or ''})
    late.sort(key=lambda x: x['송장 등록일'])
    ontime = evals - len(late)
    return {'start': start, 'end': end, 'total': total, 'evals': evals,
            'ontime': ontime, 'rate': (ontime / evals) if evals else None, 'late': late}


def _parse(s,fmts=('%Y-%m-%d %H:%M:%S', '%Y%m%d%H%M%S', '%Y-%m-%d %H:%M')):
    s = str(s or '').strip()
    for f in fmts:
        try:
            return _dt.datetime.strptime(s[:19] if '-' in f else s[:14], f)
        except ValueError:
            continue
    return None


def _kr_bizday(d: _dt.date, hol) -> bool:
    return d.weekday() < 5 and d not in hol


def inbound_late_from(reg_date: _dt.date, hol=None) -> _dt.date:
    """KSE 입고지연 판단 시작일 = 배송접수일 + 2 한국 영업일 (2026-12-29 사용자 기준).
    정상 = 접수(물류센터 발송) 다음 영업일 KSE 창고 도착. 그날까지 입고 안 되면 그다음 영업일부터 지연.
    예) 금 접수 → 월 도착 정상 → 화요일부터 지연 / 월 접수 → 화 도착 → 수요일부터 지연."""
    if hol is None:
        import holidays
        hol = holidays.KR(years=[reg_date.year, reg_date.year + 1])
    d, n = reg_date, 0
    while n < 2:
        d += _dt.timedelta(days=1)
        if _kr_bizday(d, hol):
            n += 1
    return d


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
    s = e - _dt.timedelta(days=LOOKBACK)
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
        o = {k: {KR: 0, JP: 0} for k in ('wait', 'new', 'ready', 'shipping', 'due_later', 'due_today', 'overdue')}
        for stat, key in (('1', 'wait'), ('2', 'new'), ('3', 'ready'), ('4', 'shipping')):
            for r in fetch_qsm_orders(days=LOOKBACK, stats=(stat,)):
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
                        else:
                            o['due_later'][route] += 1
        out['orders'] = o
    except Exception as ex:
        out['errors'].append(f'주문 조회: {ex}')

    # 배송준수(추정) — 배송중·배송완료 주문. 조회일(주문일) 기준이라 집계기간보다 넉넉히.
    try:
        shipped = fetch_qsm_orders(days=ONTIME_WINDOW_DAYS + 31, stats=('2', '3', '4', '5'))
        out['ontime'] = ontime_metrics(shipped, today)
    except Exception as ex:
        out['errors'].append(f'배송준수 조회: {ex}')

    # 클레임
    try:
        from channels.cachers_qoo10.qsm_sync import fetch_claims
        c = {k: 0 for k in ('cancel', 'return', 'exchange')}   # 현재 요청·진행 중인 것만(완료 제외)
        for cl in fetch_claims(days=LOOKBACK, stats=tuple(str(i) for i in range(1, 10))):
            b = claim_bucket(cl.get('claimStatus'))
            if b and b[1] == 'open':
                c[b[0]] += 1
        out['claims'] = c
    except Exception as ex:
        out['errors'].append(f'클레임 조회: {ex}')

    # 고객문의
    try:
        s1 = _inquiries('S1')
        ages = []
        for q in s1:
            t = _parse(q.get('INQ_DT'))
            if t:
                ages.append((now - t).total_seconds() / 3600)
        out['inq'] = {'unanswered': len(s1),
                      'oldest_h': max(ages) if ages else 0,
                      'warn': sum(1 for a in ages if a >= INQ_WARN_HOURS)}
    except Exception as ex:
        out['errors'].append(f'문의 조회: {ex}')

    # KSE 국내 — 문의(CS)·화물 이슈 + 미입고 (담당자가 KSE OMS 를 안 봐도 되게, 2026-12-29)
    try:
        from qoo10 import kse_kr_client as kk
        iss = kk.issue_overview(today=today)
        nr = kk.not_received(days=KSE_NR_DAYS, today=today)
        late = [x for x in nr if today >= inbound_late_from(x['reg_date'])]
        if late:
            try:
                info = kk.get_orders([x['k_no'] for x in late])
                for x in late:
                    x['pack'] = str((info.get(x['k_no']) or {}).get('PackageNo') or '')
            except Exception:
                pass
        out['kse'] = {
            'unread': iss.get('UNREAD', {}).get('count', 0),
            'need_reply': iss.get('NEED_REPLY', {}).get('count', 0),
            'other': {kk.ISSUE_LABELS.get(k, k): v['count'] for k, v in iss.items()
                      if k not in ('UNREAD', 'NEED_REPLY') and v['count']},
            'nr_late': late,
        }
    except Exception as ex:
        out['errors'].append(f'KSE 조회: {ex}')
    return out


# ── 화면 ─────────────────────────────────────────────────────────

def _sum2(d):
    return sum(d.values()) if d else 0


def _row(label, val, alert=False):
    """숫자만 색 표시 (줄 강조·배지 없음 — 12-28 사용자 요청으로 최초 시안 A 표기로 롤백)."""
    color = '#e5484d' if (alert and val) else ('#5b5bd6' if val else '#8b8d98')
    return (f"<div style='display:flex;justify-content:space-between;padding:3px 0'>"
            f"<span>{label}</span><b style='color:{color}'>{val}</b></div>")


def _sub(title):
    return f"<div style='color:#8b8d98;font-size:0.8em;margin-top:8px'>{title}</div>"


def _render_cards(s):
    o, c, q, k = s.get('orders'), s.get('claims'), s.get('inq'), s.get('kse')
    cols = st.columns(4)
    with cols[0].container(border=True):
        st.markdown("**주문/배송**")
        if o:
            st.markdown(_sub('주문') + _row('결제대기', _sum2(o['wait'])) + _row('신규주문', _sum2(o['new']), True)
                        + _sub('배송') + _row('배송준비', _sum2(o['ready']))
                        + _row('배송중', _sum2(o.get('shipping')))
                        + _sub('발송기한') + _row('여유', _sum2(o['due_later']))
                        + _row('오늘', _sum2(o['due_today']), True)
                        + _row('경과', _sum2(o['overdue']), True), unsafe_allow_html=True)
        else:
            st.caption('조회 실패')
    with cols[1].container(border=True):
        st.markdown("**클레임**")
        if c:
            st.markdown(_row('취소요청', c['cancel'], True) + _row('반품요청', c['return'], True)
                        + _row('교환요청', c['exchange'], True), unsafe_allow_html=True)
        else:
            st.caption('조회 실패')
    with cols[2].container(border=True):
        st.markdown("**고객 문의**")
        if q:
            st.markdown(_row('미답변', q['unanswered'], True)
                        + _row(f'{INQ_WARN_HOURS}시간 넘은 미답변', q['warn'], True), unsafe_allow_html=True)
            if q['unanswered']:
                st.caption(f"가장 오래된 미답변 {q['oldest_h']:.0f}시간 경과 (24시간 기한)")
        else:
            st.caption('조회 실패')
    with cols[3].container(border=True):
        st.markdown("**KSE 국내**")
        if k:
            html = (_sub('문의') + _row('새 문의', k['unread'], True) + _row('답변 필요', k['need_reply'], True)
                    + _sub('화물') + _row('미입고 (입고지연 추정)', len(k['nr_late']), True))
            for label, n in k['other'].items():
                html += _row(label, n, True)
            st.markdown(html, unsafe_allow_html=True)
            for x in k['nr_late']:
                pack = f" · 장바구니 {x['pack']}" if x.get('pack') else ''
                st.caption(f"{x['k_no']}{pack} · {x['reg_date']:%m-%d} 접수 — 물류센터 실제 출고(택배 집하) 확인")
        else:
            st.caption('조회 실패')


def _refresh_all():
    collect_summary.clear()
    st.session_state['q10u_sum_full_rerun'] = True


def new_order_counts():
    """요약과 같은 값(같은 캐시)의 QSM 신규주문 건수 → ({'KR': n, 'JP': n}, 기준시각) / 실패 시 (None, 기준시각)."""
    from channels.cachers_qoo10.classify import KR, JP
    s = collect_summary()
    o = s.get('orders')
    return ({'KR': o['new'][KR], 'JP': o['new'][JP]} if o else None), s['at']


@st.fragment
def render():
    """통합 채널 상단 '요약' 섹션 (독립 구역: 새로고침은 요약만 다시 그림) — QSM 홈 요약판 형태(3칸 카드)."""
    section("요약")
    # 새로고침은 화면 전체를 다시 그린다 — 아래 '1) 주문수집/출고지시'의 신규주문 건수도 같은 요약 값을 쓰므로
    if st.session_state.pop('q10u_sum_full_rerun', False):
        st.rerun(scope="app")
    # [새로고침][QSM 기준 시각] — 조회 중엔 같은 자리에서 [도는 아이콘(버튼과 같은 크기)][QSM 조회 중...]
    with tool_row("center"):
        btn_slot = st.empty()
        text_slot = st.empty()
    btn_slot.markdown(SPIN_HTML, unsafe_allow_html=True)
    status_text("QSM 조회 중...", target=text_slot)
    s = collect_summary()
    with btn_slot:
        refresh_button("q10u_sum_refresh", help="QSM 다시 조회 (평소 5분마다 갱신)",
                       on_click=_refresh_all)
    status_text(f"QSM 기준 {s['at']:%m-%d %H:%M}", target=text_slot)
    for e in s['errors']:
        st.warning(f"⚠️ {e}")
    _render_cards(s)
    _render_ontime(s.get('ontime'))


def _render_ontime(m):
    """배송준수(정시발송) 추정 — QSM 판매자 평가 화면과 같은 숫자를 목표로 하는 추정치."""
    if not m:
        return
    with st.container(border=True):
        rate = m['rate']
        ok = rate is None or rate >= ONTIME_TARGET
        color = '#3e63dd' if ok else '#d93036'
        rate_s = '-' if rate is None else f"{rate * 100:.0f}%"
        st.markdown(
            f"**배송준수** <span style='color:#8b8d98;font-size:0.85em'>집계기간 "
            f"{m['start']:%Y.%m.%d} ~ {m['end']:%Y.%m.%d}</span><br>"
            f"정시발송 <b style='color:{color};font-size:1.3em'>{rate_s}</b> "
            f"<span style='color:#8b8d98'>(목표 {ONTIME_TARGET * 100:.0f}%)</span> · "
            f"정시 {m['ontime']}건 / 전체발송 {m['evals']}건 · 발송지연 {len(m['late'])}건 · "
            f"전체일반발송 {m['total']}건", unsafe_allow_html=True)
        if m['late']:
            last = max(x['집계 제외 예정일'] for x in m['late'])
            with st.expander(f"발송지연 {len(m['late'])}건 — 모두 집계에서 빠지는 날 {last}", expanded=False):
                import pandas as pd
                st.dataframe(pd.DataFrame(m['late']), hide_index=True, width="stretch")
