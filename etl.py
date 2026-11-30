import argparse
import csv
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent
SYSTEMS = ("FO1", "FO2", "BO1", "BO2")
DETAILS = {"BO1_portfolio": "BO1", "BO2_cashflows": "BO2"}
FILES = SYSTEMS + tuple(DETAILS)
KEYS = {s: s.lower() + "_deal_id" for s in SYSTEMS}
REFS = {"FO2": ("fo1_deal_id", "FO1"), "BO1": ("fo2_deal_id", "FO2"), "BO2": ("fo2_deal_id", "FO2")}
NUM = {"amount", "volume_amount", "price", "quantity"}
REQUIRED = {
    "FO1": ("deal_no", "amount", "currency", "trade_date", "maturity_date", "counterparty_inn"),
    "FO2": ("deal_no", "amount", "trade_date", "maturity_date", "counterparty_inn", "leg", "deal_type"),
    "BO1": ("deal_no", "amount", "currency", "trade_date", "maturity_date", "counterparty_inn", "leg", "account_no"),
    "BO2": ("deal_no", "volume_amount", "currency", "trade_date", "maturity_date", "counterparty_inn", "leg", "account_no"),
    "BO1_portfolio": ("quantity", "price", "currency"),
    "BO2_cashflows": ("cashflow_date", "amount", "currency", "leg"),
}
MESSAGES = {
    "missing": "В источнике отсутствует атрибут. Уточните значение у владельца данных.",
    "format": "Формат значения отличается от ожидаемого. Восстановите значение по первоисточнику.",
    "duplicate": "Локальный ключ повторяется. Связь по этому ключу блокируется.",
    "broken_ref": "Ссылка отсутствует в целевой таблице. Возможна ошибка выгрузки или ключа.",
    "global_conflict": "Global ID указывает на другую сделку или не совпадает с FO1. Нужна сверка.",
    "ambiguous": "По ключам или атрибутам найдено несколько возможных сделок.",
    "unmatched": "Данных недостаточно для однозначного сопоставления.",
    "no_fo2": "У сделки FO1 нет подтверждённой записи FO2.",
    "no_back": "Ни одна запись BO1 или BO2 не подтверждена. Проверьте ссылки в источниках BO.",
    "partial_back": "У компонента FO2 нет собственной записи BO. Проверьте, предусмотрен ли для него отдельный или общий учёт.",
    "reverse_ref": "Ссылка FO1 на FO2 расходится с итоговым соответствием.",
    "detail_ref": "Реквизиты компонента расходятся с родительской записью.",
    "mismatch": "Атрибут расходится с записью по подтверждённой ссылке. Возможны различия учёта или ошибка источника.",
}

def clean(field, raw):
    value = " ".join(raw.strip().split())
    if not value:
        return ""
    if field == "global_id":
        value = re.sub(r"^GID[-: ]*", "", value.upper())
        if not re.fullmatch(r"[0-9A-F]{8}", value):
            raise ValueError(field)
        return "GID-" + value
    if field == "deal_no":
        value = re.sub(r"[\s-]", "", value.upper())
        if not re.fullmatch(r"D[0-9]+", value):
            raise ValueError(field)
        return value
    if field in NUM:
        try:
            number = Decimal(re.sub(r"\s", "", value).replace(",", "."))
        except InvalidOperation as exc:
            raise ValueError(field) from exc
        if not number.is_finite():
            raise ValueError(field)
        return format(number, "f")
    if field.endswith("_date"):
        return date.fromisoformat(value).isoformat()
    if field == "currency" and not re.fullmatch("[A-Z]{3}", value.upper()):
        raise ValueError(field)
    if field == "counterparty_inn" and not re.fullmatch(r"(?:[0-9]{10}|[0-9]{12})", value):
        raise ValueError(field)
    if field.endswith("_deal_id") or field == "fo2_ref_id":
        return value.lower()
    if field in ("currency", "deal_type", "leg", "isin", "account_no"):
        return value.upper()
    return value

def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    return db

