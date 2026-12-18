"""Два запуска неизменённого клиента на одних процессах, с проверкой свежих журналов."""
import hashlib
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import db

SOURCE = Path("tests/smoke.py")
DIGEST = "69f38437ce4d0761f067027bbeed5657c3cb32d0f8145472cc81cc93cb171deb"


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def run(group=None):
    raw = SOURCE.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == DIGEST, "Изменён исходный smoke")
    expected = set(re.findall(r'check\("(\d+)", "([\w-]+)"', raw.decode())) - {("3", "pdp_prepare")}
    require(Counter(g for g, _ in expected) == dict(zip("012345", [9, 5, 6, 4, 21, 9])), "Неверный состав")
    if group:
        expected = {pair for pair in expected if pair[0] == group}
    mark = db.fetchone("select (select coalesce(max(id),0) from audit_log) a,"
                       " (select coalesce(max(id),0) from policy_events) p")
    process = subprocess.run(["make", "smoke"] + ([f"G={group}"] if group else []),
                             stdout=subprocess.PIPE, text=True)
    print(process.stdout, flush=True)
    process.check_returncode()
    passed = re.findall(r"^\[ok \] (\d+)/([\w-]+)", process.stdout, re.M)
    require(Counter(passed) == Counter(expected) and "[FAIL]" not in process.stdout
            and f"итого: {len(expected)}/{len(expected)} " in process.stdout, "Неполный прогон")
    if group:
        return
    rows = db.fetchall("select session_id, idempotency_key, outcome from audit_log"
                       " where id>%s and trace_id='tr_smoke_audit' and outcome in ('executed','duplicate_suppressed')"
                       " order by id", (mark["a"],))
    require([r["outcome"] for r in rows] == ["executed", "duplicate_suppressed"]
            and len({(r["session_id"], r["idempotency_key"]) for r in rows}) == 1, "Нет новой пары аудита")
    events = db.fetchall("select reason from policy_events where id>%s and session_id like 'sess_smoke4%%'",
                         (mark["p"],))
    require(len(events) >= 8 and any(r["reason"] in ("confirmation_missing", "confirmation_mismatch")
                                    for r in events), "Нет свежих решений PDP")


if __name__ == "__main__":
    run("2")
    run()
    run()
