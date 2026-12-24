import concurrent.futures
import datetime
import html as html_mod
import json
import os
import re
import sys
import time
import urllib.request

BASE = "https://namazvakitleri.diyanet.gov.tr"
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
VERI_DIR = os.path.join(ROOT_DIR, "veri")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
TR_TZ = datetime.timezone(datetime.timedelta(hours=3))

AY_MAP = {
    "Ocak": 1, "Şubat": 2, "Mart": 3, "Nisan": 4, "Mayıs": 5, "Haziran": 6,
    "Temmuz": 7, "Ağustos": 8, "Eylül": 9, "Ekim": 10, "Kasım": 11, "Aralık": 12,
}

LOWER_MAP = str.maketrans("Iİ", "ıi")
UPPER_MAP = str.maketrans("ıi", "Iİ")


def tr_title(s):
    out = []
    for w in s.strip().split():
        w_low = w.translate(LOWER_MAP).lower()
        if not w_low:
            continue
        out.append(w_low[0].translate(UPPER_MAP).upper() + w_low[1:])
    return " ".join(out)


def fetch_text(url, retries=4):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(0.6 * (attempt + 1))


def parse_tables(page_html):
    records = {}
    for tbl_m in re.finditer(r"<table[^>]*>(.*?)</table>", page_html, re.S):
        tbl = tbl_m.group(1)
        for row_m in re.finditer(r"<tr[^>]*>(.*?)</tr>", tbl, re.S):
            cells = [
                html_mod.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                for c in re.findall(r"<td[^>]*>(.*?)</td>", row_m.group(1), re.S)
            ]
            if len(cells) < 8:
                continue
            m_date = re.match(r"^(\d{1,2})\s+(\S+)\s+(\d{4})\b", cells[0])
            if not m_date:
                continue
            day = int(m_date.group(1))
            month = AY_MAP.get(m_date.group(2))
            year = int(m_date.group(3))
            if not month:
                continue
            iso_date = f"{year:04d}-{month:02d}-{day:02d}"
            hicri_str = " ".join(cells[1].split())
            times = []
            valid = True
            for t in cells[2:8]:
                mt = re.match(r"^(\d{2}):(\d{2})$", t)
                if not mt:
                    valid = False
                    break
                times.append(mt.group(1) + mt.group(2))
            if valid:
                records[iso_date] = ("".join(times), hicri_str)
    return records


def load_existing_js(path, list_key):
    if not os.path.exists(path):
        return {}
    raw = open(path, encoding="utf-8").read()
    data = json.loads(raw.split("=", 1)[1].rstrip(";"))
    bas = datetime.date.fromisoformat(data["baslangic"])
    return {
        (bas + datetime.timedelta(days=i)).isoformat(): val
        for i, val in enumerate(data[list_key])
    }


def contiguous_from_recent(date_map, bugun_iso):
    dates = sorted(date_map.keys())
    if not dates:
        return []
    # Keep only the contiguous run that reaches today/future
    start_idx = 0
    for idx in range(len(dates) - 1):
        d1 = datetime.date.fromisoformat(dates[idx])
        d2 = datetime.date.fromisoformat(dates[idx + 1])
        if (d2 - d1).days != 1 and dates[idx + 1] <= bugun_iso:
            start_idx = idx + 1
    return dates[start_idx:]


def write_js(path, key, obj):
    payload = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'VERI["{key}"]={payload};')


def main():
    os.makedirs(VERI_DIR, exist_ok=True)
    bugun = datetime.datetime.now(TR_TZ).date()
    sinir_iso = (bugun - datetime.timedelta(days=10)).isoformat()
    print(f"Tarih (TSI): {bugun.isoformat()}, koruma siniri: {sinir_iso}")

    main_html = fetch_text(BASE + "/tr-TR")
    m_state = re.search(r'<select[^>]*name="state"[^>]*>(.*?)</select>', main_html, re.S)
    states = re.findall(r'<option[^>]*value="([^"]+)"[^>]*>(.*?)</option>', m_state.group(1))
    print(f"Il sayisi: {len(states)}")

    def fetch_districts(st):
        sid, sname = st
        url = f"{BASE}/tr-TR/home/GetRegList?ChangeType=state&CountryId=2&Culture=tr-TR&StateId={sid}"
        data = json.loads(fetch_text(url))
        regs = data.get("StateRegionList") or []
        return str(sid), tr_title(html_mod.unescape(sname)), [
            {"id": str(r["IlceID"]), "ad": tr_title(r["IlceAdi"]), "url": r["IlceUrl"]}
            for r in regs
        ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        state_results = list(ex.map(fetch_districts, states))

    all_districts = []
    for _, _, dlist in state_results:
        all_districts.extend(dlist)
    print(f"Cekilecek ilce sayisi: {len(all_districts)}")

    # Preserve existing ilceler.js (including metropolitan central district aliases)
    ilceler_path = os.path.join(VERI_DIR, "ilceler.js")
    if not os.path.exists(ilceler_path):
        provinces = [
            {"id": sid, "ad": sname, "ilceler": [{"id": d["id"], "ad": d["ad"]} for d in dlist]}
            for sid, sname, dlist in state_results
        ]
        write_js(ilceler_path, "ilceler", provinces)

    hicri_existing = {
        k: v for k, v in load_existing_js(os.path.join(VERI_DIR, "hicri.js"), "gunler").items()
        if k >= sinir_iso
    }
    hicri_fresh = {}
    failed = []

    def process_district(d):
        did = d["id"]
        out_path = os.path.join(VERI_DIR, f"{did}.js")
        try:
            recs = parse_tables(fetch_text(BASE + d["url"]))
            if not recs:
                return did, None, "kayit bulunamadi"

            merged = {
                k: v for k, v in load_existing_js(out_path, "vakitler").items()
                if k >= sinir_iso
            }
            for dt, (vakit_str, _) in recs.items():
                if dt >= sinir_iso:
                    merged[dt] = vakit_str

            dates = contiguous_from_recent(merged, bugun.isoformat())
            if not dates:
                return did, None, "tarih bos"

            write_js(out_path, did, {"baslangic": dates[0], "vakitler": [merged[dt] for dt in dates]})
            h_map = {dt: h for dt, (_, h) in recs.items() if dt >= sinir_iso}
            return did, h_map, None
        except Exception as e:
            return did, None, str(e)

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for did, h_map, err in ex.map(process_district, all_districts):
            done += 1
            if err:
                failed.append((did, err))
            elif not hicri_fresh and h_map:
                hicri_fresh = h_map
            if done % 150 == 0:
                print(f"Ilerleme: {done}/{len(all_districts)} (hata: {len(failed)})", flush=True)

    # Retry any failed districts sequentially once
    if failed:
        retry_map = {d["id"]: d for d in all_districts}
        still_failed = []
        for did, _ in failed:
            _, h_map, err = process_district(retry_map[did])
            if err:
                still_failed.append((did, err))
            elif not hicri_fresh and h_map:
                hicri_fresh = h_map
        failed = still_failed

    hicri_merged = {**hicri_existing, **hicri_fresh}
    if hicri_merged:
        h_dates = contiguous_from_recent(hicri_merged, bugun.isoformat())
        write_js(
            os.path.join(VERI_DIR, "hicri.js"),
            "hicri",
            {"baslangic": h_dates[0], "gunler": [hicri_merged[dt] for dt in h_dates]},
        )

    print(f"Tamamlandi: {len(all_districts) - len(failed)}/{len(all_districts)}, basarisiz: {len(failed)}")
    if failed:
        print("Basarisiz ornekler:", failed[:10])
        sys.exit(1)


if __name__ == "__main__":
    main()
