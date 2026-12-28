#!/usr/bin/env python3
"""Aktualisiert die Datendateien des Dashboards (*.json im Hauptordner) aus der Energy-Charts-API.

Normalbetrieb (täglich per GitHub Action):  python scripts/update.py
   -> lädt nur die letzten ~10 Tage nach und ergänzt die bestehenden Tageswerte.
Komplett neu aufbauen (selten, dauert ca. 30-40 Minuten wegen des API-Limits):  python scripts/update.py --rebuild

Quelle: Energy-Charts (Fraunhofer ISE), ENTSO-E, Bundesnetzagentur | SMARD.de (CC BY 4.0)
Energy-Charts erlaubt nur ca. 2 Abfragen pro Minute; deshalb 32 Sekunden Abstand zwischen den Abfragen.
"""
import json, sys, time, datetime as dt, urllib.request, urllib.error
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATA = ROOT           # alle Dateien liegen im Hauptordner des Repositories
EC = 'https://api.energy-charts.info'
TZ = ZoneInfo('Europe/Vienna')
UTC = dt.timezone.utc
SPACING = 32
FIRST_DAY = dt.date(2015, 1, 1)
OVERLAP_DAYS = 14         # genug Überlappung, um nach kurzzeitigen API-Ausfällen fehlende Tage einzuholen

GROUPS = {
    'Hydro Run-of-River': 'lauf', 'Hydro water reservoir': 'speicher', 'Hydro pumped storage': 'speicher',
    'Wind onshore': 'wind', 'Wind offshore': 'wind', 'Solar': 'pv', 'Biomass': 'bio',
    'Fossil gas': 'gas', 'Fossil hard coal': 'kohle', 'Fossil brown coal / lignite': 'kohle',
    'Fossil brown coal': 'kohle', 'Fossil oil': 'kohle', 'Fossil coal-derived gas': 'kohle',
    'Waste': 'sonst', 'Others': 'sonst', 'Geothermal': 'sonst',
}
RENEWABLE = {'Hydro Run-of-River', 'Hydro water reservoir', 'Wind onshore', 'Wind offshore', 'Solar', 'Biomass', 'Geothermal'}
SKIP = {'Residual load', 'Renewable share of load', 'Renewable share of generation'}
COLS = ['lauf', 'speicher', 'wind', 'pv', 'bio', 'gas', 'kohle', 'sonst']

_last = [0.0]


def get(url, tries=6):
    for _ in range(tries):
        wait = SPACING - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'strommarkt-dashboard/1.0'})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            print(f'HTTP {e.code} {url}', flush=True)
            if e.code in (400, 404):
                return None
            ra = e.headers.get('Retry-After')
            time.sleep(int(ra) + 2 if ra and ra.isdigit() else 60)
        except Exception as e:  # Netzwerkfehler: warten und erneut versuchen
            print(f'Fehler {e!r}', flush=True)
            time.sleep(30)
    print('Quelle weiterhin nicht erreichbar – vorhandene Daten bleiben erhalten:', url, flush=True)
    return None


def iso_utc(t):
    return dt.datetime.fromtimestamp(t, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def load_json(name, default):
    f = DATA / name
    return json.loads(f.read_text()) if f.exists() else default


def save_json(name, obj):
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / name).write_text(json.dumps(obj, separators=(',', ':'), ensure_ascii=False))


def merge(old_rows, rows):
    d = {r['date']: r for r in old_rows}
    d.update({r['date']: r for r in rows})
    return [d[k] for k in sorted(d)]


def last_complete_day(order, step):
    """Letzter Kalendertag (Wien), für den Daten bis Mitternacht vorliegen."""
    t = order[-1]
    loc = dt.datetime.fromtimestamp(t, TZ)
    reaches_midnight = (loc + dt.timedelta(seconds=step[t] * 3600)).date() > loc.date()
    return loc.date() if reaches_midnight else loc.date() - dt.timedelta(days=1)


def steps(order):
    st = {}
    for i, t in enumerate(order):
        nxt = order[i + 1] if i + 1 < len(order) else t + (t - order[i - 1] if i else 900)
        st[t] = min(nxt - t, 3600) / 3600.0
    return st


