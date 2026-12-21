"""① 주문현황 — 주문수집(버튼, cron 과 같은 함수) + 출고처·수집일 통계 + 세부 주문내역 + 보류 처리."""
import pandas as pd
import streamlit as st

from db import qoo10_ledger as L
from channels.cachers_qoo10._ui import section, subsection, tool_row

ROUTE_LABEL = {'KR': '국내', 'JP': '일본', 'UNKNOWN': '미정'}
FLAG_LABEL = {'MATCH': '일치', 'MISMATCH': '경로불일치', 'NEED_MAPPING': 'SKU매핑필요',
              'CONFLICT': '매핑충돌', 'NO_CARRIER': '택배사없음'}
STAT_COLS = [L.COLLECTED, L.HOLD, L.DISPATCHED, L.SHIPPING, L.DELIVERED, L.CANCELLED]
ALL_STATUS = STAT_COLS


DETAIL_COLS = ['주문수집일', '주문일', '주문번호', '장바구니', '출고처', '상태', '발송기한', '발송지연일', 'QSM 배송준비', '출고지시', '배송중',
               '배송완료', '상품명', '옵션', '수량', '택배사', '분류', '송장번호', '비고', '최근 오류']
_TS_COLS = ('주문수집일', '주문일', '출고지시', '배송중', '배송완료')


def to_frame(rows):
    if not rows:
        return pd.DataFrame(columns=DETAIL_COLS)
    df = pd.DataFrame(rows)
    df['출고처'] = df['route'].map(ROUTE_LABEL).fillna(df['route'])
    df['상태'] = df['status'].map(L.STATUS_LABEL).fillna(df['status'])
    df['분류'] = df['class_flag'].map(FLAG_LABEL).fillna(df['class_flag'])
    from channels.cachers_qoo10.collect import ready_state
    df['QSM 배송준비'] = [{'ready': '✅ 완료', 'overdue': '⚠️ 기한경과(전환 안 함)'}.get(ready_state(r), '❌ 미완료')
                        for r in rows]
    # 송장번호: 큐텐에 등록한 값 우선, 없으면 국내 KSE 접수번호(K…) — 국내는 접수번호가 곧 송장번호
    # 발송기한·발송지연일 (결제일 기준, raw_json 있을 때만)
    from channels.cachers_qoo10.summary import ship_delay, _jp_holidays, _parse
    from utils.timezone import kst_today
    hol, today = _jp_holidays(), kst_today()
    dls, lates = [], []
    for r in rows:
        raw = r.get('raw_json') or {}
        pay = _parse(raw.get('PaymentDate')) if isinstance(raw, dict) else None
        shipped = r.get('shipped_at') or _parse(raw.get('ShippingDate') if isinstance(raw, dict) else None)
        if r.get('status') == L.CANCELLED or not pay:
            dls.append(''); lates.append(''); continue
        dl, late, pending = ship_delay(pay, shipped, today, hol)
        dls.append(dl.isoformat())
        lates.append((f"{late}일" + (' (미발송)' if pending else '')) if late else '')
    df['발송기한'], df['발송지연일'] = dls, lates
    df['송장번호'] = df['waybill'].where(df['waybill'].notna() & (df['waybill'] != ''), df['kse_k_no'])
    df = df.rename(columns={
        'order_no': '주문번호', 'pack_no': '장바구니', 'carrier': '택배사',
        'product_name': '상품명', 'product_option': '옵션', 'qty': '수량',
        'last_error': '최근 오류', 'order_date': '주문일', 'note': '비고',
        'collected_at': '주문수집일', 'dispatched_at': '출고지시', 'shipped_at': '배송중',
        'delivered_at': '배송완료'})
    for c in _TS_COLS:
        if c in df.columns:
            df[c] = pd.to_datetime(df[c], errors='coerce').dt.strftime('%Y-%m-%d %H:%M').fillna('')
    return df[[c for c in DETAIL_COLS if c in df.columns]]


