"""채용 알리미 수집기.

금투협 · 사람인 · 잡코리아 · 잡플래닛에서 키워드 공고를 모아
docs/data/jobs.json 에 저장하고, 새 공고는 텔레그램으로 알려준다.

    python scraper/collect.py            # 수집 + 알림
    python scraper/collect.py --dry-run  # 저장/알림 없이 결과만 출력
"""

from __future__ import annotations

import argparse
import html as htmllib
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote

import requests
import yaml
from bs4 import BeautifulSoup, Tag

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "docs" / "data" / "jobs.json"
CONFIG_FILE = ROOT / "config.yml"

SITE_NAMES = {"kofia": "금투협", "saramin": "사람인", "jobkorea": "잡코리아", "jobplanet": "잡플래닛"}

session = requests.Session()
session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.6",
})


@dataclass
class Job:
    site: str
    id: str
    title: str
    company: str
    url: str
    posted: str = ""      # YYYY-MM-DD (알 수 있을 때만)
    deadline: str = ""    # 사이트 표기 그대로 (~12/31(목), 상시채용 …)
    meta: str = ""        # 지역 · 경력 · 고용형태 등
    keywords: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.site}:{self.id}"


# ───────────────────────── helpers ─────────────────────────

def clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def norm(text: str) -> str:
    """키워드 비교용: 공백 제거 + 소문자."""
    return re.sub(r"\s+", "", text).lower()


def fetch(url: str, *, params: dict | None = None, headers: dict | None = None, tries: int = 3) -> requests.Response:
    last: Exception | None = None
    for i in range(tries):
        try:
            r = session.get(url, params=params, headers=headers, timeout=25)
            r.raise_for_status()
            return r
        except requests.RequestException as e:  # 일시 오류는 재시도
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url} 요청 실패: {last}")


def infer_year(month: int, day: int, today: date) -> str:
    """'11/28'처럼 연도가 없는 날짜에 연도를 붙인다 (미래로 너무 가면 작년)."""
    try:
        d = date(today.year, month, day)
    except ValueError:
        return ""
    if d > today + timedelta(days=7):
        d = d.replace(year=today.year - 1)
    return d.isoformat()


# ───────────────────────── parsers ─────────────────────────
# 파서는 HTML/JSON 문자열만 받도록 분리해 두어 테스트하기 쉽게 했다.

def parse_kofia(page_html: str) -> list[Job]:
    soup = BeautifulSoup(page_html, "html.parser")
    jobs: list[Job] = []
    for tr in soup.select("table tbody tr"):
        tds = tr.find_all("td", recursive=False)
        link = next((a for a in tr.select('a[href*="view.do?seq="]') if clean(a.get_text())), None)
        if link is None or len(tds) < 4:
            continue
        seq = re.search(r"seq=(\d+)", link["href"]).group(1)
        posted = clean(tds[-1].get_text())
        jobs.append(Job(
            site="kofia",
            id=seq,
            title=clean(link.get_text()),
            company=clean(tds[1].get_text()),
            url=f"https://www.kofia.or.kr/brd/m_96/view.do?seq={seq}",
            posted=posted if re.fullmatch(r"\d{4}-\d{2}-\d{2}", posted) else "",
        ))
    return jobs


def parse_saramin(page_html: str) -> list[Job]:
    soup = BeautifulSoup(page_html, "html.parser")
    jobs: list[Job] = []
    for item in soup.select("div.item_recruit"):
        rec_idx = item.get("value")
        title_a = item.select_one("h2.job_tit a")
        if not rec_idx or title_a is None:
            continue
        corp = item.select_one(".corp_name a") or item.select_one(".corp_name")
        conds = [clean(s.get_text(" ")) for s in item.select(".job_condition > span")]
        posted = ""
        if (day := item.select_one(".job_day")) and (m := re.search(r"(\d{2})/(\d{2})/(\d{2})", day.get_text())):
            posted = f"20{m[1]}-{m[2]}-{m[3]}"
        deadline = clean(item.select_one(".job_date .date").get_text()) if item.select_one(".job_date .date") else ""
        jobs.append(Job(
            site="saramin",
            id=str(rec_idx),
            title=clean(title_a.get("title") or title_a.get_text()),
            company=clean(corp.get_text()) if corp else "",
            url=f"https://www.saramin.co.kr/zf_user/jobs/relay/view?rec_idx={rec_idx}",
            posted=posted,
            deadline=deadline,
            meta=" · ".join(c for c in conds if c),
        ))
    return jobs


