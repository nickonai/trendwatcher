#!/usr/bin/env python3
"""Find reels that took off, using the user's own Apify key.

Standard library only, so nothing has to be installed besides Python 3.9+.
The key lives in the user's home folder, is sent only to api.apify.com and is
never printed.
"""
import argparse
import csv
import html
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("POISK_API", "https://api.apify.com/v2")
KEY_FILE = Path(os.environ.get("POISK_KEY_FILE", Path.home() / ".trendwatcher" / "apify-key.txt"))
SEARCH = "deepmine~instagram-reels-search"
BREAKDOWN = "tubetext~video-breakdown-ai"
DOWNLOAD = "apify~instagram-reel-scraper"
PRICE_REEL = 0.00065
PRICE_BREAKDOWN = 0.03
PRICE_DOWNLOAD = 0.09
MIN_TIMES = 10
MIN_LIKES = 10
MIN_TIMES_AUTHOR = 5


class Stop(Exception):
    """A problem the user can fix; the message is shown as is."""


# --- Apify -----------------------------------------------------------------


def read_key():
    text = KEY_FILE.read_text(encoding="utf-8-sig") if KEY_FILE.exists() else ""
    found = re.search(r"apify_api_\w+", text)
    if not found:
        raise Stop("Ключ Apify не найден. Запустите команду: klyuch")
    return found.group(0)


def call(method, path, body=None, **query):
    url = f"{API}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {read_key()}")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=90) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise Stop("Apify не принял ключ. Скопируйте его ещё раз и запустите: klyuch") from None
        if error.code in (402, 403):
            raise Stop("Apify отказал в запуске: скорее всего, закончились деньги на месяц.") from None
        raise Stop(f"Apify ответил ошибкой {error.code}. Попробуйте ещё раз через минуту.") from None
    except (urllib.error.URLError, TimeoutError) as error:
        raise Stop(f"Нет связи с Apify: {getattr(error, 'reason', error)}") from None


def run(actor, body, limit_usd, user_cap=None):
    """Start an Apify program with a hard spending cap and return its rows."""
    if user_cap is not None:
        limit_usd = min(limit_usd, user_cap)
    started = call("POST", f"/actors/{actor}/runs", body,
                   maxTotalChargeUsd=round(limit_usd, 3), waitForFinish=50)["data"]
    deadline = time.time() + 600
    while started["status"] in ("READY", "RUNNING"):
        if time.time() > deadline:
            raise Stop("Apify работает слишком долго. Проверьте запуск на сайте console.apify.com")
        started = call("GET", f"/actor-runs/{started['id']}", waitForFinish=50)["data"]
    if started["status"] != "SUCCEEDED":
        raise Stop(f"Программа Apify остановилась: {started['status']}")
    rows = []
    # The row count can lag behind right after the run, so read until it settles.
    for _ in range(4):
        fresh = call("GET", f"/datasets/{started['defaultDatasetId']}/items", clean="true")
        if rows and len(fresh) == len(rows):
            break
        rows = fresh
        time.sleep(float(os.environ.get("POISK_PAUSE", 3)))
    return rows


# --- Files -----------------------------------------------------------------


