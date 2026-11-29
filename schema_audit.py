"""静态模型体检与 DDL 落地规划。

对一组 peewee Model 做不连库的静态审计，输出可序列化的体检报告
（``audit_models``），并把结论编译成可直接交给 sqlite 执行的
``CREATE TABLE IF NOT EXISTS`` 语句（``plan_ddl``）。

风险码：

* ``no_primary_key`` —— 未显式声明主键，只剩框架隐式合成的自增 ``id``；
* ``field_name_collision`` —— 同表内字段的物理列名（``column_name``，
  含 ``db_column`` 别名）撞名；
* ``fk_without_index`` —— 外键字段既没有 ``index=True`` / ``unique=True``，
  也没有出现在模型 ``Meta.indexes`` 中。
"""

from peewee import (
    AutoField,
    BooleanField,
    Field,
    ForeignKeyField,
    IntegerField,
    Model,
    _StringField,
)

# 体检结论中风险码的固定遍历顺序，保证同一模型集合两次结果逐字节一致。
_FINDING_CODES = ("no_primary_key", "field_name_collision", "fk_without_index")

# 逻辑字段类型 -> 本规划器使用的 sqlite 亲和类型。
_TEXT_TYPES = _StringField
_INTEGER_TYPES = (IntegerField, BooleanField, ForeignKeyField)


def _validate_models(models):
    """校验入参，返回去重后（按类身份）的模型列表。"""
    if not isinstance(models, (list, tuple)):
        raise TypeError("models 必须是 Model 子类的列表/元组，得到 %r"
                        % type(models).__name__)
    seen = set()
    validated = []
    for model in models:
        if not (isinstance(model, type) and issubclass(model, Model)):
            raise TypeError("audit_models 只接受 Model 子类，得到 %r"
                            % (model,))
        if model in seen or model is Model:
            continue
        seen.add(model)
        validated.append(model)
    return validated


def _is_implicit_pk(model):
    """判断模型主键是否为框架隐式合成的自增 id。

    peewee 元类在用户未声明主键时有两条合成路径，类构造完成后没有任何
    布尔标记可直接区分隐式/显式 ``AutoField('id')``，只能依据生成机制留下
    的结构痕迹判断：

    1. 继承链路径：隐式主键是对最近基类主键的 ``deepcopy``，字段 ``_order``
       与基类主键完全一致；用户显式声明的 ``id`` 是类体里新建的实例，会拿到
       更大的全局自增计数，``_order`` 必然不同。
    2. 直接继承 Model：隐式 ``AutoField`` 在类体字段全部实例化之后才由元类
       创建，``_order`` 大于表内所有用户字段；显式声明的 id 按声明位置取号，
       不会成为严格最大（id 为唯一字段的极端写法无法事后区分，其表结构与
       隐式情形等价，按隐式处理）。
    """
    pk = model._meta.primary_key
    if not isinstance(pk, AutoField) or pk.name != "id":
        return False

    # 路径 1：沿 MRO 找最近的、自带 id 型 AutoField 主键的基类。
    for base in model.__mro__[1:]:
        if not issubclass(base, Model) or base is Model:
            continue
        base_pk = getattr(getattr(base, "_meta", None), "primary_key", None)
        if isinstance(base_pk, AutoField) and base_pk.name == "id":
            if pk._order != base_pk._order:
                # 子类在类体里重新显式声明了 id，取号必然晚于基类主键。
                return False
            # 取号与基类主键相同 => 只是继承了基类主键的 deepcopy，隐式/显性
            # 完全由基类本身决定，递归判定（基类可能是显式声明，也可能仍是
            # 隐式合成）。
            return _is_implicit_pk(base)

    # 路径 2：没有可继承的 id 型主键，隐式 id 的取号严格晚于全部用户字段。
    sibling_orders = [f._order for name, f in model._meta.fields.items()
                      if name != pk.name]
    return all(pk._order > order for order in sibling_orders)


def _indexed_field_names(model):
    """收集被 ``index`` / ``unique`` / ``Meta.indexes`` 覆盖的逻辑字段名。"""
    indexed = set()
    for field in model._meta.fields.values():
        if field.index or field.unique:
            indexed.add(field.name)

    combined = model._meta.combined
    for index in model._meta.indexes:
        # (字段名/字段列表, unique) 形式的索引声明。
        parts = index[0] if isinstance(index, (list, tuple)) else None
        if parts is None:
            continue
        for part in parts:
            if isinstance(part, str):
                field = combined.get(part)
                if field is not None:
                    indexed.add(field.name)
            elif isinstance(part, Field):
                indexed.add(part.name)
    return indexed