_JK_ID = re.compile(r"/Recruit/GI_Read/(\d+)")
_JK_SKIP = {"스크랩", "•", "홈페이지 지원", "즉시지원", "입사지원", "관심기업"}


def _jk_card(anchor: Tag, job_id: str) -> Tag:
    """같은 공고 링크만 포함하는 가장 큰 조상 요소 = 공고 카드."""
    el = anchor
    while isinstance(el.parent, Tag) and el.parent.name not in ("body", "html", "[document]"):
        ids = {m[1] for a in el.parent.select('a[href*="/Recruit/GI_Read/"]') if (m := _JK_ID.search(a["href"]))}
        if len(ids) > 1:
            break
        el = el.parent
    return el


def parse_jobkorea(page_html: str, today: date | None = None) -> list[Job]:
    today = today or datetime.now(KST).date()
    soup = BeautifulSoup(page_html, "html.parser")
    groups: dict[str, list[Tag]] = {}
    for a in soup.select('a[href*="/Recruit/GI_Read/"]'):
        if m := _JK_ID.search(a["href"]):
            groups.setdefault(m[1], []).append(a)

    jobs: list[Job] = []
    for job_id, anchors in groups.items():
        texts = [t for a in anchors if (t := clean(a.get_text()))]
        if not texts:
            continue
        title = texts[0]
        company = texts[1] if len(texts) > 1 else ""
        card = _jk_card(anchors[0], job_id)
        lines = [l for l in (clean(x) for x in card.get_text("\n").split("\n")) if l]
        joined = " ".join(lines)

        posted = ""
        if m := re.search(r"(\d{1,2})/(\d{1,2})\([월화수목금토일]\)\s*등록", joined):
            posted = infer_year(int(m[1]), int(m[2]), today)
        dl = re.search(r"~\s*\d{1,2}/\d{1,2}\([월화수목금토일]\)|오늘마감|내일마감|상시채용|채용시\s*마감|채용시", joined)

        meta: list[str] = []
        if company in lines:
            for l in lines[lines.index(company) + 1:]:
                if l in _JK_SKIP or "등록" in l or "마감" in l or l == title:
                    continue
                meta.append(l)
                if len(meta) >= 3:
                    break
        jobs.append(Job(
            site="jobkorea",
            id=job_id,
            title=title,
            company=company,
            url=f"https://www.jobkorea.co.kr/Recruit/GI_Read/{job_id}",
            posted=posted,
            deadline=clean(dl[0]) if dl else "",
            meta=" · ".join(meta),
        ))
    return jobs


def parse_jobplanet(payload: dict) -> tuple[list[Job], dict[str, str]]:
    """잡플래닛 검색 API 응답 → (공고, {잡플래닛ID: 원본 잡코리아ID})."""
    jobs: list[Job] = []
    jk_ids: dict[str, str] = {}
    for x in (payload.get("data") or {}).get("search_result", {}).get("jobs", []):
        jd = x.get("jd") or {}
        comp = x.get("company") or {}
        if not jd.get("title"):
            continue
        posted = ""
        if created := jd.get("created_at"):
            posted = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(KST).date().isoformat()
        deadline = jd.get("deadline_message") or ""
        if not deadline and (end := jd.get("end_at")):
            deadline = "~" + datetime.fromisoformat(end.replace("Z", "+00:00")).astimezone(KST).strftime("%m/%d")
        meta = [*(jd.get("cities") or [])[:2], jd.get("career_text") or "", (jd.get("job_type") or {}).get("name", "")]
        path = (jd.get("url") or "").split("?")[0]
        if jd.get("jobkorea_posting_id"):
            jk_ids[str(x.get("id"))] = str(jd["jobkorea_posting_id"])
        jobs.append(Job(
            site="jobplanet",
            id=str(x.get("id")),
            title=clean(jd["title"]),
            company=clean(comp.get("name")),
            url=f"https://www.jobplanet.co.kr{path}" if path else f"https://www.jobplanet.co.kr/job/search?posting_ids%5B%5D={x.get('id')}",
            posted=posted,
            deadline=clean(deadline),
            meta=" · ".join(m for m in meta if m),
        ))
    return jobs, jk_ids