def load(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def pick(reels, ids):
    unknown = [i for i in ids if i not in reels]
    if unknown:
        raise Stop(f"Нет таких роликов: {', '.join(unknown)}")
    return [reels[i] for i in ids]


# --- Numbers ---------------------------------------------------------------


def days_old(reel):
    posted = datetime.fromisoformat(reel["data"].replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - posted).days


def from_apify(row):
    plays = row.get("plays") or row.get("views")
    if not plays or not row.get("shortCode") or not row.get("postedAt"):
        return None
    followers, likes = row.get("authorFollowers"), row.get("likes")
    return {
        "id": row["shortCode"],
        "ssylka": row.get("reelUrl"),
        "avtor": row.get("authorUsername"),
        "podpischiki": followers,
        "prosmotry": plays,
        "layki": likes,
        "data": row["postedAt"],
        "sekund": round(row.get("durationSeconds") or 0),
        "podpis": (row.get("caption") or "")[:600],
        "zapros": row.get("keyword"),
        "k_podpischikam": round(plays / followers, 1) if followers else None,
        "laykov_na_tysyachu": round(likes / plays * 1000, 1) if likes is not None else None,
        "video_url": row.get("videoUrl"),
    }


def verdict(reel):
    likes = reel["laykov_na_tysyachu"]
    if likes is not None and likes < MIN_LIKES:
        return "мало лайков, похоже на рекламу"
    # The author's own usual number is the better yardstick once we know it.
    if reel.get("k_obychnomu") is not None:
        return "залетел" if reel["k_obychnomu"] >= MIN_TIMES_AUTHOR else "у автора это обычное дело"
    return "залетел" if (reel["k_podpischikam"] or 0) >= MIN_TIMES else "мало просмотров для автора"


def compare_with_usual(reel, rows):
    """Compare a reel with the median of the same author's other reels."""
    others = []
    for row in rows:
        # Joint reels carry someone else's name, so match by the page we asked for.
        page = urllib.parse.urlparse(str(row.get("inputUrl") or "")).path.strip("/") or row.get("authorUsername")
        plays, posted = row.get("plays") or row.get("views"), row.get("postedAt")
        # Reels younger than three days are still collecting views.
        if page == reel["avtor"] and plays and posted and row.get("shortCode") != reel["id"] \
                and days_old({"data": posted}) >= 3:
            others.append(plays)
    enough = len(others) >= 5
    reel["obychno"] = round(statistics.median(others)) if enough else None
    reel["k_obychnomu"] = round(reel["prosmotry"] / max(reel["obychno"], 1), 1) if enough else None
    reel["itog"] = verdict(reel)


def number(value):
    if value is None:
        return "не видно"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".").replace(".", ",") + " млн"
    if value >= 10_000:
        return f"{value / 1000:.0f} тыс."
    return f"{value:,.0f}".replace(",", " ")


def times(value):
    """How many times more views than usual, in correct Russian."""
    if value is None:
        return "сравнить не с чем"
    whole = round(value)
    few = whole % 10 in (2, 3, 4) and whole % 100 not in (12, 13, 14)
    return f"больше примерно в {number(whole)} {'раза' if few else 'раз'}"


def show(reels):
    for reel in reels:
        print(f"\n{reel['id']} · @{reel['avtor']} · {reel['sekund']} с · {days_old(reel)} дн. назад · {reel['itog']}")
        print(f"  просмотры {number(reel['prosmotry'])}, подписчики {number(reel['podpischiki'])}: "
              f"{times(reel['k_podpischikam'])}; лайков на тысячу {reel['laykov_na_tysyachu']}")
        if reel.get("obychno"):
            print(f"  обычно у автора {number(reel['obychno'])}: {times(reel['k_obychnomu'])}")
        print(f"  подпись: {' '.join(reel['podpis'].split())[:160]}")


# --- Commands --------------------------------------------------------------


def cmd_key(_):
    """Let the user paste the key into a file, so it never enters the chat."""
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not KEY_FILE.exists():
        KEY_FILE.write_text("Удалите эту строку, вставьте сюда ключ Apify и сохраните файл.\n", encoding="utf-8")
    if os.name != "nt":
        KEY_FILE.parent.chmod(0o700)
        KEY_FILE.chmod(0o600)
    opener = {"darwin": ["open", "-e"], "win32": ["notepad"]}.get(sys.platform, ["xdg-open"])
    try:
        subprocess.Popen([*opener, str(KEY_FILE)])
        print("Открыл файл для ключа. Вставьте ключ, сохраните файл и закройте его.")
    except OSError:
        print("Откройте этот файл сами, вставьте ключ и сохраните.")
    print(f"Файл: {KEY_FILE}")


