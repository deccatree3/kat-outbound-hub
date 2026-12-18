"""KSE→QSM 자동 송장 등록을 '정시'에 돌리기 — Supabase pg_cron 이 GitHub 워크플로를 직접 호출.

왜: GitHub Actions 예약(schedule)은 실행 시각이 수 시간씩 밀리거나 회차가 빠진다(2026-12 실측:
17:30 예정 → 다음날 03~04시, 11/28~12/2 무실행). 그 탓에 KSE 가 당일 18~19시 송장을 붙여도
QSM 등록이 다음날이 되어 '발송지연' 판정. pg_cron 은 DB 안에서 분 단위 정시 실행 →
pg_net 으로 GitHub workflow_dispatch API 호출 → kse_daily.yml 이 즉시 실행된다.
GitHub 예약 실행은 그대로 두어 보조(누락 메움)로 쓴다. 중복 실행은 안전(이미 배송중이면 건너뜀,
concurrency 그룹으로 겹침 방지).

토큰: GitHub fine-grained token (이 저장소만, 권한 Actions: Read and write). DB Vault 에 암호화 보관.

사용:
  python scripts/setup_kse_dispatch_cron.py --install                 # 확장·함수·예약 생성/갱신
  python scripts/setup_kse_dispatch_cron.py --set-token-file <파일>    # 토큰 파일 → Vault (파일은 직접 삭제)
  python scripts/setup_kse_dispatch_cron.py --test                    # 지금 1회 호출 (Actions 에 실행 생기는지 확인)
  python scripts/setup_kse_dispatch_cron.py --status                  # 예약·최근 실행·HTTP 응답
  python scripts/setup_kse_dispatch_cron.py --uninstall               # 예약 삭제(토큰·함수는 유지)
환경변수: DATABASE_URL
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

REPO = 'deccatree3/kat-outbound-hub'
WORKFLOW = 'kse_daily.yml'
REF = 'main'
SECRET_NAME = 'gh_dispatch_token'
JOB_PREFIX = 'kse_daily_dispatch_'

# pg_cron 은 UTC. (KST 시각, UTC cron)
SCHEDULES = [
    ('1730', '30 8 * * *'),    # 17:30 KST
    ('2030', '30 11 * * *'),   # 20:30 KST
    ('2330', '30 14 * * *'),   # 23:30 KST
    ('0630', '30 21 * * *'),   # 06:30 KST (익일)
    ('0830', '30 23 * * *'),   # 08:30 KST (익일)
]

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


def install():
    c = _conn()
    with c.cursor() as cur:
        cur.execute('CREATE EXTENSION IF NOT EXISTS pg_cron')
        cur.execute('CREATE EXTENSION IF NOT EXISTS pg_net')
        cur.execute(FUNC_SQL)
        for kst, expr in SCHEDULES:
            # cron.schedule(name, ...) 은 같은 이름이면 갱신
            cur.execute("SELECT cron.schedule(%s, %s, %s)",
                        (JOB_PREFIX + kst, expr, f"SELECT public.hub_dispatch_workflow('{WORKFLOW}')"))
        keep = [JOB_PREFIX + k for k, _ in SCHEDULES]
        cur.execute("SELECT jobname FROM cron.job WHERE jobname LIKE %s", (JOB_PREFIX + '%',))
        for (name,) in cur.fetchall():
            if name not in keep:
                cur.execute('SELECT cron.unschedule(%s)', (name,))
    c.close()
    print('설치/갱신 완료:', ', '.join(f'{k[:2]}:{k[2:]} KST' for k, _ in SCHEDULES))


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


def test():
    c = _conn()
    with c.cursor() as cur:
        cur.execute(f"SELECT public.hub_dispatch_workflow('{WORKFLOW}')")
        rid = cur.fetchone()[0]
    print('요청 id:', rid, '— 몇 초 뒤 --status 로 응답코드 확인 (204 = 성공)')
    c.close()


def status():
    c = _conn()
    with c.cursor() as cur:
        cur.execute("SELECT jobname, schedule, active FROM cron.job WHERE jobname LIKE %s ORDER BY jobname",
                    (JOB_PREFIX + '%',))
        print('[예약]')
        for r in cur.fetchall():
            print('  ', r)
        cur.execute("SELECT 1 FROM vault.secrets WHERE name = %s", (SECRET_NAME,))
        print('[토큰]', '등록됨' if cur.fetchone() else '미등록')
        cur.execute("""SELECT j.jobname, d.status, d.start_time AT TIME ZONE 'Asia/Seoul', left(d.return_message, 80)
                       FROM cron.job_run_details d JOIN cron.job j ON j.jobid = d.jobid
                       WHERE j.jobname LIKE %s ORDER BY d.start_time DESC LIMIT 10""", (JOB_PREFIX + '%',))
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


def uninstall():
    c = _conn()
    with c.cursor() as cur:
        cur.execute("SELECT jobname FROM cron.job WHERE jobname LIKE %s", (JOB_PREFIX + '%',))
        for (name,) in cur.fetchall():
            cur.execute('SELECT cron.unschedule(%s)', (name,))
    c.close()
    print('예약 삭제 완료')


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--install', action='store_true')
    g.add_argument('--set-token-file')
    g.add_argument('--test', action='store_true')
    g.add_argument('--status', action='store_true')
    g.add_argument('--uninstall', action='store_true')
    a = ap.parse_args()
    if a.install:
        install()
    elif a.set_token_file:
        set_token(a.set_token_file)
    elif a.test:
        test()
    elif a.status:
        status()
    else:
        uninstall()
