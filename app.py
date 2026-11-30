from contextlib import closing
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from time import perf_counter
from urllib.parse import parse_qs, urlencode, urlsplit
import argparse
import csv
import json
import re
import webbrowser

from etl import ROOT, FILES, MESSAGES, connect, correct

LABELS = {
    "missing": "Пропуск", "format": "Формат", "duplicate": "Дубликат ключа",
    "broken_ref": "Битая ссылка", "global_conflict": "Конфликт Global ID", "ambiguous": "Неоднозначность",
    "unmatched": "Нет соответствия", "no_fo2": "Нет FO2", "no_back": "Нет бэк-офиса", "partial_back": "Нет BO у компонента",
    "reverse_ref": "Обратная ссылка FO1", "detail_ref": "Расхождение в компоненте", "mismatch": "Расхождение атрибутов",
}
STYLE = """
:root{color-scheme:light;--ink:#172638;--muted:#56677c;--line:#dce4ed;--accent:#116554;--paper:#fff;--bg:#f1f5f9}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
header{background:#132638;color:white}header .wrap{display:flex;gap:24px;align-items:center;flex-wrap:wrap;padding-block:16px}
.brand{font-weight:750;letter-spacing:.025em}nav{display:flex;gap:8px;flex-wrap:wrap}nav a{color:#e1edf8;padding:7px 11px;border-radius:6px}nav a[aria-current]{background:#2b4358}
.wrap{width:min(1320px,100%);margin:auto;padding-inline:clamp(15px,4vw,56px)}main{padding-block:32px 64px}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid #267cc3;outline-offset:2px}
h1{font-size:clamp(27px,4vw,42px);line-height:1.12;letter-spacing:-.035em;margin:0 0 12px}h2{font-size:19px;margin:0 0 14px}p{margin:0 0 16px}.muted,small{color:var(--muted)}small{display:block}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr));gap:14px;margin:20px 0}
.card,.panel{background:var(--paper);border:1px solid var(--line);border-radius:12px;padding:18px}
.card strong{display:block;font-size:29px;line-height:1.3;font-variant-numeric:tabular-nums}.card span{font-weight:650}
.panel{margin:16px 0}.ok{color:var(--accent)}.warn{color:#a33529}.scroll{overflow:auto}
table{border-collapse:collapse;width:100%;text-align:left}th,td{padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}
th{background:#edf3f8;font-weight:650}td{font-variant-numeric:tabular-nums}tbody tr:nth-child(even){background:#f8fafc}
form.toolbar,.pager{display:flex;align-items:end;gap:10px;flex-wrap:wrap;margin-bottom:12px}
label{display:grid;gap:4px;font-weight:600}input,select,textarea,button,.button{font:inherit;border:1px solid #aebdcb;border-radius:6px;padding:8px 11px;background:white;color:var(--ink);max-width:100%}
button,.button{cursor:pointer;background:var(--accent);border-color:var(--accent);color:white;font-weight:650;display:inline-block}
.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(245px,100%),1fr));gap:12px;margin-bottom:16px}
.message{padding:12px 16px;background:#daf2e7;border-radius:8px;margin:0 0 16px}.message.warn{background:#fff0e9}
dl{display:grid;grid-template-columns:max-content 1fr;gap:5px 15px}dt{font-weight:650}dd{margin:0;overflow-wrap:anywhere}
"""

def h(value):
    return escape(str(value if value is not None else ""), quote=True)

def link(path, **params):
    return h(path + ("?" + urlencode(params) if params else ""))