def cmd_check(_):
    data = call("GET", "/users/me/limits")["data"]
    limit, used = data["limits"]["maxMonthlyUsageUsd"], data["current"]["monthlyUsageUsd"]
    end = data["monthlyUsageCycle"]["endAt"][:10]
    print(f"Ключ работает. Осталось {max(limit - used, 0):.2f} $ из {limit} $ до {end}.")


def cmd_search(args):
    folder = Path(args.papka)
    total = args.skolko * len(args.zapros)
    rows = run(SEARCH, {
        "keywords": args.zapros, "maxResultsPerKeyword": args.skolko, "maxResults": total,
        "minPlays": args.prosmotry, "maxAgeDays": args.dney, "requireKeywordMatch": False,
    }, total * PRICE_REEL + 0.01, args.predel)
    reels = load(folder / "roliki.json", {})
    for row in rows:
        reel = from_apify(row)
        if reel:
            reels[reel["id"]] = {**reels.get(reel["id"], {}), **reel}
            reels[reel["id"]]["itog"] = verdict(reels[reel["id"]])
    save(folder / "roliki.json", reels)
    good = [r for r in reels.values() if r["itog"] == "залетел"]
    good.sort(key=lambda r: -r["k_podpischikam"])
    print(f"Нашли {len(rows)}, всего в папке {len(reels)}, прошли проверку {len(good)}. "
          f"Потрачено примерно {len(rows) * PRICE_REEL:.3f} $.")
    if not rows:
        print("По этим словам ничего нет. Сократите запрос до одного-двух слов.")
    show(good[:30])


def cmd_rivals(args):
    folder = Path(args.papka)
    authors = [a.strip().rstrip("/").split("/")[-1].lstrip("@") for a in args.avtor]
    total = args.skolko * len(authors)
    rows = run(SEARCH, {"profiles": authors, "maxReelsPerProfile": args.skolko, "includeComments": False,
                        "maxResults": total}, total * PRICE_REEL + 0.01, args.predel)
    reels, fresh = load(folder / "roliki.json", {}), []
    for row in rows:
        reel = from_apify(row)
        if reel and reel["avtor"] in authors:
            compare_with_usual(reel, rows)
            reels[reel["id"]] = reel
            fresh.append(reel)
    save(folder / "roliki.json", reels)
    for author in authors:
        own = [r for r in fresh if r["avtor"] == author]
        usual = round(statistics.median(r["prosmotry"] for r in own)) if own else None
        print(f"@{author}: роликов {len(own)}, обычно {number(usual)} просмотров")
    print(f"Потрачено примерно {len(rows) * PRICE_REEL:.3f} $.")
    good = [r for r in fresh if r["itog"] == "залетел" and days_old(r) <= args.dney]
    if not good:
        print("Среди последних роликов нет таких, что сильно обошли обычные. Посмотрите других авторов.")
    show(sorted(good, key=lambda r: -(r["k_obychnomu"] or 0))[:30])


def cmd_usual(args):
    path = Path(args.papka) / "roliki.json"
    reels = load(path, {})
    chosen = pick(reels, args.rolik)
    authors = sorted({r["avtor"] for r in chosen})
    rows = run(SEARCH, {
        "profiles": authors, "maxReelsPerProfile": 12, "skipPinnedPosts": True,
        "includeDetails": False, "includeComments": False, "maxResults": 12 * len(authors),
    }, 12 * len(authors) * PRICE_REEL + 0.01, args.predel)
    for reel in chosen:
        compare_with_usual(reel, rows)
    save(path, reels)
    print(f"Потрачено примерно {len(rows) * PRICE_REEL:.3f} $.")
    show(chosen)


