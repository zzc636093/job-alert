"""채용 알리미 수집기 (사람별 프로필 지원).

config.yml 의 profiles 마다 키워드가 따로 있고,
결과는 docs/data/jobs-<프로필>.json 에 저장되며 ntfy 로 새 공고 알림을 보낸다.

    python scraper/collect.py            # 수집 + 알림
    python scraper/collect.py --dry-run  # 저장/알림 없이 결과만 출력

금투협은 해외(GitHub 서버) 접속을 막아서, 윈도우 PC가 올린
docs/data/kofia_raw.json 을 읽어 키워드로 걸러 쓴다 (sites.kofia: pc).
"""

from __future__ import annotations

import argparse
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
DATA_DIR = ROOT / "docs" / "data"
CONFIG_FILE = ROOT / "config.yml"
KOFIA_RAW = DATA_DIR / "kofia_raw.json"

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


JOB_FIELDS = set(Job.__dataclass_fields__)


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




# ───────────────────────── config ─────────────────────────

@dataclass
class Profile:
    id: str
    name: str
    keywords: list[str]
    exclude: list[str] = field(default_factory=list)
    title_only: bool = True
    notify: str = "off"          # digest(묶음) | each(하나씩) | off
    company_keywords: list[str] = field(default_factory=list)   # 1차: 회사 이름 필터 (비우면 안 거름)
    company_exclude: list[str] = field(default_factory=list)    # 회사 이름에 있으면 버림 (예: 생명과학)
    search_terms: list[str] = field(default_factory=list)       # 사이트 검색에만 쓰는 추가 검색어 (예: "카드 마케팅")

    @property
    def data_file(self) -> Path:
        return DATA_DIR / f"jobs-{self.id}.json"


def load_config(path: Path = CONFIG_FILE) -> tuple[dict, list[Profile]]:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw_profiles = cfg.get("profiles")
    if not raw_profiles:  # 예전 형식(맨 위에 keywords) 호환
        raw_profiles = {"me": {k: cfg.get(k) for k in ("keywords", "exclude", "title_only") if k in cfg}}
    profiles = []
    for pid, p in raw_profiles.items():
        p = p or {}
        kws = [str(k).strip() for k in p.get("keywords") or [] if str(k).strip()]
        if not kws:
            continue
        notify = p.get("notify", "off")
        notify = "off" if notify in (False, None) else str(notify)
        profiles.append(Profile(
            id=re.sub(r"[^a-z0-9_-]", "", str(pid).lower()) or "me",
            name=str(p.get("name") or pid),
            keywords=kws,
            exclude=[str(x).strip() for x in p.get("exclude") or [] if str(x).strip()],
            title_only=bool(p.get("title_only", True)),
            notify=notify,
            company_keywords=[str(x).strip() for x in p.get("company_keywords") or [] if str(x).strip()],
            company_exclude=[str(x).strip() for x in p.get("company_exclude") or [] if str(x).strip()],
            search_terms=[str(x).strip() for x in p.get("search_terms") or [] if str(x).strip()],
        ))
    return cfg, profiles


def site_mode(cfg: dict, site: str) -> str:
    v = (cfg.get("sites") or {}).get(site, True)
    return "pc" if v == "pc" else ("on" if v is True else "off")


# ───────────────────────── collectors ─────────────────────────

_jp_to_jk: dict[str, str] = {}


def per_keyword(fn: Callable[[str, int], list[Job]], keywords: list[str], pages: int) -> list[Job]:
    out: list[Job] = []
    for kw in keywords:
        for page in range(1, pages + 1):
            for j in fn(kw, page):
                j.keywords = [kw]
                out.append(j)
            time.sleep(1)
    return out


def collect_saramin(keywords: list[str], pages: int) -> list[Job]:
    def one(kw: str, page: int) -> list[Job]:
        url = (f"https://www.saramin.co.kr/zf_user/search/recruit?searchword={quote(kw)}"
               f"&recruitSort=reg_dt&recruitPageCount=40&recruitPage={page}")
        return parse_saramin(fetch(url).text)
    return per_keyword(one, keywords, pages)


