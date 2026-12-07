#!/usr/bin/env python3
"""ニュースを集めて、Claude に台本を書かせ、episodes/<日付>-ja.json に置く。

  python tools/auto_episode.py              # きょう（日本時間）の回を作る
  python tools/auto_episode.py --dry-run    # ニュースを集めて候補を表示するだけ（API を呼ばない）

流れ：
  1. tools/feeds.json の RSS から、直近の記事（題・要約・URL）を集める
  2. Claude（claude-opus-5-5）に、候補から 5 本ほど選んで、局の決まりどおりの台本を書かせる
     （事実は候補の題と要約に書いてあることだけ。出典の URL は候補のものをそのまま使う）
  3. 選ばれた記事のページから OGP（題・サイト名・説明・画像の URL）を読み、リンクカードにする
  4. 形と中身を確かめて書き出す。おかしければ書き出さずに止まる（その日は放送しない）

声とタイミングは tools/voice.py が作る。API キーは環境変数 ANTHROPIC_API_KEY から読む。
"""
import argparse
import concurrent.futures
import datetime
import email.utils
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JST = datetime.timezone(datetime.timedelta(hours=9))
UA = "Mozilla/5.0 (compatible; myradio-station/1.0; +https://github.com/monoradio102/myradio)"
MODEL = "claude-opus-5-5"
WEEK = "月火水木金土日"


# ---------- 1. ニュースを集める ----------

def fetch(url, timeout=20, limit=3_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja,en;q=0.5"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.geturl(), r.headers.get_content_charset(), r.read(limit)


def clean(text, n=240):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:n] + ("…" if len(text) > n else "")


def parse_date(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=JST)


def parse_feed(data):
    """RSS 2.0 / RSS 1.0 (RDF) / Atom の記事を [{title, link, summary, date}] で返す"""
    root = ET.fromstring(data)
    items = []
    for el in root.iter():
        if el.tag.split("}")[-1] not in ("item", "entry"):
            continue
        f = {"title": "", "link": "", "summary": "", "date": None}
        for c in el:
            t = c.tag.split("}")[-1]
            if t == "title":
                f["title"] = clean(c.text, 120)
            elif t == "link":
                href = c.get("href")
                if href and c.get("rel", "alternate") == "alternate":
                    f["link"] = href.strip()
                elif c.text and not f["link"]:
                    f["link"] = c.text.strip()
            elif t in ("description", "summary", "content", "encoded") and not f["summary"]:
                f["summary"] = clean(c.text)
            elif t in ("pubDate", "date", "published", "updated") and not f["date"]:
                f["date"] = parse_date(c.text)
        if f["title"] and f["link"].startswith("http"):
            items.append(f)
    return items


def collect(cfg, now):
    since = now - datetime.timedelta(hours=cfg.get("hours", 24))
    per = cfg.get("per_feed", 12)

    def one(feed):
        try:
            _, _, _, data = fetch(feed["url"])
            items = parse_feed(data)
        except Exception as e:
            print(f"  ! {feed['name']}: 読めませんでした（{type(e).__name__}）", file=sys.stderr)
            return []
        fresh = [i for i in items if i["date"] and i["date"] >= since]
        fresh.sort(key=lambda i: i["date"], reverse=True)
        for i in fresh:
            i["source"], i["genre"] = feed["name"], feed["genre"]
        print(f"  {feed['name']}: {len(fresh[:per])} 件（全 {len(items)} 件）", file=sys.stderr)
        return fresh[:per]

    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        groups = list(ex.map(one, cfg["feeds"]))
    seen, out = set(), []
    for g in groups:
        for i in g:
            key = i["link"].split("?")[0]
            if key not in seen:
                seen.add(key)
                out.append(i)
    for n, i in enumerate(out):
        i["id"] = n
    return out


# ---------- 2. 台本を書かせる ----------