def _audit_one(model):
    """审计单张表，返回 (table_row, findings)。"""
    meta = model._meta
    fields = meta.fields
    table_name = meta.table_name

    # --- 主键：显式声明的单一字段主键记字段名，其余（隐式自增 id、
    # 复合主键、primary_key=False）记 None。
    primary_key = None
    if (not meta.composite_key
            and isinstance(meta.primary_key, Field)
            and not _is_implicit_pk(model)):
        primary_key = meta.primary_key.name

    table_row = {
        "table": table_name,
        "fields": sorted(fields),
        "primary_key": primary_key,
    }
    findings = []

    # --- no_primary_key：未显式声明主键、只剩框架隐式合成的自增 id。
    # primary_key=False 是显式声明"无主键"，不属于"漏写"，且这类表里不存在
    # 可指向的 id 字段，若强行挂在 "id" 上会产生悬空引用，故不在此码下报告。
    if _is_implicit_pk(model):
        findings.append({
            "code": "no_primary_key",
            "table": table_name,
            "field": meta.primary_key.name,
        })

    # --- field_name_collision：按物理列名分组，列名重复即冲突。
    by_column = {}
    for field in fields.values():
        by_column.setdefault(field.column_name, []).append(field)
    for column_name, collided in sorted(by_column.items()):
        if len(collided) > 1:
            for field in sorted(collided, key=lambda f: f.name):
                findings.append({
                    "code": "field_name_collision",
                    "table": table_name,
                    "field": field.name,
                })

    # --- fk_without_index：外键字段未被任何索引手段覆盖。
    indexed = _indexed_field_names(model)
    for field in sorted(fields.values(), key=lambda f: f.name):
        if isinstance(field, ForeignKeyField) and field.name not in indexed:
            findings.append({
                "code": "fk_without_index",
                "table": table_name,
                "field": field.name,
            })

    return table_row, findings


def audit_models(models):
    """对模型集合做静态体检。

    返回 ``{"tables", "findings", "stats"}``：``tables`` 按表名排序，
    ``findings`` 按 (code, table, field) 排序，``stats.by_code`` 按风险码
    固定顺序排列。空列表返回空三段；传入非 Model 子类抛 ``TypeError``。
    """
    validated = _validate_models(models)
    if not validated:
        return {
            "tables": [],
            "findings": [],
            "stats": {"tables": 0, "findings": 0, "by_code": {}},
        }

    rows = []
    findings = []
    for model in validated:
        table_row, model_findings = _audit_one(model)
        rows.append(table_row)
        findings.extend(model_findings)

    rows.sort(key=lambda row: row["table"])
    findings.sort(key=lambda item: (
        _FINDING_CODES.index(item["code"]),
        item["table"],
        item["field"],
    ))

    by_code = {code: 0 for code in _FINDING_CODES}
    for item in findings:
        by_code[item["code"]] += 1
    by_code = {code: count for code, count in by_code.items() if count}

    return {
        "tables": rows,
        "findings": findings,
        "stats": {
            "tables": len(rows),
            "findings": len(findings),
            "by_code": by_code,
        },
    }


def _quote(identifier):
    """用双引号包裹标识符，并转义内部双引号。"""
    return '"%s"' % identifier.replace('"', '""')


def _column_type(field):
    """逻辑字段类型映射到 sqlite 亲和类型。"""
    if isinstance(field, _TEXT_TYPES):
        return "TEXT"
    if isinstance(field, _INTEGER_TYPES):
        return "INTEGER"
    # 其余类型（浮点、十进制、blob 等）沿用 peewee 自身声明的 field_type，
    # sqlite 对类型名采取亲和匹配，不会拒绝。
    return field.field_type


def _column_sql(field):
    parts = [_quote(field.column_name), _column_type(field)]
    if not field.null:
        parts.append("NOT NULL")
    if field.primary_key:
        parts.append("PRIMARY KEY")
    return " ".join(parts)


def plan_ddl(models):
    """把模型集合编译成按表名排序的 ``CREATE TABLE IF NOT EXISTS`` 语句。

    列名取字段的 ``column_name``（含外键列），显式单一字段主键带
    ``PRIMARY KEY``，``null=False`` 带 ``NOT NULL``；字符串列映射 ``TEXT``，
    整型/布尔/外键列映射 ``INTEGER``。全程不连真库。
    """
    validated = _validate_models(models)
    statements = []
    for model in validated:
        meta = model._meta
        columns = [_column_sql(field)
                   for field in sorted(meta.fields.values(),
                                       key=lambda f: f.column_name)]

        # 复合主键无法落在单列上，编译为表级 PRIMARY KEY 约束。
        if meta.composite_key:
            key_fields = meta.get_primary_keys()
            if key_fields:
                key_cols = ", ".join(_quote(f.column_name) for f in key_fields)
                columns.append("PRIMARY KEY (%s)" % key_cols)

        statements.append(
            "CREATE TABLE IF NOT EXISTS %s (%s)"
            % (_quote(meta.table_name), ", ".join(columns))
        )

    statements.sort(key=lambda sql: sql.split('"')[1])
    return statements
