"""③ 국내 출고 — KSE 국내 API 배송접수 → 물류센터 전달 파일."""
import datetime

import pandas as pd
import streamlit as st

from channels.cachers_qoo10 import kr_outputs as KO
from db import qoo10_ledger as L
from qoo10 import api_client as qapi
from qoo10 import kse_kr_client as kse
from utils.timezone import kst_now, kst_today


def _recent_dispatched_raw(hours: int = 24):
    # ledger 시각은 KST naive 로 저장됨 (Cloud 서버는 UTC)
    cutoff = kst_now().replace(tzinfo=None) - datetime.timedelta(hours=hours)
    rows = L.list_orders(route='KR', statuses=[L.DISPATCHED, L.SHIPPING], days=7,
                         include_raw=True, limit=2000)
    return [r['raw_json'] for r in rows
            if r.get('dispatched_at') and r['dispatched_at'] >= cutoff and r.get('raw_json')]


def _section_ready(rows):
    """QSM 배송준비(상태 2→3) 전이 — 기존 국내 채널 기능. 새 큐텐 API ID 필요."""
    pending = [r for r in rows if '(2)' in str((r.get('raw_json') or {}).get('shippingStatus', ''))]
    st.markdown("##### 1) QSM 배송준비 전이")
    if not pending:
        st.caption("신규주문(배송요청) 상태인 국내 주문이 없습니다.")
        return
    st.caption(f"신규주문 상태 {len(pending)}건 → 배송준비로 변경. "
               "(구형 큐텐 인증키는 쓰기가 막혀 있어 새 API ID 등록 전에는 실패합니다)")
    if st.button(f"🚚 배송준비 전이 ({len(pending)}건)", key="q10u_kr_ready", width="stretch"):
        try:
            res = qapi.set_seller_check_yn(qapi.get_sak(), [r['order_no'] for r in pending],
                                           kst_today().strftime('%Y%m%d'))
            (st.success if res['ok'] else st.error)(
                f"성공 {res['count']}건 / 실패 {res['fail_order_nos'] or '없음'} ({res['msg']})")
        except Exception as ex:
            st.error(f"호출 실패: {ex}")


def _section_create(rows):
    st.markdown("##### 2) KSE 배송접수 (K번호 발급)")
    if not rows:
        st.caption("접수 대기 중인 국내 주문이 없습니다. (📊 주문현황 탭에서 주문수집 후 표시)")
        return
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
                      '점검': '; '.join(probs) or 'OK'})
    edited = st.data_editor(pd.DataFrame(table), hide_index=True, width="stretch",
                            disabled=['장바구니', '주문번호', '상품', '수량', '점검'],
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

    if not creds.get('api_key'):
        c2.button("📦 KSE 배송접수 실행", disabled=True, key="q10u_kr_run_dis", width="stretch",
                  help="사이드바에 KSE 국내 API-Key 를 등록해야 합니다.")
        return
    confirm = st.checkbox(f"{target} 에 {len(sel)}건을 실제로 배송접수합니다", key="q10u_kr_confirm")
    if c2.button("📦 KSE 배송접수 실행", type="primary", key="q10u_kr_run", width="stretch",
                 disabled=not (confirm and sel)):
        with st.spinner("KSE 배송접수 중..."):
            res = kse.create_orders([pkg for _, pkg, _ in sel])
        by_pack = {p: o for p, _, o in sel}
        ok_n = 0
        for r in res:
            orders = by_pack.get(str(r['pack_no']), [])
            if r['ok']:
                L.transition(orders, L.DISPATCHED, action='kse_create', kse_k_no=r['k_no'],
                             local_tracking_no=r['local_no'] or None, region=r['region'] or None)
                ok_n += 1
            else:
                for o in orders:
                    L.record_error(o, 'kse_create', f"{r['code']} {r['message']}")
        (st.success if ok_n == len(res) else st.warning)(f"접수 성공 {ok_n} / {len(res)}건")
        st.dataframe(pd.DataFrame(res)[['pack_no', 'ok', 'k_no', 'status_desc', 'message']].rename(
                         columns={'pack_no': '장바구니', 'ok': '성공', 'k_no': '송장번호(KSE 접수번호)',
                                  'status_desc': 'KSE 상태', 'message': '메시지'}),
                     hide_index=True, width="stretch")


def _section_outputs():
    st.markdown("##### 3) 물류센터 전달 파일")
    c1, c2, c3 = st.columns(3)
    day = c1.date_input("출고지시일", value=kst_today(), key="q10u_kr_day")
    seq = c2.number_input("차수", min_value=1, max_value=20, value=1, key="q10u_kr_seq")
    lane = c3.text_input("라벨 라인코드(L3 등)", value="", key="q10u_kr_lane",
                         help="KSE 쉽먼트 라벨 우측 상단 코드. 의미 확인 전까지 비워두거나 직접 입력.")
    rows = [r for r in L.list_orders(route='KR', statuses=[L.DISPATCHED], days=30,
                                     include_raw=True, limit=2000)
            if r.get('dispatched_at') and r['dispatched_at'].date() == day]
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
    held = L.list_orders(route='KR', statuses=[L.HOLD], limit=2000)
    if held:
        st.warning(f"⚠️ 보류 {len(held)}건은 접수 대상에서 제외됩니다 (📊 주문현황에서 확인).")
    _section_ready(rows)
    st.divider()
    _section_create(rows)
    st.divider()
    _section_outputs()
    st.divider()
    if st.toggle("KSE API 없이 기존 방식 (KSE OMS 주문내역 엑셀 업로드)", key="q10u_kr_legacy"):
        from channels.cachers_qoo10_kr.page import render_page as legacy
        legacy()
