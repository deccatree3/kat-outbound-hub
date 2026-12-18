"""큐텐·KSE cron 을 '정시'에 돌리기 — Supabase pg_cron 이 GitHub 워크플로를 직접 호출.

왜: GitHub Actions 예약(schedule)은 실행 시각이 수 시간씩 밀리거나 회차가 빠진다(2026-12 실측:
17:30 예정 → 다음날 03~04시, 11/28~12/2 무실행). 그 탓에 KSE 가 당일 18~19시 송장을 붙여도
QSM 등록이 다음날이 되어 '발송지연' 판정. pg_cron 은 DB 안에서 분 단위 정시 실행 →
pg_net 으로 GitHub workflow_dispatch API 호출 → 워크플로가 즉시 실행된다.
GitHub 예약 실행은 각 워크플로에 보조(누락 메움)로 둔다. 중복 실행은 안전(각 스크립트가 멱등,
concurrency 그룹으로 겹침 방지).

그룹(GROUPS):
  kse_daily      KSE→QSM 자동 송장 등록          운영 중(기본 켜짐)
  new_order      큐텐 신규주문 알림(통합 채널)    통합 채널 운영 전 → 꺼진 채 생성
  status_sync    큐텐 배송상태 반영(통합 채널)    통합 채널 운영 전 → 꺼진 채 생성
켜기/끄기는 --enable/--disable <그룹>. --install 은 기존 작업의 켜짐/꺼짐을 바꾸지 않는다.

토큰: GitHub fine-grained token (이 저장소만, 권한 Actions: Read and write, 만료 2027-12-17).
DB Vault(gh_dispatch_token)에 암호화 보관.

사용:
  python scripts/setup_kse_dispatch_cron.py --install                 # 확장·함수·예약 생성/갱신
  python scripts/setup_kse_dispatch_cron.py --enable status_sync      # 그룹 켜기 (all = 전부)
  python scripts/setup_kse_dispatch_cron.py --disable new_order       # 그룹 끄기
  python scripts/setup_kse_dispatch_cron.py --set-token-file <파일>    # 토큰 파일 → Vault (파일은 직접 삭제)
  python scripts/setup_kse_dispatch_cron.py --test [그룹]              # 지금 1회 호출 (기본 kse_daily)
  python scripts/setup_kse_dispatch_cron.py --status                  # 예약·최근 실행·HTTP 응답
  python scripts/setup_kse_dispatch_cron.py --uninstall [그룹]         # 예약 삭제(토큰·함수 유지, 기본 전부)
환경변수: DATABASE_URL
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

REPO = 'deccatree3/kat-outbound-hub'
REF = 'main'
SECRET_NAME = 'gh_dispatch_token'

# pg_cron 은 UTC. (KST 라벨, UTC cron)
GROUPS = {
    'kse_daily': {
        'workflow': 'kse_daily.yml',
        'prefix': 'kse_daily_dispatch_',
        'default_active': True,
        'times': [
            ('1730', '30 8 * * *'),    # 17:30 KST
            ('2030', '30 11 * * *'),   # 20:30 KST
            ('2330', '30 14 * * *'),   # 23:30 KST
            ('0630', '30 21 * * *'),   # 06:30 KST (익일)
            ('0830', '30 23 * * *'),   # 08:30 KST (익일)
        ],
    },
    'new_order': {
        'workflow': 'qoo10_new_order_alert.yml',
        'prefix': 'qoo10_new_order_dispatch_',
        'default_active': False,       # 통합 채널 운영 전
        'times': [
            ('0930', '30 0 * * *'),    # 09:30 KST — 일본 출고요청 11시 마감 전
        ],
    },
    'status_sync': {
        'workflow': 'qoo10_status_sync.yml',
        'prefix': 'qoo10_status_dispatch_',
        'default_active': False,       # 통합 채널 운영 전
        'times': [
            ('0930', '30 0 * * *'),    # 09:30 KST — 신규주문 알림 때 한 번 더
            ('1200', '0 3 * * *'),     # 12:00 KST — 오전 국내 접수분 송장 재전송
            ('1500', '0 6 * * *'),     # 15:00 KST
            ('1740', '40 8 * * *'),    # 17:40 KST — 일본 송장 등록(17:30) 10분 뒤
            ('2040', '40 11 * * *'),   # 20:40 KST
            ('2340', '40 14 * * *'),   # 23:40 KST
            ('0640', '40 21 * * *'),   # 06:40 KST (익일)
            ('0840', '40 23 * * *'),   # 08:40 KST (익일)
        ],
    },
}

FUNC_SQL = f"""
CREATE OR REPLACE FUNCTION public.hub_dispatch_workflow(p_workflow text, p_ref text DEFAULT '{REF}')
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, extensions
AS $$
DECLARE
  v_token text;
  v_id bigint;
