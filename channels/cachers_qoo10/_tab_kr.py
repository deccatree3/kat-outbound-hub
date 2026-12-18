"""③ 국내 출고 — KSE 국내 API 배송접수 → 물류센터 전달 파일."""
import datetime

import pandas as pd
import streamlit as st

from channels.cachers_qoo10 import kr_outputs as KO
from channels.cachers_qoo10._ui import section
from db import qoo10_ledger as L
from qoo10 import kse_kr_client as kse
from utils.timezone import kst_now, kst_today


def _recent_dispatched_raw(hours: int = 24):
    # ledger 시각은 KST naive 로 저장됨 (Cloud 서버는 UTC)
    cutoff = kst_now().replace(tzinfo=None) - datetime.timedelta(hours=hours)
    rows = L.list_orders(route='KR', statuses=[L.DISPATCHED, L.SHIPPING], days=7,
                         include_raw=True, limit=2000)
    return [r['raw_json'] for r in rows
            if r.get('dispatched_at') and r['dispatched_at'] >= cutoff and r.get('raw_json')]


def _section_create(rows):
    section("1) KSE 배송접수 (송장번호 발급)")
    if not rows:
        st.caption("접수 대기 중인 국내 주문이 없습니다. (📊 주문현황 탭에서 주문수집 후 표시)")
        return
    from channels.cachers_qoo10.collect import ready_state
    overdue_packs = {str(r.get('pack_no') or r.get('order_no')) for r in rows if ready_state(r) == 'overdue'}
    packages = KO.build_packages(rows)
    conflicts = KO.recipient_conflicts(packages, _recent_dispatched_raw())
    table = []
    for pack, pkg, orders in packages:
        probs = kse.validate_package(pkg)
        if pack in conflicts:
            probs.append(conflicts[pack])
        table.append({'접수': not probs, '장바구니': pack, '주문번호': ', '.join(orders),
                      '상품': ' / '.join(g['OptionName'] or g['Title'] for g in pkg['GoodsList']),
                      '수량': sum(g['Qty'] for g in pkg['GoodsList']),
                      '점검': '; '.join(probs) or 'OK',
                      '비고': '⚠️ 기한경과 — 발송일 미안내·취소방지 안 됨' if pack in overdue_packs else ''})
    edited = st.data_editor(pd.DataFrame(table), hide_index=True, width="stretch",
                            disabled=['장바구니', '주문번호', '상품', '수량', '점검', '비고'],
                            key="q10u_kr_pick")
    picked = set(edited.loc[edited['접수'], '장바구니'].astype(str))
    sel = [(p, pkg, o) for p, pkg, o in packages if p in picked]

    creds = kse.load_credentials()
    target = "🧪 테스트서버" if creds.get('use_test', True) else "🚚 실서버(실제 접수)"
    st.caption(f"선택 {len(sel)}건 · 대상: {target}")

    c1, c2 = st.columns(2)
    if c1.button("🔍 미리검증 (전송 안 함)", key="q10u_kr_dry", width="stretch"):
        res = kse.create_orders([pkg for _, pkg, _ in sel], dry_run=True)
        bad = [r for r in res if not r['ok']]
        (st.error if bad else st.success)(f"검증 {len(res)}건 / 문제 {len(bad)}건")
        if bad:
            st.dataframe(pd.DataFrame(bad)[['pack_no', 'message']], hide_index=True)

    if not kse.active_key(creds):
        c2.button("📦 KSE 배송접수 실행", disabled=True, key="q10u_kr_run_dis", width="stretch",
                  help="사이드바에 선택한 서버(테스트/실서버)의 KSE 국내 API-Key 를 등록해야 합니다.")
        return
    confirm = st.checkbox(f"{target} 에 {len(sel)}건을 실제로 배송접수합니다", key="q10u_kr_confirm")
    if c2.button("📦 KSE 배송접수 실행", type="primary", key="q10u_kr_run", width="stretch",
                 disabled=not (confirm and sel)):
        from channels.cachers_qoo10.collect import exclude_gone
        try:
            with st.spinner("QSM 주문 상태 재확인 중..."):
                gone = set(exclude_gone([o for _, _, os_ in sel for o in os_]))
        except Exception as ex:
            st.error(f"QSM 재확인 실패 — 접수를 진행하지 않았습니다: {ex}")
            return
        if gone:
            st.warning(f"⚠️ QSM 신규주문·배송준비 목록에 없는 주문 {len(gone)}건(취소 등)을 접수에서 제외했습니다: "
                       + ', '.join(sorted(gone)))
            sel = [(p, pkg, os_) for p, pkg, os_ in sel if not set(os_) & gone]
        if not sel:
            return
        with st.spinner("KSE 배송접수 중..."):
            res = kse.create_orders([pkg for _, pkg, _ in sel])
        by_pack = {p: o for p, _, o in sel}
        from channels.cachers_qoo10 import qsm_sync as QS
        server_ref = QS.KSE_TEST if creds.get('use_test', True) else QS.KSE_LIVE
        ok_n, dispatched = 0, []
        for r in res:
            orders = by_pack.get(str(r['pack_no']), [])
            if r['ok']:
                L.transition(orders, L.DISPATCHED, action='kse_create', kse_k_no=r['k_no'],
                             local_tracking_no=r['local_no'] or None, region=r['region'] or None,
                             batch_ref=server_ref)
                dispatched += orders
                ok_n += 1
            else:
                for o in orders:
                    L.record_error(o, 'kse_create', f"{r['code']} {r['message']}")
        (st.success if ok_n == len(res) else st.warning)(f"접수 성공 {ok_n} / {len(res)}건")
        st.dataframe(pd.DataFrame(res)[['pack_no', 'ok', 'k_no', 'status_desc', 'message']].rename(
                         columns={'pack_no': '장바구니', 'ok': '성공', 'k_no': '송장번호(KSE 접수번호)',
                                  'status_desc': 'KSE 상태', 'message': '메시지'}),
                     hide_index=True, width="stretch")
        if dispatched:
            _send_waybills(dispatched, server_ref)


