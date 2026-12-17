"""큐텐 배송상태 반영 (통합 채널 ledger) — QSM 배송중(4)·배송완료(5)를 읽어 대시보드 상태를 맞춘다.

읽기만 한다(QSM 쓰기 없음). ledger 에 있는 진행 중 주문만 갱신하고 새 주문은 넣지 않는다.
국내·일본 공통 — 기존 일본 채널·자동 송장등록(kse_auto_sync)으로 처리된 주문도 QSM 상태로 맞춰진다.
상태는 앞으로만 진행(qoo10_ledger.transition) → 여러 번 돌아도 안전.

새 큐텐 API ID(재발급 키)일 때만 운영. 구형 키면 아무것도 하지 않고 종료.
취소 반영은 미구현(QSM 클레임 조회 확인 후 추가).

사용:  python scripts/qoo10_status_sync.py [--dry-run]
환경변수: DATABASE_URL, QOO10_API_KEY(…)
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)



def plan_updates(ledger_rows, shipping_rows, delivered_rows):
    """ledger 진행 중 주문 × QSM 상태 → [(order_no, to_status, fields)]  (순수 함수)."""
    from db import qoo10_ledger as L
    ship = {str(o.get('orderNo')): o for o in shipping_rows}
    done = {str(o.get('orderNo')): o for o in delivered_rows}
    out = []
    for r in ledger_rows:
        no, cur = str(r['order_no']), r['status']
        q = done.get(no)
        to = L.DELIVERED if q else None
        if q is None:
            q = ship.get(no)
            to = L.SHIPPING if q else None
        if q is None:
            continue
        fields = {'qsm_stat': '5' if to == L.DELIVERED else '4'}
        if q.get('TrackingNo'):
            fields['waybill'] = str(q['TrackingNo'])
        if q.get('DeliveryCompany'):
            fields['shipping_corp'] = str(q['DeliveryCompany'])
        if to == cur:
            if fields.get('waybill') and not r.get('waybill'):
                out.append((no, None, fields))      # 상태 그대로, 송장만 보충
            continue
        if L.can_transition(cur, to):
            out.append((no, to, fields))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)

    from qoo10 import api_client as qapi
    if not qapi.is_reissued_key():
        print('큐텐 API 가 재발급 키(새 API ID)가 아님 — 운영 대기, 건너뜀')
        return 0

    from db import qoo10_ledger as L
    from channels.cachers_qoo10.collect import fetch_qsm_orders
    ledger_rows = L.list_orders(statuses=[L.COLLECTED, L.HOLD, L.DISPATCHED, L.SHIPPING], limit=20000)
    if not ledger_rows:
        print('진행 중 주문 없음')
        return 0
    shipping = fetch_qsm_orders(stats=('4',))
    delivered = fetch_qsm_orders(stats=('5',))
    plan = plan_updates(ledger_rows, shipping, delivered)

    n = {'SHIPPING': 0, 'DELIVERED': 0, 'waybill_only': 0}
    for no, to, fields in plan:
        if a.dry_run:
            print(f'[dry-run] {no}: → {to or "(송장 보충)"} {fields}')
            continue
        if to is None:
            L.set_fields([no], action='qsm_sync', **fields)
            n['waybill_only'] += 1
        elif L.transition([no], to, action='qsm_sync', **fields)['moved']:
            n[to] += 1
    print(f'진행 중 {len(ledger_rows)}건 / QSM 배송중 {len(shipping)} · 배송완료 {len(delivered)} → '
          f'반영 예정 {len(plan)}건' + ('' if a.dry_run else f' (배송중 {n["SHIPPING"]} · 배송완료 '
                                          f'{n["DELIVERED"]} · 송장보충 {n["waybill_only"]})'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