BEGIN
  SELECT decrypted_secret INTO v_token FROM vault.decrypted_secrets WHERE name = '{SECRET_NAME}' LIMIT 1;
  IF v_token IS NULL OR v_token = '' THEN
    RAISE WARNING 'hub_dispatch_workflow: Vault 에 {SECRET_NAME} 없음 — 호출 생략';
    RETURN NULL;
  END IF;
  SELECT net.http_post(
    url := 'https://api.github.com/repos/{REPO}/actions/workflows/' || p_workflow || '/dispatches',
    body := jsonb_build_object('ref', p_ref),
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || v_token,
      'Accept', 'application/vnd.github+json',
      'X-GitHub-Api-Version', '2022-11-28',
      'User-Agent', 'kat-outbound-hub-pgcron',
      'Content-Type', 'application/json'),
    timeout_milliseconds := 10000
  ) INTO v_id;
  RETURN v_id;
END;
$$;
REVOKE ALL ON FUNCTION public.hub_dispatch_workflow(text, text) FROM PUBLIC, anon, authenticated;
"""


def _conn(autocommit=True):
    from db import pg
    return pg.connect(autocommit=autocommit)


def _groups(name):
    if name in (None, 'all'):
        return list(GROUPS)
    if name not in GROUPS:
        sys.exit(f'알 수 없는 그룹: {name} (가능: {", ".join(GROUPS)}, all)')
    return [name]


def install():
    c = _conn()
    with c.cursor() as cur:
        cur.execute('CREATE EXTENSION IF NOT EXISTS pg_cron')
        cur.execute('CREATE EXTENSION IF NOT EXISTS pg_net')
        cur.execute(FUNC_SQL)
        for g, cfg in GROUPS.items():
            cur.execute('SELECT jobname, active FROM cron.job WHERE jobname LIKE %s', (cfg['prefix'] + '%',))
            existing = dict(cur.fetchall())
            # 그룹 안 기존 작업이 있으면 그 켜짐/꺼짐을 따름, 없으면 기본값
            group_active = (any(existing.values()) if existing else cfg['default_active'])
            keep = []
            for kst, expr in cfg['times']:
                name = cfg['prefix'] + kst
                keep.append(name)
                cur.execute('SELECT cron.schedule(%s, %s, %s)',
                            (name, expr, f"SELECT public.hub_dispatch_workflow('{cfg['workflow']}')"))
                job_id = cur.fetchone()[0]
                cur.execute('SELECT cron.alter_job(%s, active := %s)', (job_id, group_active))
            for name in existing:
                if name not in keep:
                    cur.execute('SELECT cron.unschedule(%s)', (name,))
            print(f"[{g}] {'켜짐' if group_active else '꺼짐'} · "
                  + ', '.join(f'{k[:2]}:{k[2:]}' for k, _ in cfg['times']) + ' KST')
    c.close()


def set_active(group, active):
    c = _conn()
    with c.cursor() as cur:
        for g in _groups(group):
            cur.execute('SELECT jobid FROM cron.job WHERE jobname LIKE %s', (GROUPS[g]['prefix'] + '%',))
            ids = [r[0] for r in cur.fetchall()]
            if not ids:
                print(f'[{g}] 예약 없음 — 먼저 --install')
                continue
            for i in ids:
                cur.execute('SELECT cron.alter_job(%s, active := %s)', (i, active))
            print(f"[{g}] {len(ids)}건 {'켬' if active else '끔'}")
    c.close()


def set_token(path):
    tok = open(path, encoding='utf-8').read().strip()
    if not tok or len(tok) < 20:
        sys.exit('토큰 파일이 비었거나 형식이 이상합니다')
    c = _conn()
    with c.cursor() as cur:
        cur.execute('SELECT id FROM vault.secrets WHERE name = %s', (SECRET_NAME,))
        row = cur.fetchone()
        if row:
            cur.execute('SELECT vault.update_secret(%s, %s)', (row[0], tok))
        else:
            cur.execute("SELECT vault.create_secret(%s, %s, %s)",
                        (tok, SECRET_NAME, 'GitHub workflow_dispatch token (kat-outbound-hub)'))
    c.close()
    print(f'토큰 저장 완료(Vault: {SECRET_NAME}, 길이 {len(tok)}). 토큰 파일은 직접 삭제하세요: {path}')


def test(group):
    g = _groups(group or 'kse_daily')[0]
    c = _conn()
    with c.cursor() as cur:
        cur.execute('SELECT public.hub_dispatch_workflow(%s)', (GROUPS[g]['workflow'],))
        rid = cur.fetchone()[0]
    print(f'[{g}] 요청 id:', rid, '— 몇 초 뒤 --status 로 응답코드 확인 (204 = 성공)')
    c.close()


def status():
    c = _conn()
    with c.cursor() as cur:
        print('[예약]')
        for g, cfg in GROUPS.items():
            cur.execute('SELECT jobname, schedule, active FROM cron.job WHERE jobname LIKE %s ORDER BY jobname',
                        (cfg['prefix'] + '%',))
            rows = cur.fetchall()
            state = ('켜짐' if all(r[2] for r in rows) else '꺼짐' if not any(r[2] for r in rows) else '일부') \
                if rows else '미설치'
            print(f'  {g} ({cfg["workflow"]}): {state} · ' + ', '.join(r[0][len(cfg['prefix']):] for r in rows))
        cur.execute('SELECT 1 FROM vault.secrets WHERE name = %s', (SECRET_NAME,))
        print('[토큰]', '등록됨' if cur.fetchone() else '미등록')
        cur.execute("""SELECT j.jobname, d.status, d.start_time AT TIME ZONE 'Asia/Seoul', left(d.return_message, 80)
                       FROM cron.job_run_details d JOIN cron.job j ON j.jobid = d.jobid
                       WHERE j.jobname LIKE ANY(%s) ORDER BY d.start_time DESC LIMIT 10""",
                    ([cfg['prefix'] + '%' for cfg in GROUPS.values()],))
        print('[최근 예약 실행 (KST)]')
        for r in cur.fetchall():
            print('  ', r)
        cur.execute("""SELECT id, status_code, left(coalesce(error_msg, content::text, ''), 120),
                              created AT TIME ZONE 'Asia/Seoul'
                       FROM net._http_response ORDER BY id DESC LIMIT 5""")
        print('[최근 HTTP 응답 (204=성공)]')
        for r in cur.fetchall():
            print('  ', r)
    c.close()


def uninstall(group):
    c = _conn()
    with c.cursor() as cur:
        for g in _groups(group):
            cur.execute('SELECT jobname FROM cron.job WHERE jobname LIKE %s', (GROUPS[g]['prefix'] + '%',))
            for (name,) in cur.fetchall():
                cur.execute('SELECT cron.unschedule(%s)', (name,))
            print(f'[{g}] 예약 삭제')
    c.close()


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--install', action='store_true')
    g.add_argument('--enable', metavar='GROUP')
    g.add_argument('--disable', metavar='GROUP')
    g.add_argument('--set-token-file')
    g.add_argument('--test', nargs='?', const='kse_daily', metavar='GROUP')
    g.add_argument('--status', action='store_true')
    g.add_argument('--uninstall', nargs='?', const='all', metavar='GROUP')
    a = ap.parse_args()
    if a.install:
        install()
    elif a.enable:
        set_active(a.enable, True)
    elif a.disable:
        set_active(a.disable, False)
    elif a.set_token_file:
        set_token(a.set_token_file)
    elif a.test:
        test(a.test)
    elif a.status:
        status()
    else:
        uninstall(a.uninstall)