def _collect_summary_msg(res):
    if 'error' in res:
        st.error(f"주문수집 실패: {res['error']}")
        return
    msg = (f"신규 수집 {res['total']}건 (국내 {res['by_route'].get('KR', 0)} · "
           f"일본 {res['by_route'].get('JP', 0)})")
    if res.get('already'):
        msg += f" · 이미 수집된 주문 {res['already']}건 제외"
    if res.get('held'):
        msg += f" · ⚠️ 보류 {res['held']}건"
    if res.get('released'):
        msg += f" · 보류 해제 {res['released']}건"
    st.success(msg)
    if res.get('stopped'):
        st.error(f"⛔ 보류 {res.get('hold_total', 0)}건이 있어 중단했습니다 (QSM 배송준비 전환·출고지시 안 함). "
                 "아래 '보류'에서 해결한 뒤 '주문수집 + 출고요청서 다운로드'를 다시 누르세요.")
        return
    if res.get('ready_fail'):
        st.warning(f"QSM 배송준비 전환 실패 {res['ready_fail']}건 (성공 {res.get('ready_ok', 0)}건) — "
                   f"{res.get('ready_msg', '')}  \n실패 건은 다음 주문수집 때 전환을 다시 시도합니다.")
    elif res.get('ready_ok'):
        st.caption(f"QSM 배송준비 전환 {res['ready_ok']}건 완료")
    if res.get('ready_seen'):
        st.caption(f"QSM 에서 이미 배송준비로 바뀐 주문 {res['ready_seen']}건 확인 → 출고지시 가능")


def _auto_download(items, key):
    """작업 완료 직후 1회 자동 다운로드(브라우저가 여러 파일 다운로드 허용을 물을 수 있음)."""
    import base64
    import json

    import streamlit.components.v1 as components
    files = [{'name': n, 'b64': base64.b64encode(b).decode('ascii')} for n, b in items if b]
    if not files:
        return
    components.html(f"""<script>
(function(){{ const files = {json.dumps(files)};
  files.forEach((f, i) => setTimeout(() => {{
    const a = window.parent.document.createElement('a');
    a.href = 'data:application/octet-stream;base64,' + f.b64; a.download = f.name;
    window.parent.document.body.appendChild(a); a.click(); a.remove(); }}, i * 400)); }})();
</script>""", height=0)


def _collect_dispatch():
    """1) 주문수집/출고지시 — 버튼 한 번: 주문수집 → 출고지시 → 파일 자동 다운로드."""
    from channels.cachers_qoo10 import dispatch as D
    from channels.cachers_qoo10.collect import collect_and_save
    from qoo10 import api_client as qapi
    from qoo10 import kse_kr_client as kse
    p_kr, p_jp = D.pending('KR'), D.pending('JP')
    n_kr, n_jp = len(p_kr['ready']), len(p_jp['ready'])
    excluded = []
    for route, p in (('국내', p_kr), ('일본', p_jp)):
        for r in p['not_ready']:
            excluded.append({'출고처': route, '주문번호': r['order_no'], '사유': r.get('last_error') or 'QSM 배송준비 전환 안 됨'})
        for r in p['dup']:
            excluded.append({'출고처': route, '주문번호': r['order_no'], '사유': '이미 출고요청서에 들어간 주문(중복 방지)'})
        for r in p['held']:
            excluded.append({'출고처': route, '주문번호': r['order_no'], '사유': '보류(아래 보류에서 처리)'})
    if n_kr or n_jp or excluded:
        st.caption(f"이전 수집분 출고지시 대기: 국내 {n_kr}건 · 일본 {n_jp}건" + (f" · 제외 {len(excluded)}건" if excluded else ""))
    if n_kr or n_jp:
        with st.expander("대기 주문 보기", expanded=False):
            st.dataframe(_pending_table(p_kr, p_jp), hide_index=True, width="stretch")
    if excluded:
        with st.expander(f"⚠️ 출고지시 제외 {len(excluded)}건", expanded=False):
            st.dataframe(pd.DataFrame(excluded), hide_index=True, width="stretch")

    server = '테스트서버' if kse.load_credentials().get('use_test', True) else '실서버'
    st.caption(f"국내 KSE 배송접수 서버: {server}")
    b, _ = st.columns([2, 3])
    if b.button("🚚 주문수집 + 출고요청서 다운로드", type="primary", width="stretch", key="q10u_cd_run",
                disabled=not (qapi.has_credentials() and qapi.is_reissued_key())):
        st.session_state.pop('q10u_dp_result', None)
        with st.spinner("주문수집 중 (QSM 조회·저장·배송준비 전환)..."):
            try:
                st.session_state['q10u_col_result'] = collect_and_save()
            except Exception as ex:
                st.session_state['q10u_col_result'] = {'error': str(ex)}
        col = st.session_state['q10u_col_result']
        if 'error' not in col and not col.get('stopped'):
            try:
                with st.spinner("출고지시 중 (QSM 재확인 → KSE 접수 → 파일 생성)..."):
                    st.session_state['q10u_dp_result'] = D.run()
            except Exception as ex:
                st.session_state['q10u_dp_result'] = {'fatal': str(ex)}
            st.session_state['q10u_dp_autodl'] = True
    if st.session_state.get('q10u_col_result'):
        _collect_summary_msg(st.session_state['q10u_col_result'])
    res = st.session_state.get('q10u_dp_result')
    _dispatch_result(res)
    if res and st.session_state.pop('q10u_dp_autodl', False):
        items = []
        if (res.get('kr') or {}).get('zip'):
            items.append(res['kr']['zip'])
        if (res.get('jp') or {}).get('file'):
            items.append(res['jp']['file'])
        _auto_download(items, 'cd')
    _hold_tools()