def aggregate_generation(chunks):
    """chunks: Liste von public_power-Antworten -> (Tageszeilen, Viertelstunden-Dict, letzter Zeitstempel)."""
    pp = {}
    unknown = set()
    for d in chunks:
        ts = d['unix_seconds']
        for p in d['production_types']:
            name = p['name']
            if name == 'Load':
                col = 'load'
            elif name == 'Cross border electricity trading':
                col = 'import'
            elif name == 'Hydro pumped storage consumption':
                col = 'pump'
            elif name in SKIP:
                continue
            else:
                col = GROUPS.get(name)
                if col is None:
                    unknown.add(name)
                    continue
            for t, v in zip(ts, p['data']):
                if v is None:
                    continue
                row = pp.setdefault(t, defaultdict(float))
                row[col] += v
                if name in RENEWABLE:
                    row['ee'] += v
                row['_n_' + col] = 1
    if unknown:
        print('Nicht zugeordnete Erzeugungsarten:', sorted(unknown))
    order = sorted(pp)
    st = steps(order)
    day = defaultdict(lambda: defaultdict(float))
    for t in order:
        dd = dt.datetime.fromtimestamp(t, TZ).date().isoformat()
        h, r = st[t], pp[t]
        for c in COLS + ['ee', 'load', 'import']:
            day[dd][c] += r.get(c, 0.0) * h / 1000.0       # MW * h / 1000 = GWh
        if r.get('_n_import'):
            day[dd]['_n_import'] = 1
    until = last_complete_day(order, st).isoformat()
    rows = []
    for dd in sorted(day):
        if dd > until:
            continue
        v = day[dd]
        row = {'date': dd}
        for c in COLS:
            row[c] = round(v[c], 3)
        row['gen'] = round(sum(v[c] for c in COLS), 3)
        row['ee'] = round(v['ee'], 3)
        row['load'] = round(v['load'], 3)
        row['import'] = round(v['import'], 3) if v.get('_n_import') else None
        rows.append(row)
    return rows, pp, order


def gen_qh_rows(pp, order, days=7):
    cutoff = order[-1] - days * 86400
    out = []
    for t in order:
        if t <= cutoff:
            continue
        r = pp[t]
        row = {'ts': iso_utc(t)}
        for c in COLS:
            row[c] = round(r.get(c, 0.0), 1)
        row['gen'] = round(sum(r.get(c, 0.0) for c in COLS), 1)
        row['ee'] = round(r.get('ee', 0.0), 1)
        row['load'] = round(r.get('load', 0.0), 1) if r.get('_n_load') else None
        row['import'] = round(r.get('import', 0.0), 1) if r.get('_n_import') else None
        row['pump'] = round(r.get('pump', 0.0), 1) if r.get('_n_pump') else None
        out.append(row)
    return out


def aggregate_price(chunks):
    pts = {}
    for d in chunks:
        for t, p in zip(d['unix_seconds'], d['price']):
            if p is not None:
                pts[t] = p
    order = sorted(pts)
    st = steps(order)
    days = defaultdict(list)
    for t in order:
        days[dt.datetime.fromtimestamp(t, TZ).date().isoformat()].append(pts[t])
    until = last_complete_day(order, st).isoformat()
    rows = []
    for dd in sorted(days):
        v = days[dd]
        if dd > until and len(v) < 23:          # laufender Tag: erst übernehmen, wenn (fast) vollständig
            continue
        if len(v) < 23:
            continue
        rows.append({'date': dd, 'zone': 'AT', 'avg': round(sum(v) / len(v), 2), 'min': round(min(v), 2),
                     'max': round(max(v), 2), 'quelle': 'Energy-Charts'})
    return rows, pts, order


def half_year_chunks(start, end):
    """Halbjahresblöcke [start, end) für den kompletten Neuaufbau."""
    out, d = [], start
    while d < end:
        nxt = dt.date(d.year + (d.month >= 7), 1 if d.month >= 7 else 7, 1)
        out.append((d, min(nxt, end)))
        d = nxt
    return out


TV = 'https://traverse.at/marktdaten/'
TV_FILES = {'marktdaten.json': 'traverse_marktdaten.json', 'marktdaten-monat.json': 'traverse_monat.json', 'netzentgelte.json': 'traverse_netzentgelte.json'}


