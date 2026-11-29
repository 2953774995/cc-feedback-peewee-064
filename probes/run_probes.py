#!/usr/bin/env python3
"""验收探针：peewee.schema_audit.audit_models"""
import sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
RESULTS = []
def check(name):
    def deco(fn):
        RESULTS.append((name, fn)); return fn
    return deco

def build_models():
    from peewee import (Model, SqliteDatabase, CharField, IntegerField,
                        ForeignKeyField, AutoField)
    db = SqliteDatabase(":memory:")
    class Base(Model):
        class Meta:
            database = db
    class NoPk(Base):
        name = CharField()
    class Good(Base):
        key = IntegerField(primary_key=True)
        name = CharField()
    class FkNoIndex(Base):
        ref = ForeignKeyField(Good, backref="refs", index=False)
    class Collide(Base):
        a = CharField(db_column="same")
        b = CharField(db_column="same")
    return [NoPk, Good, FkNoIndex, Collide]

@check("返回三段结构")
def c1():
    from schema_audit import audit_models
    out = audit_models(build_models())
    assert set(out) == {"tables", "findings", "stats"}, out.keys()

@check("tables 字段与排序")
def c2():
    from schema_audit import audit_models
    rows = audit_models(build_models())["tables"]
    assert all(set(r) == {"table", "fields", "primary_key"} for r in rows)
    assert [r["table"] for r in rows] == sorted(r["table"] for r in rows)
    assert all(r["fields"] == sorted(r["fields"]) for r in rows)
    good = [r for r in rows if r["table"] == "good"][0]
    nopk = [r for r in rows if r["table"] == "nopk"][0]
    assert good["primary_key"] == "key"
    assert nopk["primary_key"] is None

@check("三类风险码")
def c3():
    from schema_audit import audit_models
    out = audit_models(build_models())
    codes = {f["code"] for f in out["findings"]}
    for code in ("no_primary_key", "fk_without_index", "field_name_collision"):
        assert code in codes, (code, codes)
    assert all({"code", "table", "field"} <= set(f) for f in out["findings"])
    fk = [f for f in out["findings"] if f["code"] == "fk_without_index"][0]
    assert fk["table"] == "fknoindex" and fk["field"] == "ref", fk

@check("stats 自洽")
def c4():
    from schema_audit import audit_models
    out = audit_models(build_models()); st = out["stats"]
    assert set(st) >= {"tables", "findings", "by_code"}
    assert st["tables"] == len(out["tables"])
    assert sum(st["by_code"].values()) == len(out["findings"])

@check("空输入与类型校验")
def c5():
    from schema_audit import audit_models
    assert audit_models([]) == {"tables": [], "findings": [],
                                "stats": {"tables": 0, "findings": 0, "by_code": {}}}
    try:
        audit_models([object])
    except TypeError:
        pass
    else:
        raise AssertionError("非 Model 子类未抛 TypeError")

@check("幂等且 50 个模型 0.3 秒内")
def c6():
    from peewee import Model, SqliteDatabase, CharField
    from schema_audit import audit_models
    db = SqliteDatabase(":memory:")
    class Base(Model):
        class Meta:
            database = db
    models = [type(f"M{i}", (Base,), {"name": CharField()}) for i in range(50)]
    t = time.time(); out = audit_models(models); dt = time.time() - t
    assert dt < 0.3, dt
    assert out == audit_models(models)
    assert out["stats"]["tables"] == 50

@check("生成 DDL 语句")
def c7():
    from schema_audit import plan_ddl
    sqls = plan_ddl(build_models())
    assert isinstance(sqls, list) and len(sqls) == 4
    assert all(s.startswith("CREATE TABLE IF NOT EXISTS ") for s in sqls), sqls
    assert sqls == sorted(sqls, key=lambda x: x.split('"')[1])
    good = [s for s in sqls if '"good"' in s][0]
    assert "INTEGER" in good and "PRIMARY KEY" in good, good
    assert "TEXT" in good

@check("DDL 在 sqlite 中可执行且列名一致")
def c8():
    import sqlite3
    from schema_audit import plan_ddl
    models = build_models()
    db = sqlite3.connect(":memory:")
    skipped = []
    for sql in plan_ddl(models):
        try:
            db.execute(sql)
        except sqlite3.OperationalError as exc:
            assert "duplicate column" in str(exc), exc
            skipped.append(sql)
    checked = 0
    for m in models:
        names = {f.column_name for f in m._meta.fields.values()}
        if len(names) != len(m._meta.fields):
            continue
        cols = {r[1] for r in db.execute("PRAGMA table_info(%s)" % m._meta.table_name)}
        assert cols == names, (m._meta.table_name, cols, names)
        checked += 1
    assert checked == 3 and len(skipped) == 1, (checked, skipped)

def main():
    ok = 0
    for name, fn in RESULTS:
        try:
            fn(); print(f"  PASS  {name}"); ok += 1
        except Exception as e:
            print(f"  FAIL  {name}: {type(e).__name__}: {e}")
    print(f"\n探针结果：{ok}/{len(RESULTS)}")
    return 0 if ok == len(RESULTS) else 1
if __name__ == "__main__":
    sys.exit(main())