def table(headers, rows):
    headings = "".join(f"<th scope='col'>{h(label)}</th>" for label in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        body = f"<tr><td colspan='{len(headers)}'>Записи отсутствуют</td></tr>"
    return f"<div class='scroll'><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>"

def frame(title, content, active, elapsed):
    items = (("/", "Отчёт"), ("/mart", "Витрина"), ("/anomalies", "Аномалии"), ("/audit", "История"))
    nav = "".join(f'<a href="{path}"' + (' aria-current="page"' if active == path else '') + f">{label}</a>" for path, label in items)
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>{h(title)} · Global ID</title>
    <style>{STYLE}</style><header><div class="wrap"><div class="brand">Global ID</div><nav>{nav}</nav></div></header>
    <main class="wrap"><h1>{h(title)}</h1>{content}<small>Подготовка страницы на сервере · {elapsed:.3f} с</small></main></html>"""

def report(db):
    m = {r[0]: json.loads(r[1]) for r in db.execute("SELECT * FROM metrics")}
    cards = (
        ("Прямое покрытие 1:1", f"{m['strict_end_pct']:.2f}%", f"{m['strict_end_count']} из {m['source_counts']['FO1']} сделок FO1 · порог ≥ 60%", m["strict_end_pct"] >= 60),
        ("После агрегации", f"{m['matched_anchor_pct']:.2f}%", f"{m['matched_anchor_count']} из {m['source_counts']['FO1']} сделок FO1 имеют FO2 и бэк-офис", True),
        ("Аномалии", m["issues_total"], f"В {m['affected_rows']} исходных записях", True),
        ("Время ETL", f"{m['etl_seconds']:.3f} с", "Последний пересчёт · порог ≤ 180 с", m["etl_seconds"] <= 180),
    )
    content = "<p class='muted'>Сверка сделок FO1, FO2, BO1 и BO2 по единому Global ID</p><div class='grid'>"
    for label, value, caption, ok in cards:
        content += f"<article class='card'><span>{h(label)}</span><strong class='{'ok' if ok else 'warn'}'>{h(value)}</strong><small>{h(caption)}</small></article>"
    content += "</div>"
    counts = table(("Источник", "Записей", "Привязано к Global ID", "Без привязки"), (
        (h(s), n, m["mapped_counts"][s], n - m["mapped_counts"][s])
        for s,n in ((s, m["source_counts"][s]) for s in FILES)))
    issues = table(("Тип", "Количество", "Причина или действие"), (
        (f'<a href="{link("/anomalies", code=code)}">{h(LABELS[code])}</a>', n, h(MESSAGES[code]))
        for code, n in sorted(m["issue_counts"].items(), key=lambda pair: -pair[1])))
    return content + f"""
    <section class="panel"><h2>Покрытие по источникам</h2>{counts}</section>
    <section class="panel"><h2>Как рассчитано покрытие</h2>
    <dl><dt>Прямое 1:1</dt><dd>Одна FO1, одна FO2 и минимум один бэк-офис. В каждом бэк-офисе не более одной основной записи.</dd>
    <dt>FO1 ↔ FO2</dt><dd>{m['strict_front_count']} / {m['source_counts']['FO1']} ({m['strict_front_pct']:.2f}%) без требования бэк-офиса.</dd>
    <dt>Связи 1:N</dt><dd>{m['raw_fo1_fo2_complex']} в FO1 → FO2 до обработки. {m['aggregated_complex']} комплексных групп в витрине. Повтор ключа витрины: {m['duplicate_mart_keys']}.</dd>
    <dt>Компоненты FO2 без BO</dt><dd>{m["partial_back_groups"]} комплексных групп с частичным покрытием на уровне компонентов.</dd><dt>Все четыре системы</dt><dd>{m['four_system_count']} сделок представлены одновременно в FO1, FO2, BO1 и BO2.</dd>
    <dt>Исходные пропуски</dt><dd>{m['original_missing_global_main']} пустых Global ID в четырёх основных CSV.</dd></dl></section>
    <section class="panel"><h2>Открытые аномалии</h2>{issues}</section>"""

def field_select(name, caption, current, choices):
    options = "".join(f"<option value='{h(key)}' {'selected' if current == key else ''}>{h(label)}</option>" for key,label in choices)
    return f"<label>{h(caption)}<select name='{h(name)}'>{options}</select></label>"

def pages(path, params, page, total):
    size = 50
    maximum = max(1, (total + size - 1) // size)
    previous = f'<a href="{link(path, **params, page=page-1)}">← Назад</a>' if page > 1 else ""
    following = f'<a href="{link(path, **params, page=page+1)}">Дальше →</a>' if page < maximum else ""
    return f"<div class='pager'>{previous}<span>Страница {page} из {maximum} · записей {total}</span>{following}</div>"

def overview(db, path, args):
    page = max(1, min(1000000, int(args.get("page", "1"))))
    where, values, params = "", [], {}
    toolbar = ""
    if path == "/anomalies":
        sql, title = "anomaly", "Реестр аномалий"
        system, code = args.get("system", ""), args.get("code", "")
        params = {"system": system, "code": code}
        for col, value in params.items():
            if value:
                values.append(value)
                where += (" AND " if where else " WHERE ") + col + "=?"
        toolbar = field_select("system", "Источник", system, [("", "Все")] + [(s,s) for s in FILES])
        toolbar += field_select("code", "Тип", code, [("", "Все")] + list(LABELS.items()))
        order = "CASE code WHEN 'broken_ref' THEN 0 WHEN 'global_conflict' THEN 1 WHEN 'unmatched' THEN 2 WHEN 'no_back' THEN 3 ELSE 4 END,system,row_no,field"
    elif path == "/mart":
        sql, title, order = "mart", "Витрина сделок", "global_id"
        search = args.get("q", "").strip()
        params = {"q": search, "status": args.get("status", "")}
        if search:
            where, values = " WHERE instr(global_id,?) > 0", [search.upper()]
        status = params["status"]
        if status in ("open", "matched", "complex", "direct"):
            where += (" AND " if where else " WHERE ") + {
                "open": "matched=0", "matched": "matched=1",
                "complex": "max(fo1,fo2,bo1,bo2)>1",
                "direct": "strict_front=1 AND matched=1 AND bo1<=1 AND bo2<=1"}[status]
        toolbar = f"<label>Global ID<input name='q' value='{h(search)}' placeholder='GID-…'></label>"
        toolbar += field_select("status", "Соответствие", status, [("", "Все"), ("direct", "Прямое 1:1"), ("matched", "С бэк-офисом"), ("open", "Неполное"), ("complex", "Комплексное")])
    else:
        sql, title, order = "audit", "История исправлений", "id DESC"
    total = db.execute(f"SELECT count(*) FROM {sql}{where}", values).fetchone()[0]
    page = min(page, max(1, (total + 49) // 50))
    rows = db.execute(f"SELECT * FROM {sql}{where} ORDER BY {order} LIMIT 50 OFFSET ?", (*values, (page-1)*50)).fetchall()
    if sql == "anomaly":
        heads = ("Источник", "Запись", "Аномалия", "Поле", "Значение", "Ожидается", "Пояснение")
        formatted = []
        for r in rows:
            edit = link("/edit", system=r["system"], row=r["row_no"])
            formatted.append((h(r["system"]), f"<a href='{edit}'>{h(r['local_id'] or r['row_no'])}</a>",
                              h(LABELS[r["code"]]), h(r["field"]), h(r["value"]), h(r["expected"]), h(r["explanation"])))
    elif sql == "mart":
        heads = ("Global ID", "FO1", "FO2", "BO1", "BO2", "Позиции", "Потоки", "Статус")
        formatted = [(f'<a href="{link("/deal", gid=r["global_id"])}">{h(r["global_id"])}</a>',
                      *(h(r[k]) for k in ("fo1","fo2","bo1","bo2","portfolio","cashflows")),
                      ("Прямое 1:1" if r["strict_front"] and max(r["bo1"], r["bo2"]) <= 1 else "С агрегацией") if r["matched"] else "Неполное") for r in rows]
    else:
        heads = ("Время UTC", "Источник", "Строка", "Поле", "До", "После", "Причина")
        formatted = [tuple(h(r[k]) for k in ("at","system","row_no","field","old","new","reason")) for r in rows]
    export = f"<a href='{link('/export', table=sql)}'>Скачать CSV целиком</a>"
    controls = f"<form class='toolbar'>{toolbar}<button>Применить</button>{export}</form>" if toolbar else export
    return title, f"<section class='panel'>{controls}{pages(path, params, page, total)}{table(heads, formatted)}</section>"

def deal(db, gid):
    row = db.execute("SELECT * FROM mart WHERE global_id=?", (gid,)).fetchone()
    if not row:
        raise LookupError("Сделка отсутствует.")
    data = json.loads(row["data"])
    totals = table(("Источник", "Валюта", "Сторона", "Тип потока", "Позиция", "Сумма"), (
        tuple(h(r[k]) for k in ("system","currency","leg","cashflow_type","position_type","amount")) for r in data["totals"]))
    items = db.execute("""SELECT m.*, n.data, EXISTS(SELECT 1 FROM anomaly a WHERE a.system=m.system AND a.row_no=m.row_no) as editable
        FROM mapping m JOIN normalized n USING(system,row_no) WHERE global_id=? ORDER BY m.system,m.row_no""", (gid,))
    components = []
    for r in items:
        info = json.loads(r["data"])
        if r["editable"]:
            local = f'<a href="{link("/edit", system=r["system"], row=r["row_no"])}">{h(r["local_id"])}</a>'
        else:
            local = h(r["local_id"])
        components.append((h(r["system"]), local, h(r["row_no"]), h(r["method"]), h(r["parent_id"]),
                           h(info.get("amount", info.get("volume_amount", ""))), h(info.get("currency"))))
    detail = table(("Источник","Локальный ID","Строка","Правило","Родитель","Сумма","Валюта"), components)
    return gid, f"""<a href="/mart">← Витрина</a><section class="panel"><h2>Исходные компоненты</h2>{detail}</section>
    <section class="panel"><h2>Итоги по источникам</h2>
    <p class="muted">Количество строк, исключённых из сумм из-за пропусков: {h(sum(data["excluded_from_totals"].values()))}.
    UNKNOWN обозначает отсутствие колонки валюты в FO2.</p>{totals}</section>"""

def edit(db, system, row_no, message="", error=False):
    source = db.execute("SELECT raw FROM source WHERE system=? AND row_no=?", (system,row_no)).fetchone()
    if not source:
        raise LookupError("Запись отсутствует.")
    raw = json.loads(source[0])
    previous = raw.copy()
    version = 0
    for r in db.execute("SELECT id,field,new FROM audit WHERE system=? AND row_no=? ORDER BY id", (system,row_no)):
        previous[r["field"]] = r["new"]
        version = r["id"]
    issues = db.execute("SELECT * FROM anomaly WHERE system=? AND row_no=? ORDER BY code,field", (system,row_no)).fetchall()
    warnings = table(("Аномалия", "Поле", "Значение", "Ожидается", "Пояснение"),
        ((h(LABELS[r["code"]]), *(h(r[k]) for k in ("field","value","expected","explanation"))) for r in issues))
    status = f"<p class='message {'warn' if error else ''}' role='status'>{h(message)}</p>" if message else ""
    fields = ""
    for field, value in previous.items():
        readonly = "readonly" if system in FILES[:4] and field == system.lower() + "_deal_id" else ""
        fields += f"<label>{h(field)}<input name='field.{h(field)}' value='{h(value)}' {readonly} maxlength='500'></label>"
    action = link("/edit", system=system, row=row_no)
    form = f"""<section class="panel"><h2>Исправление записи</h2>
    <form method="post" action="{action}">
    <input type="hidden" name="version" value="{version}">
    <div class="fields">{fields}</div><label>Причина<input name="reason" required maxlength="500"></label>
    <p></p><button>Сохранить и пересчитать</button></form></section>""" if issues else ""
    return f"{system} · запись {row_no}", f'<a href="/anomalies">← Реестр аномалий</a>{status}<section class="panel"><h2>Открытые аномалии записи</h2>{warnings}</section>{form}'

class Handler(BaseHTTPRequestHandler):
    def respond(self, payload, content_type, status=200, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        started = perf_counter()
        url = urlsplit(self.path)
        args = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        active, status = url.path, HTTPStatus.OK
        try:
            with closing(connect(self.server.db_path)) as db:
                db.execute("BEGIN")
                if url.path == "/":
                    title, content = "Качество данных", report(db)
                elif url.path in ("/mart", "/anomalies", "/audit"):
                    title, content = overview(db, url.path, args)
                elif url.path == "/deal":
                    active = "/mart"
                    title, content = deal(db, args.get("gid", ""))
                elif url.path == "/edit":
                    active = "/anomalies"
                    message = "Исправление сохранено. Витрина и отчёт пересчитаны." if args.get("saved") == "1" else ""
                    title, content = edit(db, args.get("system", ""), int(args.get("row", "0")), message)
                elif url.path == "/export":
                    name = args.get("table")
                    if name not in ("mart", "anomaly", "audit", "mapping"):
                        raise LookupError("Таблица отсутствует.")
                    cursor = db.execute("SELECT * FROM " + name)
                    output = StringIO()
                    writer = csv.writer(output, delimiter=";")
                    writer.writerow(c[0] for c in cursor.description)
                    for row in cursor:
                        writer.writerow("'" + v if isinstance(v, str) and re.match(r"^[\s]*[=+@-]", v) else v for v in row)
                    self.respond(output.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
                    return
                else:
                    raise LookupError("Страница отсутствует.")
        except (ValueError, LookupError) as error:
            status = HTTPStatus.BAD_REQUEST if isinstance(error, ValueError) else HTTPStatus.NOT_FOUND
            title, content = "Не удалось открыть страницу", f"<p>{h(error)}</p>"
        self.respond(frame(title, content, active, perf_counter() - started).encode(), "text/html; charset=utf-8", status)

    def do_POST(self):
        started = perf_counter()
        url = urlsplit(self.path)
        # The service is local; accept form submissions only from its own origin.
        origin = self.headers.get("Origin", "")
        port = self.server.server_port
        if url.path != "/edit" or origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError()
            form = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True, max_num_fields=128)
            args = parse_qs(url.query)
            system, row_no = args["system"][0], int(args["row"][0])
            version = int(form["version"][0])
            changes = {k.removeprefix("field."): v[0] for k,v in form.items() if k.startswith("field.")}
        except (ValueError, KeyError):
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        with closing(connect(self.server.db_path)) as db:
            try:
                with db:
                    correct(db, system, row_no, changes, form.get("reason", [""])[0], version)
            except ValueError as error:
                try:
                    title, content = edit(db, system, row_no, str(error), error=True)
                except LookupError:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self.respond(frame(title, content, "/anomalies", perf_counter() - started).encode(),
                             "text/html; charset=utf-8", HTTPStatus.BAD_REQUEST)
                return
        self.respond(b"", "text/plain", HTTPStatus.SEE_OTHER,
                     {"Location": "/edit?" + urlencode({"system": system, "row": row_no, "saved": 1})})

def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--db", type=type(ROOT), default=ROOT / "case.sqlite")
    cli.add_argument("--host", default="127.0.0.1")
    cli.add_argument("--port", type=int, default=8501)
    cli.add_argument("--no-browser", action="store_true")
    args = cli.parse_args()
    if not args.db.is_file():
        cli.error("Сначала выполните python etl.py.")
    with closing(connect(args.db)) as db:
        if not db.execute("SELECT 1 FROM metrics LIMIT 1").fetchone():
            cli.error("База ещё не содержит результатов обработки.")
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.db_path = args.db
        url = f"http://127.0.0.1:{server.server_port}"
        print(url, flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

if __name__ == "__main__":
    main()