@st.fragment
def _redownload():
    """2) 최근 출고지시 다시 받기."""
    from channels.cachers_qoo10 import dispatch as D
    batches = L.dispatch_batches()
    lab = {b['tag']: f"{b['tag'][4:6]}-{b['tag'][6:8]} {b['tag'][9:11]}:{b['tag'][11:13]} · 국내 {b['kr']} · 일본 {b['jp']}"
           for b in batches}
    with tool_row():
        tag = st.selectbox("출고지시", list(lab) or ['없음'], format_func=lambda t: lab.get(t, t),
                           key="q10u_rd_tag", label_visibility="collapsed", width=320)
        go = st.button("다시 받기", key="q10u_rd_go", disabled=not batches)
    if go:
        with st.spinner("파일 다시 만드는 중..."):
            st.session_state['q10u_rd_result'] = (tag, D.rebuild(tag))
    got = st.session_state.get('q10u_rd_result')
    if got and got[0] == tag:
        r = got[1]
        if r.get('unknown'):
            st.error(f"다원 SKU 매핑 없는 상품 {len(r['unknown'])}건 — 매핑 등록 후 다시 받기")
        with tool_row():
            if r.get('kr_zip'):
                n, d = r['kr_zip']
                st.download_button(f"📦 {n}", data=d, file_name=n, mime="application/zip", key="q10u_rd_kr")
            for i, (n, d) in enumerate(r.get('jp_files', [])):
                st.download_button(f"📥 {n}", data=d, file_name=n, key=f"q10u_rd_jp{i}",
                                   mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        if not r.get('kr_zip') and not r.get('jp_files'):
            st.caption("다시 받을 파일이 없습니다.")


def _stats_table(days: int):
    cols = ['수집날짜', '출고처', '수집', '출고지시', '배송중', '배송완료', '취소']
    rows = L.stats_by_day(days)
    if rows:
        df = pd.DataFrame(rows)
        df['route'] = df['route'].map(ROUTE_LABEL).fillna(df['route'])
        df = df.rename(columns={'route': '출고처', 'collected_date': '수집날짜', 'collected': '수집',
                                'dispatched': '출고지시', 'shipping': '배송중', 'delivered': '배송완료',
                                'cancelled': '취소'})[cols]
    else:
        df = pd.DataFrame(columns=cols)
    st.dataframe(df, hide_index=True, width="stretch")


_CH = {'KR': 'cachers_qoo10_kr', 'JP': 'qoo10_japan'}


def _hold_tools():
    """보류 해결 툴 — 주문수집/출고지시 버튼 바로 아래.
    보류 주문을 지금 매핑·택배사 선택으로 다시 판정해, 사유별로 바로 고칠 수 있는 입력을 띄운다."""
    from channels.cachers_qoo10 import classify as C
    from channels.cachers_qoo10.collect import CARRIER_CHOICES, apply_carrier_override
    from db import mapping as M
    from qoo10 import api_client as qapi
    held = [r for r in L.list_orders(statuses=[L.HOLD], include_raw=True, limit=2000)
            if isinstance(r.get('raw_json'), dict)]
    if not held:
        return
    jp_map = M.load_for_channel(_CH['JP'], active_only=True)
    kr_map = M.load_for_channel(_CH['KR'], active_only=True)
    raws = apply_carrier_override([r['raw_json'] for r in held])
    now = {it.order_no: it for it in C.classify_orders(raws, jp_map, kr_map)}
    todo = [now[r['order_no']] for r in held if r['order_no'] in now and not now[r['order_no']].auto_ok]
    n_done = len(held) - len(todo)
    st.markdown(f"**⚠️ 보류 {len(held)}건** — 아래에서 해결한 뒤 '주문수집 + 출고요청서 다운로드'를 다시 누르세요")
    if n_done:
        st.success(f"해결됨 {n_done}건" + (" — 남은 보류가 없으니 다시 누르면 진행됩니다" if not todo else ""))
    by = {}
    for it in todo:
        by.setdefault(it.flag, []).append(it)

    # 1) 택배사 없음 → 택배사 선택 (선택값으로 다시 판정)
    for it in by.get(C.NO_CARRIER, []):
        with st.container(border=True):
            st.markdown(f"**택배사 없음** · 주문 {it.order_no} · {it.product_name} / {it.option or '(옵션 없음)'}")
            with tool_row():
                v = st.selectbox("택배사", CARRIER_CHOICES, key=f"q10u_hold_car_{it.order_no}",
                                 format_func=lambda c: f"{c} ({'국내' if c == 'KSE' else '일본'})",
                                 label_visibility="collapsed", width=220)
                if st.button("택배사 저장", key=f"q10u_hold_car_save_{it.order_no}"):
                    L.set_fields([it.order_no], action='carrier_override', carrier_override=v)
                    st.rerun()

    # 2) 경로 불일치 / 매핑 충돌 → 택배사 기준 채널만 활성
    fix = {}
    for it in by.get(C.MISMATCH, []) + by.get(C.CONFLICT, []):
        fix.setdefault((it.product_name, it.option, it.carrier_route), []).append(it)
    need_sku = []
    for (name, opt, route), its in fix.items():
        target, other = _CH[route], _CH['JP' if route == 'KR' else 'KR']
        target_row = M.load_for_channel(target, active_only=False).get((name, opt))
        with st.container(border=True):
            kind = '매핑 충돌(국내·일본 둘 다 활성)' if its[0].flag == C.CONFLICT else \
                f"경로 불일치(택배사는 {ROUTE_LABEL[route]}, 매핑은 {ROUTE_LABEL['JP' if route == 'KR' else 'KR']} 활성)"
            st.markdown(f"**{kind}** · {name} / {opt or '(옵션 없음)'} · 주문 {len(its)}건")
            if target_row is None:
                st.caption(f"{ROUTE_LABEL[route]} 매핑이 없습니다 — 아래 매핑 등록에서 SKU를 입력하세요.")
                need_sku += its
            elif st.button(f"택배사 기준 → {ROUTE_LABEL[route]}만 활성으로 전환",
                           key=f"q10u_hold_fix_{abs(hash((name, opt, route)))}", type="primary"):
                ok = M.set_active(other, name, opt, False) and M.set_active(target, name, opt, True)
                if ok:
                    from channels import _db_cache
                    _db_cache.invalidate_all()
                    st.rerun()
                st.error(f"전환 실패 — {M.LAST_ERROR or 'DB 연결 확인'}")

    # 3) 매핑 없음(+ 불일치인데 택배사 쪽 매핑이 없는 상품) → SKU 매핑 등록
    need_sku += by.get(C.NEED_MAPPING, [])
    if need_sku:
        from channels._qoo10_new_mapping import render_unknown_inline_mapping
        render_unknown_inline_mapping([qapi.api_response_to_qsm_dict(it.row) for it in need_sku])


def render():
    if not L.ensure_schema():
        st.error("주문현황 테이블 준비 실패 (DB 연결 확인)")
        return
    section("주문수집/출고지시")
    subsection("1) 주문수집/출고지시")
    _collect_dispatch()
    subsection("2) 최근 출고지시 다시 받기")
    _redownload()


def _pending_table(p_kr, p_jp):
    rows = []
    for route, p in (('국내', p_kr), ('일본', p_jp)):
        for r in p['ready']:
            rows.append({'출고처': route, '주문번호': r['order_no'], '장바구니': r.get('pack_no'),
                         '상품명': r.get('product_name'), '옵션': r.get('product_option'), '수량': r.get('qty')})
    return pd.DataFrame(rows)


def _dispatch_result(res):
    if not res:
        return
    if res.get('fatal'):
        st.error(f"출고지시 중단 — {res['fatal']}")
        return
    if res.get('gone'):
        st.warning(f"QSM 에서 빠진 주문(취소 등) {len(res['gone'])}건 제외: " + ', '.join(res['gone']))
    kr, jp = res.get('kr') or {}, res.get('jp') or {}
    if kr:
        if kr.get('error'):
            st.error(f"국내: {kr['error']}")
        else:
            msg = f"국내: KSE {kr.get('server')} 접수 {len(kr['created'])}건"
            w = kr.get('waybill')
            if isinstance(w, dict) and not w.get('error') and not w.get('blocked'):
                msg += f" · QSM 송장 전송 {len(w.get('ok', []))}건" + (f" (실패 {len(w['failed'])})" if w.get('failed') else "")
            st.success(msg)
            for pack, orders, m in kr.get('invalid', []) + kr.get('failed', []):
                st.error(f"국내 접수 안 됨 — 장바구니 {pack}: {m}")
            if kr.get('unknown'):
                st.error(f"다원 SKU 매핑 없는 상품 {len(kr['unknown'])}건 — 매핑 등록 후 파일 재생성 필요")
            if kr.get('zip'):
                name, data = kr['zip']
                st.download_button(f"📦 국내 출고 파일 {name}", data=data, file_name=name, mime="application/zip",
                                   type="primary", key="q10u_dp_dl_kr")
    if jp:
        if jp.get('error'):
            st.error(f"일본: {jp['error']}")
            if jp.get('missing'):
                st.dataframe(pd.DataFrame(jp['missing'])[['상품명', '옵션정보']].drop_duplicates(),
                             hide_index=True, width="stretch")
        else:
            st.success(f"일본: 출고요청서 {len(jp['orders'])}건 (브리프 #{jp.get('brief_id')})")
            if jp.get('addr_changes'):
                with st.expander(f"주소 정제 {len(jp['addr_changes'])}건 — 업로드 전 확인", expanded=True):
                    st.dataframe(pd.DataFrame(jp['addr_changes']), hide_index=True, width="stretch")
            name, data = jp['file']
            st.download_button(f"📥 일본 출고요청서 {name}", data=data, file_name=name,
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                               type="primary", key="q10u_dp_dl_jp")
            st.caption("KSE 일본 OMS > 주문관리 > 주문업로드 (11시 마감)")


def render_reports():
    """일별 현황 · 세부 주문내역 · 정체 (출고 작업 아래). 보류 해결 툴은 주문수집/출고지시 버튼 아래(_hold_tools)."""
    _daily_section()
    _detail_section()

    stuck = L.stuck(days=2)
    if stuck:
        with st.expander(f"⏰ 2일 이상 진행 없음 {len(stuck)}건", expanded=False):
            st.dataframe(to_frame(stuck), hide_index=True, width="stretch")


@st.fragment
def _daily_section():
    """일별 현황 — 독립 구역(fragment): 여기 조회 버튼은 이 섹션만 다시 그림."""
    section("일별 현황")
    if 'q10u_stat_days_applied' not in st.session_state:
        st.session_state['q10u_stat_days_applied'] = 30
    with tool_row():
        draft = st.number_input("기간 (최근 N일)", min_value=1, max_value=365,
                                value=st.session_state['q10u_stat_days_applied'],
                                key="q10u_stat_days_input", width=180)
        if st.button("조회", key="q10u_stat_go"):
            st.session_state['q10u_stat_days_applied'] = int(draft)
    stat_days = int(st.session_state['q10u_stat_days_applied'])
    _stats_table(stat_days)


@st.fragment
def _detail_section():
    """세부 주문내역 — 독립 구역(fragment): 필터 변경은 이 섹션만 다시 그림."""
    section("세부 주문내역")
    f1, f2, f3 = st.columns([1, 3, 1])
    route = f1.selectbox("출고처", ['전체', '국내', '일본'], key="q10u_st_route")
    statuses = f2.multiselect("상태", ALL_STATUS, default=ALL_STATUS,
                              format_func=lambda s: L.STATUS_LABEL[s], key="q10u_st_status")
    days = int(f3.number_input("기간 (최근 N일)", min_value=1, max_value=365, value=30,
                               key="q10u_st_days"))
    rows = L.list_orders(route={'국내': 'KR', '일본': 'JP'}.get(route), statuses=statuses or None,
                         days=days, limit=3000, include_raw=True)
    df = to_frame(rows)
    st.dataframe(df, hide_index=True, width="stretch")
    st.caption(f"{len(df)}건")