# ───────────────────────── collectors ─────────────────────────

def collect_kofia(cfg: dict) -> list[Job]:
    jobs: list[Job] = []
    for page in range(1, int(cfg.get("kofia_pages", 3)) + 1):
        r = fetch(f"https://www.kofia.or.kr/brd/m_96/list.do?page={page}")
        jobs += parse_kofia(r.text)
        time.sleep(1)
    keywords = cfg["keywords"]
    out = []
    for j in jobs:
        hay = norm(j.title + j.company)
        j.keywords = [k for k in keywords if norm(k) in hay]
        if j.keywords or cfg.get("kofia_all"):
            out.append(j)
    return out


def per_keyword(fn: Callable[[str, int], list[Job]], cfg: dict) -> list[Job]:
    out: list[Job] = []
    for kw in cfg["keywords"]:
        for page in range(1, int(cfg.get("pages_per_keyword", 1)) + 1):
            for j in fn(kw, page):
                j.keywords = [kw]
                out.append(j)
            time.sleep(1)
    return out


def collect_saramin(cfg: dict) -> list[Job]:
    def one(kw: str, page: int) -> list[Job]:
        url = (f"https://www.saramin.co.kr/zf_user/search/recruit?searchword={quote(kw)}"
               f"&recruitSort=reg_dt&recruitPageCount=40&recruitPage={page}")
        return parse_saramin(fetch(url).text)
    return per_keyword(one, cfg)


def collect_jobkorea(cfg: dict) -> list[Job]:
    def one(kw: str, page: int) -> list[Job]:
        url = f"https://www.jobkorea.co.kr/Search/?stext={quote(kw)}&tabType=recruit&Page_No={page}"
        return parse_jobkorea(fetch(url).text)
    return per_keyword(one, cfg)


_jp_to_jk: dict[str, str] = {}


def collect_jobplanet(cfg: dict) -> list[Job]:
    def one(kw: str, page: int) -> list[Job]:
        r = fetch(
            "https://www.jobplanet.co.kr/api/v3/job/search",
            params={"q": kw, "page": page, "page_size": 20},
            headers={"Accept": "application/json", "Referer": "https://www.jobplanet.co.kr/job/search"},
        )
        jobs, jk = parse_jobplanet(r.json())
        _jp_to_jk.update(jk)
        return jobs
    return per_keyword(one, cfg)


COLLECTORS: dict[str, Callable[[dict], list[Job]]] = {
    "kofia": collect_kofia,
    "saramin": collect_saramin,
    "jobkorea": collect_jobkorea,
    "jobplanet": collect_jobplanet,
}


# ───────────────────────── filtering / merging ─────────────────────────

def filter_jobs(jobs: Iterable[Job], cfg: dict) -> list[Job]:
    excludes = [norm(x) for x in cfg.get("exclude") or []]
    title_only = bool(cfg.get("title_only"))
    out = []
    for j in jobs:
        t = norm(j.title)
        if any(x and x in t for x in excludes):
            continue
        if title_only and j.site != "kofia" and not any(norm(k) in t for k in j.keywords):
            continue
        out.append(j)
    return out