def collect_jobkorea(keywords: list[str], pages: int) -> list[Job]:
    def one(kw: str, page: int) -> list[Job]:
        # ord=RegDtDesc : 등록일순(최신순). 소문자 ord 여야 적용됨
        url = f"https://www.jobkorea.co.kr/Search/?stext={quote(kw)}&tabType=recruit&ord=RegDtDesc&Page_No={page}"
        return parse_jobkorea(fetch(url).text)
    return per_keyword(one, keywords, pages)


def collect_jobplanet(keywords: list[str], pages: int) -> list[Job]:
    def one(kw: str, page: int) -> list[Job]:
        r = fetch(
            "https://www.jobplanet.co.kr/api/v3/job/search",
            params={"q": kw, "page": page, "page_size": 20},
            headers={"Accept": "application/json", "Referer": "https://www.jobplanet.co.kr/job/search"},
        )
        jobs, jk = parse_jobplanet(r.json())
        _jp_to_jk.update(jk)
        return jobs
    return per_keyword(one, keywords, pages)


def collect_kofia_online(keywords: list[str], pages: int) -> list[Job]:
    jobs: list[Job] = []
    for page in range(1, pages + 1):
        jobs += parse_kofia(fetch(f"https://www.kofia.or.kr/brd/m_96/list.do?page={page}").text)
        time.sleep(1)
    return tag_kofia(jobs, keywords)


def tag_kofia(jobs: list[Job], keywords: list[str]) -> list[Job]:
    """금투협은 검색 없이 목록 전체를 받으므로, 제목·회사명에 든 키워드를 붙인다."""
    out = []
    for j in jobs:
        hay = norm(j.title + j.company)
        j.keywords = [k for k in keywords if norm(k) in hay]
        if j.keywords:
            out.append(j)
    return out


def load_kofia_raw(keywords: list[str], now: datetime) -> tuple[list[Job], dict]:
    """윈도우 PC가 올린 금투협 원본 목록을 읽는다."""
    if not KOFIA_RAW.exists():
        return [], {"ok": False, "count": 0, "error": "PC 수집기가 아직 금투협 목록을 올리지 않았어요"}
    raw = json.loads(KOFIA_RAW.read_text(encoding="utf-8-sig"))
    jobs = [Job(**{k: v for k, v in r.items() if k in JOB_FIELDS and k != "keywords"}) for r in raw.get("jobs") or []]
    status = {"ok": True, "count": len(jobs), "updated": raw.get("updated", "")}
    try:
        age = now - datetime.fromisoformat(raw["updated"])
        if age > timedelta(days=2):
            status = {**status, "ok": False, "error": f"PC 수집기가 {age.days}일째 금투협을 못 올렸어요 (PC가 꺼져 있었나요?)"}
    except (KeyError, ValueError):
        pass
    return tag_kofia(jobs, keywords), status


# ───────────────────────── filtering / merging ─────────────────────────

_BRACKETS = re.compile(r"[\[(【<]([^\])】>]{1,30})[\])】>]")


def company_text(j: Job) -> str:
    """회사 이름 + 제목 괄호 속 이름. 헤드헌터가 올린 '[OO자산운용] 마케팅' 같은 공고도 잡기 위함."""
    return norm(j.company + " " + " ".join(_BRACKETS.findall(j.title)))


def company_ok(j: Job, p: Profile) -> bool:
    """1차 필터: 회사가 원하는 업종(예: 금융권)인지. 금투협은 전부 금융사라 통과."""
    if j.site == "kofia" or not p.company_keywords:
        return True
    hay = company_text(j)
    if any(norm(x) in hay for x in p.company_exclude):
        return False
    return any(norm(k) in hay for k in p.company_keywords)