def cmd_breakdown(args):
    folder = Path(args.papka)
    chosen = pick(load(folder / "roliki.json", {}), args.rolik)
    done = load(folder / "sceny.json", {})
    todo = [r for r in chosen if r["id"] not in done]
    if todo:
        rows = run(BREAKDOWN, {
            "urls": [r["ssylka"] for r in todo], "outputLanguage": "Russian", "translateQuotes": True,
            "includeTranscript": False, "accountSummary": False,
        }, len(todo) * PRICE_BREAKDOWN + 0.02, args.predel)
        for row in rows:
            if row.get("status") == "ok" and row.get("videoId"):
                done[row["videoId"]] = {
                    "korotko": row.get("summary"), "nachalo": (row.get("hook") or {}).get("text"),
                    "planov": row.get("shotCount"), "reklama": (row.get("commercialIntent") or {}).get("type"),
                    "sceny": [{"ot": s.get("start"), "do": s.get("end"), "chto": s.get("action"),
                               "nadpis": s.get("on_screen_text"), "rech": s.get("spoken")}
                              for s in row.get("shots") or []],
                }
        save(folder / "sceny.json", done)
        print(f"Потрачено примерно {len(rows) * PRICE_BREAKDOWN:.3f} $.")
    for reel in chosen:
        print(f"\n{reel['id']}: {json.dumps(done.get(reel['id'], 'не получилось разобрать'), ensure_ascii=False)}")


def fetch(url, path):
    if urllib.parse.urlparse(url).scheme not in ("https", "http"):
        return False
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=40) as answer:
            data = answer.read()
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return False
    if len(data) < 10_000 or b"ftyp" not in data[:64]:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def cmd_download(args):
    folder = Path(args.papka)
    left = []
    for reel in pick(load(folder / "roliki.json", {}), args.rolik):
        path = folder / "video" / f"{reel['id']}.mp4"
        if path.exists() or (reel.get("video_url") and fetch(reel["video_url"], path)):
            print(f"{reel['id']}: сохранён")
        else:
            left.append(reel)
    if left and not args.cherez_apify:
        print(f"\nНе скачались напрямую: {' '.join(r['id'] for r in left)}. Через Apify выйдет примерно "
              f"{len(left) * PRICE_DOWNLOAD:.2f} $: добавьте --cherez-apify")
    elif left:
        rows = run(DOWNLOAD, {"username": [r["ssylka"] for r in left], "includeDownloadedVideo": True},
                   len(left) * PRICE_DOWNLOAD + 0.02, args.predel)
        links = {row.get("shortCode"): row.get("downloadedVideo") for row in rows}
        for reel in left:
            link = links.get(reel["id"])
            ok = bool(link) and fetch(link, folder / "video" / f"{reel['id']}.mp4")
            print(f"{reel['id']}: {'сохранён' if ok else 'не скачался, останется ссылка'}")


def cmd_page(args):
    folder = Path(args.papka)
    reels, notes = load(folder / "roliki.json", {}), load(folder / "razbor.json", {})
    if not notes.get("roliki"):
        raise Stop("Нет файла razbor.json с разбором роликов")
    pick(reels, [n["id"] for n in notes["roliki"]])
    page = folder / "stranica.html"
    page.write_text(build_page(folder, notes, reels, load(folder / "sceny.json", {})), encoding="utf-8")
    print(f"Страница готова: {page.resolve()}")
    table, total = add_ideas(folder, notes, reels)
    print(f"Таблица идей: {table.resolve()}, всего идей {total}")


COLUMNS = ["Ролик", "Ссылка", "Просмотры", "Подписчики", "Вышел", "Приём", "Моя версия", "Сложность", "Папка поиска"]