def fetch_traverse():
    """Laedt die frei zugaenglichen Marktdaten von traverse.at. Bei Fehlern bleibt die alte Datei erhalten."""
    for src, dst in TV_FILES.items():
        try:
            req = urllib.request.Request(TV + src, headers={'User-Agent': 'strommarkt-dashboard/1.0 (GitHub Pages)', 'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
            d = json.loads(raw.decode('utf-8'))
            if not isinstance(d, dict) or 'version' not in d:
                raise ValueError('unerwartete Struktur')
            (DATA / dst).write_bytes(raw)
            print('traverse.at:', src, '->', dst, len(raw) // 1024, 'kB', flush=True)
        except Exception as e:
            print('traverse.at:', src, 'nicht geladen (', e, ') - vorhandene Datei bleibt', flush=True)


def main():
    fetch_traverse()
    rebuild = '--rebuild' in sys.argv
    today = dt.datetime.now(TZ).date()
    old_meta = load_json('meta.json', {})
    old_gen = [] if rebuild else load_json('gen_daily.json', [])
    old_price = [] if rebuild else load_json('price_daily.json', [])
    if not old_gen:
        rebuild = True

    if rebuild:
        gen_since = FIRST_DAY
        gen_chunks_def = half_year_chunks(FIRST_DAY, today)
        price_chunks_def = gen_chunks_def
        print('Kompletter Neuaufbau – das dauert ca. 30-40 Minuten.', flush=True)
    else:
        gen_since = dt.date.fromisoformat(old_gen[-1]['date']) - dt.timedelta(days=OVERLAP_DAYS)
        gen_chunks_def = [(gen_since, today + dt.timedelta(days=1))]  # API-Ende ausschließend: heute und letzten verfügbaren Wert einschließen
        price_since = dt.date.fromisoformat(old_price[-1]['date']) - dt.timedelta(days=OVERLAP_DAYS) if old_price else gen_since
        price_chunks_def = [(price_since, today + dt.timedelta(days=2))]

    # --- Erzeugung / Verbrauch
    chunks = []
    for a, b in gen_chunks_def:
        d = get(f'{EC}/public_power?country=at&start={a}&end={b}')
        if d and d.get('unix_seconds'):
            chunks.append(d)
        print('Erzeugung', a, b, len((d or {}).get('unix_seconds') or []), flush=True)
    if not chunks:
        gen_daily = old_gen
        gen_until = old_meta.get('gen_until')
        print('Keine Erzeugungsdaten erhalten – bestehende Erzeugungsdateien bleiben unverändert.', flush=True)
    else:
        rows, pp, order = aggregate_generation(chunks)
        gen_daily = merge(old_gen, rows)
        save_json('gen_daily.json', gen_daily)
        save_json('gen_qh.json', gen_qh_rows(pp, order))
        gen_until = iso_utc(order[-1])
    generation_updated = bool(chunks)

    # --- Day-Ahead-Preise (Zone AT)
    chunks = []
    for a, b in price_chunks_def:
        d = get(f'{EC}/price?bzn=AT&start={a}&end={b}')
        if d and d.get('unix_seconds'):
            chunks.append(d)
        print('Preise', a, b, len((d or {}).get('unix_seconds') or []), flush=True)
    price_until = old_meta.get('price_until')
    if chunks:
        prow, pts, porder = aggregate_price(chunks)
        # Preise vor Oktober 2018 gelten für die gemeinsame Zone DE-AT-LU
        for r in prow:
            if r['date'] < '2018-10-01':
                r['zone'] = 'DE-AT-LU'
        save_json('price_daily.json', merge(old_price, prow))
        cut = time.time() - 7 * 86400
        save_json('price_qh.json', [{'ts': iso_utc(t), 'price': round(pts[t], 2)} for t in porder if t > cut])
        price_until = iso_utc(porder[-1])
    else:
        print('Keine Preisdaten erhalten – Preisdateien bleiben unverändert.')

    # --- Prognosen (APG via ENTSO-E)
    cols = {('load', 'day-ahead'): 'load_da', ('wind_onshore', 'day-ahead'): 'wind_da', ('wind_onshore', 'intraday'): 'wind_id',
            ('solar', 'day-ahead'): 'pv_da', ('solar', 'intraday'): 'pv_id'}
    fc = defaultdict(dict)
    since = today - dt.timedelta(days=8)
    for (pt, ft), c in cols.items():
        d = get(f'{EC}/public_power_forecast?country=at&production_type={pt}&forecast_type={ft}&start={since}&end={today + dt.timedelta(days=2)}')
        for t, v in zip((d or {}).get('unix_seconds') or [], (d or {}).get('forecast_values') or []):
            if v is not None:
                fc[t][c] = round(v, 1)
        print('Prognose', pt, ft, flush=True)
    if fc:
        cut = time.time() - 7 * 86400
        save_json('forecast_qh.json', [dict({'ts': iso_utc(t)}, **{c: fc[t].get(c) for c in cols.values()}) for t in sorted(fc) if t > cut])

    if gen_daily:
        data_updated = generation_updated or bool(chunks) or bool(fc)
        updated_utc = dt.datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ') if data_updated else old_meta.get('updated_utc')
        save_json('meta.json', {'updated_utc': updated_utc, 'gen_until': gen_until,
                                'price_until': price_until, 'first_day': gen_daily[0]['date'], 'last_day': gen_daily[-1]['date']})
        print('Fertig. Tageswerte bis', gen_daily[-1]['date'])
    else:
        print('Keine lokalen Erzeugungsdaten vorhanden – Erzeugungsaktualisierung wurde übersprungen.', flush=True)


if __name__ == '__main__':
    main()