def for_profile(jobs: Iterable[Job], p: Profile) -> list[Job]:
    """전체 수집 결과 중 이 사람의 조건에 맞는 것만 (키워드도 이 사람 것만 남김).
    순서: ① 회사 이름(업종) → ② 키워드 → ③ 제외어 → ④ 제목에 키워드."""
    excludes = [norm(x) for x in p.exclude]
    mine = set(p.keywords)
    out = []
    for j in jobs:
        if not company_ok(j, p):
            continue
        kws = [k for k in j.keywords if k in mine]
        # 추가 검색어(예: '카드 마케팅')로 찾은 공고는 제목에 든 내 키워드로 태그
        if set(j.keywords) & set(p.search_terms):
            t0 = norm(j.title)
            kws += [k for k in p.keywords if norm(k) in t0 and k not in kws]
        if not kws:
            continue
        t = norm(j.title)
        if any(x and x in t for x in excludes):
            continue
        if p.title_only and j.site != "kofia":
            in_title = [k for k in kws if norm(k) in t]
            if not in_title:
                continue
            kws = in_title  # 태그도 제목에 실제로 들어간 키워드만
        out.append(Job(**{**asdict(j), "keywords": kws}))
    return out


def dedupe(jobs: list[Job], jp_to_jk: dict[str, str]) -> list[Job]:
    """같은 공고가 여러 키워드로 잡히면 키워드만 합치고,
    잡플래닛이 잡코리아 공고를 그대로 가져온 경우엔 잡코리아 쪽만 남긴다."""
    merged: dict[str, Job] = {}
    for j in jobs:
        if j.key in merged:
            merged[j.key].keywords = sorted(set(merged[j.key].keywords) | set(j.keywords))
        else:
            merged[j.key] = Job(**{**asdict(j), "keywords": list(j.keywords)})
    for j in list(merged.values()):
        if j.site == "jobplanet" and (target := merged.get(f"jobkorea:{jp_to_jk.get(j.id)}")):
            target.keywords = sorted(set(target.keywords) | set(j.keywords))
            del merged[j.key]
    return list(merged.values())


def refilter_existing(db: dict, p: Profile, cfg: dict) -> dict:
    """설정(키워드·제외어·제목필터·사이트 on/off)을 바꾸면 이미 저장된 공고에도 바로 적용."""
    kept = []
    for rec in db.get("jobs", []):
        if site_mode(cfg, rec["site"]) == "off":
            continue
        job = Job(**{k: v for k, v in rec.items() if k in JOB_FIELDS})
        ok = for_profile([job], p)
        if ok:
            kept.append({**rec, "keywords": ok[0].keywords})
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
    jobs.sort(key=lambda j: (j["first_seen"], j.get("posted", ""), j["id"]), reverse=True)
    return {**db, "updated": stamp, "jobs": jobs}, new


# ───────────────────────── ntfy 알림 ─────────────────────────

def ntfy_topic(pid: str) -> str:
    """GitHub Secrets 에 NTFY_TOPIC_<프로필ID대문자> 로 넣은 채널 이름 (예: NTFY_TOPIC_GF)."""
    name = f"NTFY_TOPIC_{pid.upper()}"
    if v := os.getenv(name):
        return v.strip()
    try:  # 워크플로가 모든 secrets 를 JSON 으로 넘겨줌
        return str(json.loads(os.getenv("SECRETS_JSON") or "{}").get(name, "")).strip()
    except json.JSONDecodeError:
        return ""


def build_messages(new: list[dict], p: Profile, app_url: str, first_run: bool) -> list[dict]:
    """ntfy 로 보낼 메시지 목록 (각각 {title, message, click, tags})."""
    if not new or p.notify == "off":
        return []
    if first_run:
        return [{"title": "채용 알리미 연결 완료 ✅", "tags": ["tada"], "click": app_url,
                 "message": f"지금 올라와 있는 공고 {len(new)}건을 모아뒀어요.\n앞으로 새 공고가 뜨면 알려드릴게요."}]

    def line(j: dict) -> str:
        return f"[{SITE_NAMES[j['site']]}] {j['company']} — {j['title']}"

    counts: dict[str, int] = {}
    for j in new:
        for k in j.get("keywords") or []:
            counts[k] = counts.get(k, 0) + 1
    by_kw = " · ".join(f"{k} {n}" for k, n in counts.items())

    if p.notify == "each" and len(new) <= 10:
        return [{
            "title": f"[{SITE_NAMES[j['site']]}] {j['company']}",
            "message": j["title"] + (f"\n{j['deadline']}" if j.get("deadline") else ""),
            "click": j["url"], "tags": ["briefcase"],
        } for j in new]

    shown = new[:8]
    body = "\n".join("• " + line(j) for j in shown)
    if len(new) > len(shown):
        body += f"\n…외 {len(new) - len(shown)}건"
    return [{"title": f"새 채용공고 {len(new)}건 ({by_kw})", "message": body, "click": app_url, "tags": ["briefcase"]}]