def dedupe(jobs: list[Job], jp_to_jk: dict[str, str]) -> list[Job]:
    """같은 공고가 여러 키워드로 잡히면 키워드만 합치고,
    잡플래닛이 잡코리아 공고를 그대로 가져온 경우엔 잡코리아 쪽만 남긴다."""
    jk_present = {j.id for j in jobs if j.site == "jobkorea"}
    merged: dict[str, Job] = {}
    for j in jobs:
        if j.site == "jobplanet" and jp_to_jk.get(j.id) in jk_present:
            target = next(x for x in jobs if x.site == "jobkorea" and x.id == jp_to_jk[j.id])
            target.keywords = sorted(set(target.keywords) | set(j.keywords))
            continue
        if j.key in merged:
            merged[j.key].keywords = sorted(set(merged[j.key].keywords) | set(j.keywords))
        else:
            merged[j.key] = j
    return list(merged.values())


JOB_FIELDS = set(Job.__dataclass_fields__)


def refilter_existing(db: dict, cfg: dict) -> dict:
    """설정(키워드·제외어·title_only·사이트 on/off)을 바꾸면 이미 저장된 공고에도 바로 적용."""
    keywords = set(cfg["keywords"])
    sites = cfg.get("sites") or {}
    kept = []
    for rec in db.get("jobs", []):
        if not sites.get(rec["site"], True):
            continue
        rec["keywords"] = [k for k in rec.get("keywords", []) if k in keywords]
        if not rec["keywords"]:
            continue
        job = Job(**{k: v for k, v in rec.items() if k in JOB_FIELDS})
        if filter_jobs([job], cfg):
            kept.append(rec)
    return {**db, "jobs": kept}


def merge(db: dict, found: list[Job], keep_days: int, now: datetime) -> tuple[dict, list[dict]]:
    stamp = now.isoformat(timespec="seconds")
    existing: dict[str, dict] = {j["key"]: j for j in db.get("jobs", [])}
    new: list[dict] = []
    for j in found:
        rec = existing.get(j.key)
        if rec:
            rec.update({k: v for k, v in asdict(j).items() if v and k != "keywords"})
            rec["keywords"] = sorted(set(rec.get("keywords", [])) | set(j.keywords))
            rec["last_seen"] = stamp
        else:
            rec = asdict(j) | {"key": j.key, "first_seen": stamp, "last_seen": stamp}
            existing[j.key] = rec
            new.append(rec)
    cutoff = (now - timedelta(days=keep_days)).isoformat(timespec="seconds")
    jobs = [j for j in existing.values() if j["first_seen"] >= cutoff]
    jobs.sort(key=lambda j: (j["first_seen"], j.get("posted", "")), reverse=True)
    return {**db, "updated": stamp, "jobs": jobs}, new


# ───────────────────────── telegram ─────────────────────────

def send_telegram(text: str) -> None:
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    r = session.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}},
        timeout=20,
    )
    if not r.ok:
        print(f"[telegram] 전송 실패 {r.status_code}: {r.text[:200]}", file=sys.stderr)


def notify(new: list[dict], first_run: bool) -> None:
    if not new:
        return
    app_url = os.getenv("APP_URL", "")
    footer = f'\n\n📱 <a href="{htmllib.escape(app_url)}">앱에서 전체 보기</a>' if app_url else ""
    if first_run:
        send_telegram(f"✅ 채용 알리미 연결 완료!\n지금까지 공고 {len(new)}건을 모아뒀어요. 앞으로 새 공고만 알려드릴게요.{footer}")
        return
    chunk = 15
    for i in range(0, len(new), chunk):
        part = new[i:i + chunk]
        lines = [f"🔔 <b>새 채용공고 {len(new)}건</b>" + (f" ({i // chunk + 1})" if len(new) > chunk else "")]
        for j in part:
            tags = " ".join("#" + k.replace(" ", "_") for k in j.get("keywords") or [])
            extra = " · ".join(x for x in [htmllib.escape(j.get("deadline") or ""), htmllib.escape(tags)] if x)
            lines.append(
                f"\n<b>[{SITE_NAMES[j['site']]}]</b> {htmllib.escape(j['company'])}\n"
                f'<a href="{htmllib.escape(j["url"])}">{htmllib.escape(j["title"])}</a>'
                + (f"\n<i>{extra}</i>" if extra else "")
            )
        send_telegram("\n".join(lines) + (footer if i + chunk >= len(new) else ""))
        time.sleep(1)


