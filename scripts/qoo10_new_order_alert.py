"""큐텐 신규주문 알림 (매일 09:30 KST 목표) — 수집(저장) 없이 개수만 Slack 으로.

왜 수집하지 않나: 휴일에 자동 수집하면 주문수집일이 찍혀 지연처럼 보인다. 그래서 개수만 알리고
수집은 운영자가 대시보드에서 한다. 일본 출고는 KSE 일본 출고요청서 마감(11시) 전에 작업해야 해서
오전에 알린다.

Slack: 🟡 큐텐 신규주문 5건 (일본 3 · 국내 2) / 🟢 큐텐 신규주문 없음 / 🔴 조회 실패
GitHub Actions 예약 실행은 지연·누락될 수 있어 여러 번 돌리고, 그날 첫 성공 1회만 보낸다
(DB hub_alert_log 에 발송일 기록).

사용:
  python scripts/qoo10_new_order_alert.py            # 실행(오늘 이미 보냈으면 건너뜀)
  python scripts/qoo10_new_order_alert.py --dry-run  # 메시지만 출력, 발송·기록 안 함
  python scripts/qoo10_new_order_alert.py --force    # 오늘 보냈어도 다시 발송
환경변수: DATABASE_URL, QOO10_API_KEY(…), SLACK_WEBHOOK_URL
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import requests  # noqa: E402

ALERT_KEY = 'qoo10_new_order_0930'
LOG_DDL = """
CREATE TABLE IF NOT EXISTS hub_alert_log (
    alert_key TEXT NOT NULL,
    sent_on   DATE NOT NULL,
    sent_at   TIMESTAMP DEFAULT (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Seoul'),
    message   TEXT,
    PRIMARY KEY (alert_key, sent_on)
)
"""


def count_new_orders() -> dict:
    """QSM 신규주문(상태 2) 중 대시보드에 아직 수집 안 된 주문 개수 — 택배사 기준 국내/일본.
    (수집했지만 QSM 배송준비 전환이 실패해 신규주문으로 남은 건은 제외)"""
    from channels.cachers_qoo10.collect import fetch_qsm_orders, already_collected
    from channels.cachers_qoo10.classify import carrier_route, KR, JP
    rows = fetch_qsm_orders(stats=('2',))
    try:
        prev = already_collected([str(r.get('orderNo')) for r in rows])
    except Exception:
        prev = {}
    rows = [r for r in rows if str(r.get('orderNo')) not in prev]
    c = {'total': len(rows), KR: 0, JP: 0, 'unknown': 0}
    for r in rows:
        route = carrier_route(r.get('DeliveryCompany') or '')
        c[route if route in (KR, JP) else 'unknown'] += 1
    return c


def build_message(c: dict = None, error: str = None) -> dict:
    """Slack payload (attachments, 기존 동기화 알림과 같은 형식)."""
    if error:
        return {'attachments': [{'color': 'danger', 'title': '🔴 큐텐 신규주문 조회 실패',
                                 'text': error[:500], 'footer': 'kat-outbound-hub'}]}
    if not c['total']:
        return {'attachments': [{'color': 'good', 'title': '🟢 큐텐 신규주문 없음',
                                 'footer': 'kat-outbound-hub'}]}
    title = f"🟡 큐텐 신규주문 {c['total']}건 (일본 {c['JP']} · 국내 {c['KR']})"
    if c.get('unknown'):
        title += f" · 택배사 미지정 {c['unknown']}"
    return {'attachments': [{'color': 'warning', 'title': title, 'footer': 'kat-outbound-hub'}]}


def _today():
    from utils.timezone import kst_today
    return kst_today()


def already_sent() -> bool:
    from db import pg
    conn = pg.connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.hub_alert_log')")
            if cur.fetchone()[0] is None:
                return False
            cur.execute("SELECT 1 FROM hub_alert_log WHERE alert_key = %s AND sent_on = %s",
                        (ALERT_KEY, _today()))
            return cur.fetchone() is not None
    finally:
        conn.close()


def mark_sent(text: str) -> None:
    from db import pg
    conn = pg.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(LOG_DDL)
            cur.execute("""INSERT INTO hub_alert_log (alert_key, sent_on, message) VALUES (%s, %s, %s)
                           ON CONFLICT (alert_key, sent_on) DO UPDATE SET sent_at = EXCLUDED.sent_at,
                           message = EXCLUDED.message""", (ALERT_KEY, _today(), text))
        conn.commit()
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--force', action='store_true')
    a = ap.parse_args(argv)

    from qoo10 import api_client as qapi
    if not qapi.is_reissued_key():
        print('큐텐 API 가 재발급 키(새 API ID)가 아님 — 운영 대기, 건너뜀')
        return 0
    if not a.dry_run and not a.force and already_sent():
        print('오늘 이미 발송됨 — 건너뜀')
        return 0
    try:
        payload = build_message(count_new_orders())
        failed = False
    except Exception as ex:
        payload = build_message(error=f'{type(ex).__name__}: {ex}')
        failed = True
    title = payload['attachments'][0]['title']
    print(title)
    if a.dry_run:
        return 1 if failed else 0

    hook = os.environ.get('SLACK_WEBHOOK_URL')
    if not hook:
        print('SLACK_WEBHOOK_URL 없음', file=sys.stderr)
        return 1
    r = requests.post(hook, json=payload, timeout=10)
    if r.status_code >= 300:
        print(f'Slack 전송 실패 {r.status_code} {r.text[:200]}', file=sys.stderr)
        return 1
    if not failed:
        mark_sent(title)   # 조회 실패 알림은 기록 안 함 → 다음 회차가 재시도
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
