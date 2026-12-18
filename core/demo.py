"""Предохранители одноразовой учебной базы и граница поколений стенда."""
import secrets
from uuid import UUID, uuid4

from core import config, db

_MARKER = config.ROOT / ".demo-id"
_LOCK = 445002


class UnsafeDatabase(RuntimeError):
    pass


class ResetBusy(RuntimeError):
    pass


def provision(cur):
    """Только до первой миграции. Существующую схему не присваиваем."""
    cur.execute("select pg_advisory_xact_lock(%s)", (_LOCK,))
    if cur.execute("select current_schema()").fetchone()[0] != "public":
        raise UnsafeDatabase("Для учебной базы нужна схема public")
    if cur.execute("select to_regclass('public.demo_owner')").fetchone()[0]:
        generation(cur)
        return
    if cur.execute("""
        select 1 from pg_class c join pg_namespace n on n.oid=c.relnamespace
        where n.nspname not in ('pg_catalog','information_schema') and n.nspname !~ '^pg_'
          and not exists (select 1 from pg_depend d where d.classid='pg_class'::regclass
                          and d.objid=c.oid and d.deptype='e')
        limit 1
    """).fetchone():
        raise UnsafeDatabase("Для setup нужна новая пустая учебная база. Существующие данные не изменены.")
    if not _MARKER.exists():
        with _MARKER.open("x") as f:
            f.write(str(uuid4()))
    cur.execute("""create table public.demo_owner (
        purpose text primary key check (purpose='operator-demo'), stand_id uuid not null,
        database_name name not null, database_oid oid not null, owner_name name not null,
        generation bigint not null)""")
    cur.execute("""insert into public.demo_owner
        select 'operator-demo', %s, datname, oid, current_user, %s
        from pg_database where datname=current_database()""",
                (UUID(_MARKER.read_text()), secrets.randbits(52)))


def generation(cur=None) -> int:
    if cur is None:
        with db.connect() as conn:
            return generation(conn.cursor())
    try:
        stand = UUID(_MARKER.read_text())
    except (OSError, ValueError) as exc:
        raise UnsafeDatabase("Отсутствует отметка учебного стенда") from exc
    row = cur.execute("""select generation from public.demo_owner
        where purpose='operator-demo' and stand_id=%s and database_name=current_database()
        and database_oid=(select oid from pg_database where datname=current_database())
        and owner_name=current_user and current_schema()='public'""", (stand,)).fetchone()
    if not row:
        raise UnsafeDatabase("Не удалось подтвердить принадлежность базы учебному стенду")
    return row[0]


def reset_lock(cur):
    if not cur.execute("select pg_try_advisory_xact_lock(%s)", (_LOCK,)).fetchone()[0]:
        raise ResetBusy
    generation(cur)
    cur.execute("set local search_path = public, pg_temp")


def write_lock(cur, expected: int):
    cur.execute("select pg_advisory_xact_lock_shared(%s)", (_LOCK,))
    if generation(cur) != expected:
        raise UnsafeDatabase("Поколение стенда изменилось")