def _send_waybills(order_nos, server_ref):
    """송장번호 발급 즉시 QSM 송장 등록 (실서버 접수건만). 실패·대기 건은 cron 이 재시도."""
    from channels.cachers_qoo10 import qsm_sync as QS
    if server_ref != QS.KSE_LIVE:
        st.info("🧪 테스트서버 접수건 — QSM 송장 전송 안 함")
        return
    try:
        with st.spinner("QSM 송장 등록 중..."):
            w = QS.send_kr_waybills(order_nos)
    except Exception as ex:
        st.warning(f"QSM 송장 등록 오류 — 자동 동기화가 다시 시도합니다: {ex}")
        return
    if w['blocked']:
        st.info(f"QSM 송장 전송 보류: {w['blocked']}")
    elif w['failed']:
        st.warning(f"QSM 송장 등록 성공 {len(w['ok'])} / 실패 {len(w['failed'])}건 — 실패 건은 자동 동기화가 다시 시도합니다.")
        st.dataframe(pd.DataFrame(w['failed'], columns=['주문번호', '사유']), hide_index=True)
    else:
        st.success(f"QSM 송장 등록 {len(w['ok'])}건 완료 (배송중)")


def _section_outputs():
    section("2) 물류센터 전달 파일")
    c1, c2, c3 = st.columns(3)
    day = c1.date_input("출고지시일", value=kst_today(), key="q10u_kr_day")
    seq = c2.number_input("차수", min_value=1, max_value=20, value=1, key="q10u_kr_seq")
    lane = c3.text_input("라벨 라인코드(L3 등)", value="", key="q10u_kr_lane",
                         help="KSE 쉽먼트 라벨 우측 상단 코드. 의미 확인 전까지 비워두거나 직접 입력.")
    # 송장 즉시 전송으로 출고지시 → 배송중이 바로 되므로 배송중·배송완료도 포함 (취소 제외)
    rows = [r for r in L.list_orders(route='KR', statuses=[L.DISPATCHED, L.SHIPPING, L.DELIVERED],
                                     days=30, include_raw=True, limit=2000)
            if r.get('dispatched_at') and r['dispatched_at'].date() == day and r.get('kse_k_no')]
    if not rows:
        st.caption(f"{day} 출고지시(K번호 발급)된 국내 주문이 없습니다.")
        return
    out = KO.build_kr_outputs(rows, day, int(seq), lane)
    if out['unknown']:
        st.error(f"🆕 다원 SKU 매핑이 없는 상품 {len(out['unknown'])}건 — 매핑 등록 후 다시 열면 발주서가 생성됩니다.")
        st.dataframe(pd.DataFrame(out['unknown'])[['상품명', '옵션명']].drop_duplicates(),
                     hide_index=True)
    if out['missing_glyphs']:
        st.warning("라벨 폰트에 없는 글자가 있어 □로 찍힐 수 있습니다: "
                   + ', '.join(f"{k}: {v}" for k, v in out['missing_glyphs'].items()))
    if not out['files']:
        return
    st.caption(f"{len(rows)}개 주문 · 파일 {len(out['files'])}개")
    for name, data in out['files']:
        mime = 'application/pdf' if name.endswith('.pdf') else \
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        st.download_button(f"📥 {name}", data=data, file_name=name, mime=mime,
                           width="stretch", key=f"q10u_kr_dl_{name}")
    from channels._bulk_download import build_zip, render_zip_download_blue
    folder = f"{day.strftime('%y%m%d')}_{int(seq)}차_큐텐국내"
    render_zip_download_blue(zip_bytes=build_zip(out['files'], folder=folder),
                             fname=f"{folder}.zip", label=f"📦 ZIP 다운로드 ({len(out['files'])}개)",
                             key=f"q10u_kr_zip_{folder}")


def render():
    rows = L.list_orders(route='KR', statuses=[L.COLLECTED], include_raw=True, limit=2000)
    # 대상 = 배송준비 확인 + 발송기한 경과(전환 불가) / 그 밖의 전환 실패는 제외
    from channels.cachers_qoo10.collect import split_ready
    rows, not_ready = split_ready(rows)
    if not_ready:
        st.warning(f"⚠️ QSM 배송준비 전환에 실패한 주문 {len(not_ready)}건은 KSE 배송접수 대상에서 제외됩니다 "
                   "(취소요청 중·일시 오류 등). 다음 주문수집 때 다시 전환을 시도합니다.")
        st.dataframe(pd.DataFrame([{'주문번호': r['order_no'], '장바구니': r.get('pack_no'),
                                     '상품명': r.get('product_name'), '사유': r.get('last_error') or ''}
                                    for r in not_ready]), hide_index=True)
    held = L.list_orders(route='KR', statuses=[L.HOLD], limit=2000)
    if held:
        st.warning(f"⚠️ 보류 {len(held)}건은 접수 대상에서 제외됩니다 (📊 주문현황에서 확인).")
    _section_create(rows)
    st.divider()
    _section_outputs()
    st.divider()
    if st.toggle("KSE API 없이 기존 방식 (KSE OMS 주문내역 엑셀 업로드)", key="q10u_kr_legacy"):
        from channels.cachers_qoo10_kr.page import render_page as legacy
        legacy()