def add_ideas(folder, notes, reels):
    """Collect ideas of every search in one table next to the search folders.

    Rows already in the table stay as the user left them.
    """
    table = folder.resolve().parent.parent / "idei.csv"
    rows = []
    if table.exists():
        # Excel may save the file back in the old Windows encoding and with commas.
        raw = table.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1251", errors="replace")
        mark = ";" if text.split("\n", 1)[0].count(";") else ","
        rows = [row for row in list(csv.reader(text.splitlines(), delimiter=mark))[1:] if row]
    known = {row[1] for row in rows if len(row) > 1}
    for note in notes["roliki"]:
        reel = reels[note["id"]]
        if reel["ssylka"] not in known:
            rows.append([note.get("nazvanie"), reel["ssylka"], reel["prosmotry"], reel["podpischiki"],
                         day(reel["data"]), note.get("priyom"), note.get("vasha_versiya"),
                         note.get("slozhnost"), folder.name])
    try:
        # The byte order mark lets Excel show Russian letters.
        with table.open("w", encoding="utf-8-sig", newline="") as file:
            csv.writer(file, delimiter=";").writerows([COLUMNS, *([plain(cell) for cell in row] for row in rows)])
    except PermissionError:
        raise Stop("Таблица idei.csv открыта в другой программе. Закройте её и повторите команду stranica") from None
    return table, len(rows)


def plain(cell):
    """Keep text a table program would run as a formula from being run."""
    text = " ".join(str("" if cell is None else cell).split())
    return f"'{text}" if text[:1] in "=+-@" and text else text


# --- Page ------------------------------------------------------------------

STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f7f3ea;color:#1d2333;font:18px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1080px;margin:0 auto;padding:32px 20px 64px}.card>div{min-width:0}h1{font-size:clamp(30px,5vw,46px);line-height:1.1;margin:0 0 12px}
h2{font-size:26px;line-height:1.2;margin:0 0 12px}h3{font-size:18px;margin:20px 0 4px}p{margin:0 0 12px}a{color:#1f4bb8}
.lead{max-width:680px}.card{background:#fff;border:1px solid #e4dccb;border-radius:18px;padding:22px;margin:22px 0;
display:grid;grid-template-columns:270px 1fr;gap:28px}.card video,.empty{width:100%;aspect-ratio:9/16;background:#1d2333;border-radius:12px}
.empty{display:grid;place-items:center;color:#fff;text-align:center;padding:16px}.empty a{color:#fff}
.nums{display:flex;flex-wrap:wrap;gap:10px 26px;margin:0 0 8px}.nums b{display:block;font-size:26px;line-height:1.15}
.nums span,.small{font-size:15px;color:#5b6070}ol{margin:0;padding-left:22px}.mine{background:#eef3df;border-radius:12px;padding:14px 16px;margin-top:20px}
.mine h3{margin-top:0}.tag{display:inline-block;background:#1f4bb8;color:#fff;border-radius:99px;padding:2px 12px;font-size:15px;margin-bottom:10px}
@media(max-width:720px){.card{grid-template-columns:1fr;padding:16px}.card video,.empty{max-width:300px;margin:0 auto}}
"""


MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()


def day(stamp):
    year, month, date = (int(part) for part in stamp[:10].split("-"))
    return f"{date} {MONTHS[month - 1]} {year}"


def build_page(folder, notes, reels, scenes):
    def esc(value):
        return html.escape(str(value or ""))

    first = set(notes.get("nachat_s") or [])
    cards = []
    for place, note in enumerate(notes["roliki"], 1):
        reel = reels[note["id"]]
        link = reel["ssylka"] if str(reel["ssylka"]).startswith("https://") else "#"
        video = f"video/{reel['id']}.mp4"
        media = (f'<video src="{esc(video)}#t=0.1" controls playsinline preload="metadata"></video>'
                 if (folder / video).exists()
                 else f'<div class="empty"><a href="{esc(link)}">Открыть ролик на его странице</a></div>')
        usual = (f"<div><b>{number(reel['obychno'])}</b><span>обычно у автора</span></div>" if reel.get("obychno") else "")
        shots = "".join(
            f"<li>{esc(str(s['chto']).rstrip(' .'))}" + (f". Надпись: «{esc(s['nadpis'])}»" if s.get("nadpis") else "") + "</li>"
            for s in scenes.get(reel["id"], {}).get("sceny", []))
        cards.append(f"""<section class="card"><div>{media}</div><div>
{'<span class="tag">Начните с него</span>' if reel['id'] in first else ''}<h2>{place}. {esc(note.get('nazvanie'))}</h2>
<div class="nums"><div><b>{number(reel['prosmotry'])}</b><span>просмотров</span></div>
<div><b>{number(reel['podpischiki'])}</b><span>подписчиков</span></div>{usual}
<div><b>{esc(str(reel['laykov_na_tysyachu'] if reel['laykov_na_tysyachu'] is not None else 'скрыты').replace('.', ','))}</b><span>лайков на тысячу</span></div></div>
<p class="small"><a href="{esc(link)}">Страница ролика</a> · @{esc(reel['avtor'])} · вышел {esc(day(reel['data']))} · {reel['sekund']} секунд</p>
{f'<h3>Что в кадре</h3><ol>{shots}</ol>' if shots else ''}
<h3>Почему залетел, скорее всего</h3><p>{esc(note.get('pochemu'))}</p>
<h3>Какой приём берём</h3><p>{esc(note.get('priyom'))}</p>
<div class="mine"><h3>Ваша версия</h3><p>{esc(note.get('vasha_versiya'))}</p><p class="small">Сложность: {esc(note.get('slozhnost'))}</p></div>
</div></section>""")
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Залетевшие ролики: {esc(notes.get('biznes'))}</title><style>{STYLE}</style></head><body><main>
<h1>Залетевшие ролики для вашего дела</h1><p class="lead">{esc(notes.get('biznes'))}</p><p class="lead">{esc(notes.get('vyvod'))}</p>
{''.join(cards)}<p class="small">Чужие ролики сохранены, чтобы разобрать приём. Выкладывать их у себя нельзя.
Числа взяты с площадки в день поиска. Instagram принадлежит компании Meta, она признана в России экстремистской и запрещена.</p>
</main></body></html>"""


def main():
    parser = argparse.ArgumentParser(description="Поиск залетевших роликов через Apify")
    commands = parser.add_subparsers(dest="command", required=True)

    def positive(text):
        value = float(text.replace(",", "."))
        if not 0 < value < float("inf"):
            raise argparse.ArgumentTypeError("нужна сумма больше нуля")
        return value

    def add(name, handler, about, reels=False, folder=True, paid=True):
        command = commands.add_parser(name, help=about)
        command.set_defaults(handler=handler)
        if folder:
            command.add_argument("papka", help="папка поиска, например poiski/kofeynya")
        if folder and paid:
            command.add_argument("--predel", type=positive, help="потратить не больше, в долларах")
        if reels:
            command.add_argument("--rolik", nargs="+", required=True, help="коды роликов через пробел")
        return command

    add("klyuch", cmd_key, "сохранить ключ Apify", folder=False)
    add("proverka", cmd_check, "проверить ключ и остаток", folder=False)
    search = add("iskat", cmd_search, "найти ролики по словам")
    search.add_argument("--zapros", action="append", required=True)
    search.add_argument("--skolko", type=int, default=20, help="роликов на один запрос")
    search.add_argument("--prosmotry", type=int, default=50_000, help="минимум просмотров")
    search.add_argument("--dney", type=int, default=90, help="не старше скольких дней")
    rivals = add("konkurenty", cmd_rivals, "найти залетевшие ролики у конкретных авторов")
    rivals.add_argument("--avtor", nargs="+", required=True, help="имена или ссылки на страницы")
    rivals.add_argument("--skolko", type=int, default=30, help="последних роликов у каждого автора")
    rivals.add_argument("--dney", type=int, default=90, help="не старше скольких дней")
    add("obychno", cmd_usual, "сравнить с обычными роликами автора", reels=True)
    add("sceny", cmd_breakdown, "описать ролики по сценам", reels=True)
    download = add("skachat", cmd_download, "сохранить ролики на компьютер", reels=True)
    download.add_argument("--cherez-apify", action="store_true")
    add("stranica", cmd_page, "собрать страницу с разбором", paid=False)

    args = parser.parse_args()
    try:
        args.handler(args)
    except Stop as problem:
        sys.exit(f"СТОП: {problem}")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    main()