def send_ntfy(topic: str, msg: dict) -> None:
    server = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    r = session.post(server, json={"topic": topic, **msg}, timeout=20)
    if not r.ok:
        print(f"[ntfy] 전송 실패 {r.status_code}: {r.text[:200]}", file=sys.stderr)


# ───────────────────────── main ─────────────────────────

def collect_all(cfg: dict, keywords: list[str], now: datetime) -> tuple[list[Job], dict[str, dict]]:
    pages = int(cfg.get("pages_per_keyword", 1))
    found: list[Job] = []
    status: dict[str, dict] = {}
    plan: dict[str, Callable[[], list[Job]]] = {
        "saramin": lambda: collect_saramin(keywords, pages),
        "jobkorea": lambda: collect_jobkorea(keywords, pages),
        "jobplanet": lambda: collect_jobplanet(keywords, pages),
        "kofia": lambda: collect_kofia_online(keywords, int(cfg.get("kofia_pages", 3))),
    }
    for site, fn in plan.items():
        mode = site_mode(cfg, site)
        if mode == "off":
            continue
        if mode == "pc":  # 금투협: PC가 올린 파일 사용
            jobs, status[site] = load_kofia_raw(keywords, now)
            found += jobs
            print(f"[{site}] PC 파일 {status[site]}")
            continue
        try:
            jobs = fn()
            found += jobs
            status[site] = {"ok": True, "count": len(jobs)}
            print(f"[{site}] {len(jobs)}건")
        except Exception as e:  # 한 사이트가 막혀도 나머지는 계속
            status[site] = {"ok": False, "count": 0, "error": str(e)[:300]}
            print(f"[{site}] 실패: {e}", file=sys.stderr)
    return found, status


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="저장·알림 없이 결과만 출력")
    args = ap.parse_args()

    cfg, profiles = load_config()
    if not profiles:
        print("config.yml 의 profiles 에 키워드를 하나 이상 적어주세요.", file=sys.stderr)
        return 1

    now = datetime.now(KST)
    all_keywords = list(dict.fromkeys(k for p in profiles for k in [*p.keywords, *p.search_terms]))
    found, status = collect_all(cfg, all_keywords, now)
    found = dedupe(found, _jp_to_jk)
    app_base = os.getenv("APP_URL", "")

    for p in profiles:
        mine = for_profile(found, p)
        if args.dry_run:
            print(f"\n=== {p.name} ({p.id}) : {len(mine)}건 ===")
            for j in mine:
                print(f"- [{SITE_NAMES[j.site]}] {j.company} | {j.title} | {j.posted} {j.deadline}")
            continue

        db: dict = {}
        if p.data_file.exists():
            db = json.loads(p.data_file.read_text(encoding="utf-8"))
        elif p.id == "me" and (old := DATA_DIR / "jobs.json").exists():  # 예전 파일 이어받기
            db = json.loads(old.read_text(encoding="utf-8"))
        first_run = not db.get("jobs")
        db = refilter_existing(db, p, cfg)
        db, new = merge(db, mine, int(cfg.get("keep_days", 60)), now)
        db |= {"profile": p.id, "name": p.name, "keywords": p.keywords, "sources": status}
        p.data_file.parent.mkdir(parents=True, exist_ok=True)
        p.data_file.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[{p.id}] 새 공고 {len(new)}건 / 전체 {len(db['jobs'])}건")

        topic = ntfy_topic(p.id)
        if topic:
            for msg in build_messages(new, p, f"{app_base}?p={p.id}" if app_base else "", first_run):
                send_ntfy(topic, msg)
                time.sleep(0.5)
        elif p.notify != "off" and new:
            print(f"[{p.id}] 알림 채널(NTFY_TOPIC_{p.id.upper()})이 설정되지 않아 알림을 건너뜀")
    return 0


if __name__ == "__main__":
    sys.exit(main())
