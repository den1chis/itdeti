"""Deploy of the calendar subscription feed (migration 017) to production. Reuses every step of
scripts/deploy_night6.py (the same checks, backup, rollback) with migration 017 instead of 016:

    python scripts/deploy_calendar_feed.py --prod                 # all steps, in order
    python scripts/deploy_calendar_feed.py --prod --from-step 4   # continue after a stop

Steps:
  1  prod_ops preflight + counts + finance control sums (saved to the backup folder)
  2  prod_ops backup (full JSON copy of every table)
  3  prod_ops migrate 017_calendar_feed.sql, postcheck 017, counts and finance sums compared with step 1
  4  itdeti: push lms-mvp, merge --no-ff into main, push main, wait for the new /health version on Render
  5  server smoke test (all checks of night 6 + the new feed routes: closed without a token, a made-up feed
     link is 404); on failure the server merge is reverted (the migration stays: the old code ignores the table)
  6  itdetiWeb: push, merge, push main, wait for GitHub Pages; calendar-feed.js is there, every file answers 200
  7  prod_ops counts and finance sums compared with step 1 again
The student site (itdetiLearn) is not touched."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import deploy_night6 as d6  # noqa: E402

d6.MIGRATION = "017_calendar_feed.sql"
d6.MIGRATION_NUMBER = "017"
d6.COUNTS_FILE = d6.BACKUP_DIR / "counts_calendar_feed_before.json"
d6.FINANCE_FILE = d6.BACKUP_DIR / "finance_calendar_feed_before.json"
d6.STATE_FILE = d6.BACKUP_DIR / "deploy_calendar_feed_state.json"
d6.MERGE_MESSAGE = {
    "itdeti": "Merge lms-mvp: calendar subscription feed (ICS, migration 017)",
    "itdetiWeb": "Merge lms-mvp: «Подписка на календарь» on the schedule page",
}

FEED_ROUTES = [("GET", "/schedule/feed"), ("POST", "/schedule/feed"), ("DELETE", "/schedule/feed")]
_night6_smoke = d6.night6_smoke


def feed_smoke(client, check) -> None:
    _night6_smoke(client, check)
    d6.say("  --- подписка на календарь ---")
    for method, path in FEED_ROUTES:
        code = client.request(method, d6.API + path).status_code
        check(f"{method} {path} без токена -> 401/403", code in (401, 403), code)
        code = client.request(method, d6.API + path, headers={"Authorization": "Bearer not-a-token"}).status_code
        check(f"{method} {path} с неверным токеном -> 401", code == 401, code)
    r = client.get(f"{d6.API}/schedule/feed/{'x' * 43}.ics")
    check("GET /schedule/feed/<выдуманный>.ics -> 404", r.status_code == 404, r.status_code)
    for path in ("/schedule/week", "/schedule/upcoming"):  # old schedule routes stay closed
        code = client.get(d6.API + path).status_code
        check(f"GET {path} без токена -> 401/403 (старый маршрут не открылся)", code in (401, 403), code)


d6.night6_smoke = feed_smoke


def step_web():
    d6.step6()
    version = d6.page_version("itdetiWeb", "app.html")
    script = d6.wait_for_pages(f"{d6.CRM}/calendar-feed.js?v={version}", "/schedule/feed")
    if "calendarFeedOpen" not in script:
        raise d6.Stop("calendar-feed.js на Pages без кнопки подписки")


STEPS = [
    (1, "preflight, counts, контрольные суммы финансов", d6.step1),
    (2, "бэкап", d6.step2),
    (3, "миграция 017, postcheck, counts, контрольные суммы финансов", d6.step3),
    (4, "сервер: слияние, push, ожидание деплоя", d6.step4),
    (5, "смоук сервера (откат при провале)", d6.step5),
    (6, "CRM: слияние, push, GitHub Pages", step_web),
    (7, "counts и контрольные суммы после выкладки", d6.step8),
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prod", action="store_true", help="обязательный флаг: скрипт меняет прод")
    parser.add_argument("--from-step", type=int, default=1)
    args = parser.parse_args()
    if not args.prod:
        d6.say("ОТКАЗ: это выкладка на прод; запускать с флагом --prod")
        return 2
    problems = []
    for repo in ("itdeti", "itdetiWeb"):
        cwd = d6.WORKSPACE / repo
        try:
            if d6.sh(["git", "status", "--porcelain"], cwd):
                problems.append(f"{repo}: есть незакоммиченные изменения")
            if d6.sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd) != "lms-mvp":
                problems.append(f"{repo}: текущая ветка не lms-mvp")
        except d6.Stop as stop:
            problems.append(f"{repo}: {stop}")
    if problems:
        d6.say("ОТКАЗ до начала выкладки:\n  " + "\n  ".join(problems))
        return 2
    for number, title, fn in STEPS:
        if number < args.from_step:
            continue
        d6.say(f"\n=== Шаг {number}: {title} ===")
        try:
            fn()
        except Exception as error:
            reason = str(error) if isinstance(error, d6.Stop) else f"непредвиденная ошибка {type(error).__name__}: {str(error)[:300]}"
            d6.say(f"\nСТОП на шаге {number}: {reason}")
            d6.say(f"После устранения причины: python scripts/deploy_calendar_feed.py --prod --from-step {number}")
            return 1
    d6.say("\nВыкладка завершена. Откат и аварийные действия: docs/RUNBOOK_EMERGENCY.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