def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS source (system TEXT, row_no INTEGER, raw TEXT NOT NULL,
        PRIMARY KEY(system,row_no));
    CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, at TEXT DEFAULT CURRENT_TIMESTAMP,
        system TEXT, row_no INTEGER, field TEXT, old TEXT, new TEXT, reason TEXT);
    CREATE INDEX IF NOT EXISTS audit_source ON audit(system,row_no,id);
    CREATE TABLE IF NOT EXISTS normalized (system TEXT, row_no INTEGER, local_id TEXT, data TEXT,
        PRIMARY KEY(system,row_no));
    CREATE TABLE IF NOT EXISTS mapping (system TEXT, row_no INTEGER, local_id TEXT, global_id TEXT, method TEXT,
        parent_id TEXT, PRIMARY KEY(system,row_no));
    CREATE INDEX IF NOT EXISTS mapping_gid ON mapping(global_id,system);
    CREATE TABLE IF NOT EXISTS anomaly (system TEXT, row_no INTEGER, local_id TEXT, global_id TEXT,
        code TEXT, field TEXT, value TEXT, expected TEXT, explanation TEXT);
    CREATE INDEX IF NOT EXISTS anomaly_source ON anomaly(system,row_no);
    CREATE TABLE IF NOT EXISTS mart (global_id TEXT PRIMARY KEY, fo1 INTEGER, fo2 INTEGER, bo1 INTEGER, bo2 INTEGER,
        portfolio INTEGER, cashflows INTEGER, strict_front INTEGER, matched INTEGER, data TEXT);
    CREATE TABLE IF NOT EXISTS metrics (key TEXT PRIMARY KEY, value TEXT);
    """)

def ingest(db, folder):
    if db.execute("SELECT 1 FROM source LIMIT 1").fetchone():
        raise ValueError("База уже содержит исходные данные. Для новой загрузки укажите новый файл БД.")
    for system in FILES:
        key = KEYS[DETAILS.get(system, system)]
        with (folder / (system + ".csv")).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            required = {key, *REQUIRED[system]}
            if system in SYSTEMS:
                required.add("global_id")
            if system in REFS:
                required.add(REFS[system][0])
            if system == "FO1":
                required.add("fo2_ref_id")
            missing = required - set(reader.fieldnames or [])
            if missing:
                raise ValueError(f"{system}: отсутствуют колонки {sorted(missing)}")
            for n, row in enumerate(reader, 1):
                if None in row or None in row.values():
                    raise ValueError(f"{system}: неправильное количество полей в записи {n}")
                db.execute("INSERT INTO source VALUES (?,?,?)", (system, n, json.dumps(row, ensure_ascii=False)))

def run(db, initial_started=None):
    started = initial_started if initial_started is not None else perf_counter()
    rows = defaultdict(list)
    issues = []
    mapping = []
    groups = defaultdict(lambda: defaultdict(list))
    indices = {}
    by_gid = defaultdict(list)
    by_number = defaultdict(list)
    effective = {}
    for item in db.execute("SELECT system,row_no,field,new FROM audit ORDER BY id"):
        effective.setdefault((item["system"], item["row_no"]), {})[item["field"]] = item["new"]

    def issue(row, code, field="", value="", expected=""):
        issues.append((row["system"], row["row_no"], row["local_id"], "", code, field, value, expected, MESSAGES[code]))

    def attach(row, gid, method, parent=""):
        row["gid"] = gid
        system = row["system"]
        groups[gid][system].append(row)
        mapping.append((system, row["row_no"], row["local_id"], gid, method, parent))

    original_missing = 0
    for entry in db.execute("SELECT * FROM source ORDER BY system,row_no"):
        system, n = entry["system"], entry["row_no"]
        key = KEYS[DETAILS.get(system, system)]
        raw = json.loads(entry["raw"])
        if system in SYSTEMS and not raw["global_id"].strip():
            original_missing += 1
        raw.update(effective.get((system, n), {}))
        fields = {}
        row = {"system": system, "row_no": n, "local_id": clean(key, raw[key]), "data": fields, "gid": "", "invalid_global": False}
        for field, value in raw.items():
            try:
                fields[field] = clean(field, value)
            except ValueError:
                fields[field] = ""
                if field == "global_id":
                    row["invalid_global"] = True
                issue(row, "format", field, value)
        required = (*REQUIRED[system], key)
        if system in REFS:
            required += (REFS[system][0], "global_id")
        elif system == "FO1":
            required += ("global_id",)
        for field in required:
            if not raw[field].strip():
                issue(row, "missing", field)
        rows[system].append(row)

    for system in SYSTEMS:
        buckets = defaultdict(list)
        for row in rows[system]:
            if row["local_id"]:
                buckets[row["local_id"]].append(row)
        indices[system] = {key: members[0] for key, members in buckets.items() if len(members) == 1}
        for key, members in buckets.items():
            if len(members) > 1:
                for row in members:
                    issue(row, "duplicate", KEYS[system], key)

    for row in indices["FO1"].values():
        if row["data"]["global_id"]:
            by_gid[row["data"]["global_id"]].append(row)
    for gid, anchors in by_gid.items():
        same_number = {r["data"]["deal_no"] for r in anchors}
        if len(anchors) > 1 and (len(same_number) != 1 or "" in same_number):
            for row in anchors:
                issue(row, "ambiguous", "global_id", gid)
            continue
        for row in anchors:
            attach(row, gid, "FO1")
            if row["data"]["deal_no"]:
                by_number[row["data"]["deal_no"]].append(row)
    for row in rows["FO1"]:
        if not row["gid"]:
            issue(row, "unmatched")

    reverse = defaultdict(list)
    for row in rows["FO1"]:
        ref = row["data"]["fo2_ref_id"]
        if ref:
            reverse[ref].append(row)

    def corroborates(a, b):
        fields = ("deal_type", "trade_date", "maturity_date", "counterparty_inn")
        comparable = [(a[k], b[k]) for k in fields if a.get(k) and b.get(k)]
        return len(comparable) >= 2 and all(left == right for left, right in comparable)

    for system, (ref_field, target) in REFS.items():
        for row in rows[system]:
            if row["local_id"] not in indices[system]:
                issue(row, "unmatched")
                continue
            a = row["data"]
            ref = a[ref_field]
            parent = indices[target].get(ref)
            if ref and not parent:
                issue(row, "broken_ref", ref_field, ref)
                # A populated but dangling source reference is quarantined.
                issue(row, "unmatched")
                continue
            gid = a["global_id"]
            if parent and not parent["gid"]:
                issue(row, "unmatched", ref_field, ref)
                continue
            if parent:
                expected = parent["gid"]
                if gid and gid != expected:
                    issue(row, "global_conflict", "global_id", gid, expected)
                    continue
                if row["invalid_global"] and system == "FO2":
                    issue(row, "unmatched", "global_id")
                    continue
                attach(row, expected, "reference", ref)
                b = parent["data"]
                amount_field = "volume_amount" if system == "BO2" else "amount"
                if target == "FO2" and a[amount_field] and b["amount"] and Decimal(a[amount_field]) != Decimal(b["amount"]):
                    issue(row, "mismatch", amount_field, a[amount_field], b["amount"])
                for field in ("deal_no", "deal_type", "trade_date", "maturity_date", "counterparty_inn", "leg", "currency"):
                    if a.get(field) and b.get(field) and a[field] != b[field]:
                        issue(row, "mismatch", field, a[field], b[field])
                continue

            candidates = []
            method = "global_id"
            if gid:
                candidates = [r for r in by_gid.get(gid, []) if r["gid"]]
                if not candidates:
                    issue(row, "global_conflict", "global_id", gid)
                    continue
            else:
                candidates = [r for r in by_number.get(a["deal_no"], []) if corroborates(a, r["data"])]
                method = "attributes"
            ids = {r["gid"] for r in candidates}
            if system == "FO2":
                backlinks = [r for r in reverse[row["local_id"]] if r["gid"]]
                reverse_ids = {r["gid"] for r in backlinks}
                if ids and reverse_ids and ids != reverse_ids:
                    issue(row, "ambiguous", ref_field, ref)
                    continue
                if reverse_ids:
                    candidates, ids, method = backlinks, reverse_ids, "reverse_reference"
            if len(ids) == 1:
                attach(row, next(iter(ids)), method, candidates[0]["local_id"] if len(candidates) == 1 else "")
            else:
                issue(row, "ambiguous" if ids else "unmatched", ref_field, ref)

    for row in rows["FO1"]:
        ref = row["data"]["fo2_ref_id"]
        linked = indices["FO2"].get(ref)
        if ref and (not linked or linked["gid"] != row["gid"]):
            issue(row, "reverse_ref", "fo2_ref_id", ref)

    for system, parent_system in DETAILS.items():
        for row in rows[system]:
            parent = indices[parent_system].get(row["local_id"])
            if not parent:
                issue(row, "broken_ref", KEYS[parent_system], row["local_id"])
            elif not parent["gid"]:
                issue(row, "unmatched", KEYS[parent_system], row["local_id"])
            else:
                attach(row, parent["gid"], "component", parent["local_id"])
                for field in ("global_id", "fo2_deal_id", "deal_no"):
                    value = row["data"].get(field)
                    expected = parent["data"].get(field)
                    if value and expected and value != expected:
                        issue(row, "detail_ref", field, value, expected)

    mart = []
    partial_groups = 0
    for gid, systems in sorted(groups.items()):
        a, c, b, d, p, f = (len(systems[s]) for s in FILES)
        strict = int(a == c == 1)
        matched = int(bool(a and c and (b or d)))
        for row in systems["FO1"]:
            if not c:
                issue(row, "no_fo2")
            if not (b or d):
                issue(row, "no_back")
        if matched and c > 1:
            covered = {r["data"]["fo2_deal_id"] for office in ("BO1", "BO2") for r in systems[office]}
            uncovered = [r for r in systems["FO2"] if r["local_id"] not in covered]
            if uncovered:
                partial_groups += 1
                for row in uncovered:
                    issue(row, "partial_back", "fo2_deal_id", row["local_id"])
        totals = defaultdict(lambda: Decimal(0))
        incomplete = Counter()
        for system, members in systems.items():
            for row in members:
                data = row["data"]
                value = data.get("volume_amount" if system == "BO2" else "amount")
                if system == "BO1_portfolio":
                    value = str(Decimal(data["quantity"]) * Decimal(data["price"])) if data["quantity"] and data["price"] else ""
                currency = data.get("currency")
                if system == "FO2":
                    # FO2 has no currency column in the supplied schema.
                    currency = "UNKNOWN"
                if value and currency:
                    dimensions = (system, currency, data.get("leg", ""), data.get("cashflow_type", ""), data.get("position_type", ""))
                    totals[dimensions] += Decimal(value)
                else:
                    incomplete[system] += 1
        summary = {
            "totals": [{"system": s, "currency": ccy, "leg": leg, "cashflow_type": flow,
                        "position_type": pos, "amount": str(amount)}
                       for (s, ccy, leg, flow, pos), amount in sorted(totals.items())],
            "excluded_from_totals": dict(incomplete),
        }
        mart.append((gid, a, c, b, d, p, f, strict, matched, json.dumps(summary, ensure_ascii=False)))

    row_gid = {(s, n): gid for s, n, _, gid, _, _ in mapping}
    issues = [
        (s, n, local, row_gid.get((s, n), gid), code, field, value,
         expected or (row_gid.get((s, n), "") if field == "global_id" and code in ("missing", "format") else ""),
         explanation)
        for s, n, local, gid, code, field, value, expected, explanation in issues
    ]
    for table in ("normalized", "mapping", "anomaly", "mart", "metrics"):
        db.execute("DELETE FROM " + table)
    db.executemany("INSERT INTO normalized VALUES (?,?,?,?)", (
        (s, r["row_no"], r["local_id"], json.dumps(r["data"], ensure_ascii=False)) for s in FILES for r in rows[s]))
    db.executemany("INSERT INTO mapping VALUES (?,?,?,?,?,?)", mapping)
    db.executemany("INSERT INTO anomaly VALUES (?,?,?,?,?,?,?,?,?)", issues)
    db.executemany("INSERT INTO mart VALUES (?,?,?,?,?,?,?,?,?,?)", mart)

    source_counts = {s: len(rows[s]) for s in FILES}
    mapped = Counter(s for s, *_ in mapping)
    raw_fo2 = Counter(r["data"]["fo1_deal_id"] for r in rows["FO2"] if r["data"]["fo1_deal_id"])
    matched_count = sum(x[1] for x in mart if x[8])
    strict_count = sum(x[1] for x in mart if x[7])
    direct_end = sum(x[1] for x in mart if x[7] and x[8] and x[3] <= 1 and x[4] <= 1)
    base = source_counts["FO1"]
    metrics = {
        "source_counts": source_counts, "mapped_counts": {s: mapped[s] for s in FILES},
        "original_missing_global_main": original_missing,
        "raw_fo1_fo2_complex": sum(raw_fo2[r["local_id"]] > 1 for r in rows["FO1"]),
        "aggregated_complex": sum(any(n > 1 for n in x[1:5]) for x in mart),
        "duplicate_mart_keys": len(mart) - len({x[0] for x in mart}),
        "strict_front_count": strict_count,
        "strict_front_pct": round(100 * strict_count / base, 2) if base else 0,
        "strict_end_count": direct_end,
        "strict_end_pct": round(100 * direct_end / base, 2) if base else 0,
        "matched_anchor_count": matched_count,
        "matched_anchor_pct": round(100 * matched_count / base, 2) if base else 0,
        "partial_back_groups": partial_groups,
        "four_system_count": sum(x[1] for x in mart if all(x[1:5])),
        "mart_rows": len(mart),
        "issue_counts": dict(Counter(x[4] for x in issues)),
        "issues_total": len(issues),
        "affected_rows": len({(x[0], x[1]) for x in issues}),
        "etl_seconds": round(perf_counter() - started, 3),
    }
    db.executemany("INSERT INTO metrics VALUES (?,?)", ((k, json.dumps(v)) for k, v in metrics.items()))
    return metrics

def correct(db, system, row_no, changes, reason, version):
    if not reason.strip():
        raise ValueError("Укажите причину исправления.")
    db.execute("BEGIN IMMEDIATE")
    current_version = db.execute("SELECT coalesce(max(id),0) FROM audit WHERE system=? AND row_no=?", (system,row_no)).fetchone()[0]
    if version != current_version:
        raise ValueError("Запись изменилась. Сверьте новые значения перед сохранением.")
    if not db.execute("SELECT 1 FROM anomaly WHERE system=? AND row_no=?", (system, row_no)).fetchone():
        raise ValueError("У записи нет открытых аномалий. Обновите страницу.")
    raw = json.loads(db.execute("SELECT raw FROM source WHERE system=? AND row_no=?", (system, row_no)).fetchone()[0])
    previous = raw.copy()
    for entry in db.execute("SELECT field,new FROM audit WHERE system=? AND row_no=? ORDER BY id", (system, row_no)):
        previous[entry["field"]] = entry["new"]
    changed = []
    local_key = KEYS[DETAILS.get(system, system)]
    for field, value in changes.items():
        if field not in raw:
            raise ValueError("Неизвестное поле.")
        if value == previous[field]:
            continue
        if field == local_key and system in SYSTEMS:
            raise ValueError("Локальный первичный ключ основной таблицы используется в межсистемных ссылках.")
        clean(field, value)
        changed.append((system, row_no, field, previous[field], value, reason.strip()))
    if not changed:
        raise ValueError("Измените хотя бы одно значение.")
    db.executemany("INSERT INTO audit(system,row_no,field,old,new,reason) VALUES (?,?,?,?,?,?)", changed)
    return run(db)

def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--data", type=Path, default=ROOT / "data")
    cli.add_argument("--db", type=Path, default=ROOT / "case.sqlite")
    cli.add_argument("--rebuild", action="store_true")
    args = cli.parse_args()
    init_started = perf_counter()
    with connect(args.db) as db:
        init(db)
        db.execute("BEGIN IMMEDIATE")
        if not args.rebuild:
            ingest(db, args.data)
        elif not db.execute("SELECT 1 FROM source LIMIT 1").fetchone():
            cli.error("В БД нет исходных данных.")
        print(json.dumps(run(db, init_started), ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()