# ───────────────────────── main ─────────────────────────

SEARCH_FILE = ROOT / "docs" / "data" / "search.json"
SEARCH_SITES = ("saramin", "jobkorea", "jobplanet")  # 금투협은 해외 접속 차단 → 앱에서 금투협 검색 링크로 연결


def run_search(keyword: str, request_id: str, cfg: dict) -> int:
    """앱의 '사이트에서 검색' 버튼 → 키워드 하나로 지금 올라와 있는 공고를 전부 모은다."""
    now = datetime.now(KST)
    scfg = {**cfg, "keywords": [keyword], "pages_per_keyword": int(cfg.get("search_pages", 5))}
    found: list[Job] = []
    status: dict[str, dict] = {}
    for site in SEARCH_SITES:
        if not (cfg.get("sites") or {}).get(site, True):
            continue
        try:
            jobs = COLLECTORS[site](scfg)
            found += jobs
            status[site] = {"ok": True, "count": len(jobs)}
        except Exception as e:
            status[site] = {"ok": False, "count": 0, "error": str(e)[:300]}
        print(f"[{site}] {status[site]}")
    found = dedupe(found, _jp_to_jk)
    stamp = now.isoformat(timespec="seconds")
    found.sort(key=lambda j: j.posted, reverse=True)
    out = {
        "keyword": keyword,
        "request_id": request_id,
        "updated": stamp,
        "sources": status,
        "jobs": [asdict(j) | {"key": j.key, "first_seen": stamp} for j in found],
    }
    SEARCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEARCH_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"'{keyword}' 검색 결과 {len(found)}건")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="저장·알림 없이 결과만 출력")
    ap.add_argument("--search", metavar="KEYWORD", help="키워드 하나로 즉석 검색 → docs/data/search.json")
    ap.add_argument("--request-id", default="", help="앱이 결과를 알아보기 위한 요청 번호")
    args = ap.parse_args()

    cfg = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    if args.search:
        kw = args.search.strip()[:40]
        return run_search(kw, args.request_id, cfg) if kw else 1

    cfg["keywords"] = [str(k).strip() for k in cfg.get("keywords") or [] if str(k).strip()]
    if not cfg["keywords"]:
        print("config.yml 에 keywords 를 하나 이상 적어주세요.", file=sys.stderr)
        return 1

    now = datetime.now(KST)
    found: list[Job] = []
    status: dict[str, dict] = {}
    for site, fn in COLLECTORS.items():
        if not (cfg.get("sites") or {}).get(site, True):
            continue
        try:
            jobs = fn(cfg)
            found += jobs
            status[site] = {"ok": True, "count": len(jobs)}
            print(f"[{site}] {len(jobs)}건")
        except Exception as e:  # 한 사이트가 막혀도 나머지는 계속
            status[site] = {"ok": False, "count": 0, "error": str(e)[:300]}
            print(f"[{site}] 실패: {e}", file=sys.stderr)

    found = dedupe(filter_jobs(found, cfg), _jp_to_jk)

    if args.dry_run:
        for j in found:
            print(f"- [{SITE_NAMES[j.site]}] {j.company} | {j.title} | {j.posted} {j.deadline} | {j.url}")
        print(f"총 {len(found)}건")
        return 0

    db = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}
    first_run = not db.get("jobs")
    db = refilter_existing(db, cfg)
    db, new = merge(db, found, int(cfg.get("keep_days", 60)), now)
    db["sources"] = status
    db["keywords"] = cfg["keywords"]
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"새 공고 {len(new)}건 / 전체 {len(db['jobs'])}건")

    if cfg.get("notify", True):
        notify(new, first_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