SYSTEM = """あなたは、ニュース番組「{name}」の台本作家です。番組は「{description}」というもので、毎朝 9 時に、キャスター（声：VOICEVOX の春日部つむぎ）が読み上げます。

渡されるのは、きのうから今朝までのニュース記事の候補（番号・分野・媒体・題・要約）です。候補から番組で取り上げる記事を選び、台本を書いてください。

選び方
- 5 本選ぶ（候補が少なければ 3〜4 本でよい）。
- 世の中で大きく話題になっている時事ニュース（総合・国内の重要なできごと）があれば、必ず 1 本目にする。
- 残りは、IT・AI、科学・研究、ゲーム・エンタメから、分野が偏らないように選ぶ。同じできごとを重ねて選ばない。
- 事件・事故・災害は、事実を落ち着いて伝える。人を傷つける話題、個人を特定・詮索する話題、ゴシップ、広告やセールの告知は選ばない。

書き方の決まり（必ず守る）
- 事実は、候補の題と要約に書いてあることだけを使う。書いていない数字・日付・名前・理由・見通しを足さない。推測で補わない。
- 話す文は say（読み上げ用）と show（字幕用）の 2 つを書く。show はふつうの表記。say は音声合成が読み間違えないように、英字の名前や略語をカタカナにする（例：OpenAI → オープンエーアイ、AI → エーアイ、iPhone → アイフォーン）。数字はそのままでよい。
- 1 文は 60 字以内で、話し言葉の「です・ます」。明るく、落ち着いた口調。
- opening は 2 文。1 文目は「おはようございます、{name}です。」で始め、放送日（{date_say}）を言う。2 文目で、きょうの話題をひとことで紹介する。ニュースの本数は言わない。
- 各ニュースは label（14 字以内の見出し）、points（画面に出す要点を 2 つ、各 20 字以内）、details（各要点のくわしい説明、各 80 字以内。要約にない内容は書かない）、lines（話す文を 2 文）。
- closing は 2 文。1 文目で、取り上げたニュースから「きょうの注目」を 1 つ挙げてひとこと添える。2 文目は「それではまた、{name}でお会いしましょう。」
- highlight は「きょうの注目」に挙げたニュースが news の何番目か（0 から数える）。
- title は、その回の題（25 字以内）。いちばん大きな話題を入れる。
- candidate_id には、選んだ候補の番号をそのまま書く。
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "opening": {"type": "array", "items": {"$ref": "#/$defs/line"}},
        "news": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "candidate_id": {"type": "integer"},
                    "label": {"type": "string"},
                    "points": {"type": "array", "items": {"type": "string"}},
                    "details": {"type": "array", "items": {"type": "string"}},
                    "lines": {"type": "array", "items": {"$ref": "#/$defs/line"}},
                },
                "required": ["candidate_id", "label", "points", "details", "lines"],
                "additionalProperties": False,
            },
        },
        "closing": {"type": "array", "items": {"$ref": "#/$defs/line"}},
        "highlight": {"type": "integer"},
    },
    "required": ["title", "opening", "news", "closing", "highlight"],
    "additionalProperties": False,
    "$defs": {
        "line": {
            "type": "object",
            "properties": {"say": {"type": "string"}, "show": {"type": "string"}},
            "required": ["say", "show"],
            "additionalProperties": False,
        }
    },
}


def date_words(d):
    return f"{d.month}月{d.day}日{WEEK[d.weekday()]}曜日"


def write_script(station, cands, day):
    import anthropic  # API を呼ぶときだけ要る

    system = SYSTEM.format(name=station["name"], description=station.get("description", ""),
                           date_say=date_words(day))
    listing = "\n".join(
        f"[{c['id']}] 分野：{c['genre']}／媒体：{c['source']}／{c['date'].astimezone(JST):%m-%d %H:%M}\n"
        f"    題：{c['title']}\n    要約：{c['summary'] or '（なし）'}"
        for c in cands)
    user = f"放送日：{day.isoformat()}（{date_words(day)}）\n\nニュースの候補：\n{listing}"

    client = anthropic.Anthropic()
    try:
        res = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": SCHEMA}},
            system=system,
            messages=[{"role": "user", "content": user}],
        )
    except anthropic.AuthenticationError:
        sys.exit("API キーが正しくありません（ANTHROPIC_API_KEY）")
    except anthropic.RateLimitError:
        sys.exit("API の利用上限に当たりました。時間をおいてやり直してください")
    except anthropic.APIStatusError as e:
        sys.exit(f"API のエラー（{e.status_code}）：{e.message}")
    except anthropic.APIConnectionError:
        sys.exit("API に繋がりませんでした")

    print(f"  model={res.model} stop={res.stop_reason} in={res.usage.input_tokens} out={res.usage.output_tokens}",
          file=sys.stderr)
    if res.stop_reason == "refusal":
        sys.exit(f"台本の作成が断られました：{getattr(res.stop_details, 'category', None)}")
    if res.stop_reason == "max_tokens":
        sys.exit("台本が長すぎて途中で切れました")
    text = next((b.text for b in res.content if b.type == "text"), "")
    return json.loads(text)


# ---------- 3. リンクカード（OGP） ----------

def meta(page, *names):
    for n in names:
        for pat in (rf'<meta[^>]+(?:property|name)=["\']{re.escape(n)}["\'][^>]*content=["\']([^"\']*)["\']',
                    rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']{re.escape(n)}["\']'):
            m = re.search(pat, page, re.I)
            if m and m.group(1).strip():
                return html.unescape(m.group(1).strip())
    return None


def link_card(url):
    """記事のページを読んで、リンクカード（OGP の URL だけ。画像は保存しない）を作る"""
    try:
        status, final, charset, data = fetch(url, limit=600_000)
    except urllib.error.HTTPError as e:
        return {"url": url, "error": "HTTPError", "status": e.code}
    except Exception as e:
        return {"url": url, "error": type(e).__name__}
    if not charset:
        m = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', data[:4000], re.I)
        charset = m.group(1).decode() if m else "utf-8"
    page = data.decode(charset, "replace")
    title = meta(page, "og:title", "twitter:title")
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
        title = clean(m.group(1), 200) if m else None
    image = meta(page, "og:image", "og:image:url", "twitter:image")
    icon = None
    m = re.search(r'<link[^>]+rel=["\'](?:apple-touch-icon|icon|shortcut icon)["\'][^>]*href=["\']([^"\']+)["\']', page, re.I)
    if m:
        icon = urllib.parse.urljoin(final, html.unescape(m.group(1)))
    return {
        "url": final,
        "title": title,
        "site": meta(page, "og:site_name") or urllib.parse.urlparse(final).netloc,
        "description": clean(meta(page, "og:description", "description", "twitter:description"), 200) or None,
        "image": urllib.parse.urljoin(final, image) if image else None,
        "icon": icon,
        "status": status,
    }


# ---------- 4. 確かめて書き出す ----------

def check_line(line, where, problems):
    for k in ("say", "show"):
        v = (line.get(k) or "").strip()
        if not v:
            problems.append(f"{where}：{k} が空です")
        elif "【" in v or "YYYY" in v:
            problems.append(f"{where}：埋まっていない所があります：{v}")
        elif len(v) > 120:
            problems.append(f"{where}：文が長すぎます（{len(v)} 字）")
    if re.search(r"[A-Za-z]{2,}", line.get("say", "")):
        print(f"  ※ {where}：読み上げ用の文に英字があります（読み間違えるかもしれません）：{line['say']}", file=sys.stderr)


def build(script, cands, station, day):
    by_id = {c["id"]: c for c in cands}
    problems, news, used = [], [], set()
    for line_set, name, n in ((script.get("opening"), "opening", 2), (script.get("closing"), "closing", 2)):
        if not line_set:
            problems.append(f"{name} がありません")
        for j, l in enumerate(line_set or []):
            check_line(l, f"{name}[{j}]", problems)

    picks = script.get("news") or []
    cards = {}
    with concurrent.futures.ThreadPoolExecutor(6) as ex:
        futs = {n["candidate_id"]: ex.submit(link_card, by_id[n["candidate_id"]]["link"])
                for n in picks if n.get("candidate_id") in by_id}
        for k, f in futs.items():
            cards[k] = f.result()

    highlight_from = script.get("highlight")
    highlight = 0
    for j, n in enumerate(picks):
        cid = n.get("candidate_id")
        if cid not in by_id:
            problems.append(f"news[{j}]：候補にない番号です（{cid}）")
            continue
        if cid in used:
            problems.append(f"news[{j}]：同じ候補を 2 回選んでいます（{cid}）")
            continue
        card = cards[cid]
        if card.get("error") or card.get("status") != 200:
            print(f"  ※ news[{j}]：記事のページが開けないので外します（{card}）", file=sys.stderr)
            continue
        if not n.get("lines") or not n.get("label") or not n.get("points"):
            problems.append(f"news[{j}]：見出し・要点・話す文のどれかがありません")
            continue
        for k, l in enumerate(n["lines"]):
            check_line(l, f"news[{j}].lines[{k}]", problems)
        details = list(n.get("details") or [])
        details = (details + [None] * len(n["points"]))[:len(n["points"])]
        if j == highlight_from:
            highlight = len(news)
        used.add(cid)
        news.append({
            "label": n["label"],
            "points": n["points"],
            "url": by_id[cid]["link"],
            "lines": n["lines"],
            "details": [d or None for d in details],
            "link": card,
            "feed": {"name": by_id[cid]["source"], "genre": by_id[cid]["genre"]},
        })
    if len(news) < 3:
        problems.append(f"使えるニュースが {len(news)} 本しかありません（3 本以上いります）")
    if not (script.get("title") or "").strip():
        problems.append("title がありません")
    if problems:
        sys.exit("台本に問題があるので、書き出しませんでした：\n  " + "\n  ".join(problems))

    return {
        "format": "monoradio/news-1",
        "date": day.isoformat(),
        "lang": "ja",
        "title": script["title"].strip(),
        "opening": script["opening"],
        "news": news,
        "closing": script["closing"],
        "highlight": highlight,
        "seconds": 0,
        "lines_timed": [],
        "segments": [],
        "made_at": datetime.datetime.now(JST).replace(microsecond=0, tzinfo=None).isoformat(),
        "made_by": f"tools/auto_episode.py ({MODEL})",
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="放送日（YYYY-MM-DD）。既定はきょう（日本時間）")
    ap.add_argument("--feeds", default=os.path.join(ROOT, "tools", "feeds.json"))
    ap.add_argument("--dry-run", action="store_true", help="ニュースを集めて候補を表示するだけ")
    ap.add_argument("--force", action="store_true", help="その日の台本がもうあっても作り直す")
    a = ap.parse_args()

    now = datetime.datetime.now(JST)
    day = datetime.date.fromisoformat(a.date) if a.date else now.date()
    out = os.path.join(ROOT, "episodes", f"{day.isoformat()}-ja.json")
    if os.path.exists(out) and not a.force and not a.dry_run:
        print(f"{os.path.relpath(out, ROOT)} はもうあるので、作りません（作り直すなら --force）")
        return

    station = json.load(open(os.path.join(ROOT, "station.json"), encoding="utf-8"))
    cfg = json.load(open(a.feeds, encoding="utf-8"))
    print("ニュースを集めています…", file=sys.stderr)
    cands = collect(cfg, now)
    print(f"候補：{len(cands)} 件", file=sys.stderr)
    if a.dry_run:
        for c in cands:
            print(f"[{c['id']}] {c['genre']}／{c['source']}／{c['date'].astimezone(JST):%m-%d %H:%M}  {c['title']}")
        return
    if len(cands) < 3:
        sys.exit("ニュースの候補が少なすぎるので、きょうは作りません")

    print("台本を書いています…", file=sys.stderr)
    script = write_script(station, cands, day)
    ep = build(script, cands, station, day)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(ep, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"台本：{os.path.relpath(out, ROOT)}（{ep['title']}、ニュース {len(ep['news'])} 本）")
    for n in ep["news"]:
        print(f"  - {n['label']}（{n['feed']['name']}）{n['url']}")


if __name__ == "__main__":
    main()
