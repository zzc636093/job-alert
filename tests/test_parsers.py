"""실제 사이트 HTML 구조(2026-11 기준)로 만든 샘플로 파서를 검증한다.

    python -m pytest tests  (또는 python tests/test_parsers.py)
"""

import json
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scraper"))
import collect as c  # noqa: E402

FX = Path(__file__).parent / "fixtures"
read = lambda n: (FX / n).read_text(encoding="utf-8")  # noqa: E731


def test_kofia():
    jobs = c.parse_kofia(read("kofia.html"))
    assert [j.id for j in jobs] == ["43335", "43334", "43333"]
    assert jobs[0].company == "페블즈자산운용"
    assert jobs[0].title.startswith("[페블즈자산운용] 대체펀드 운용역")
    assert jobs[0].posted == "2026-11-30"
    assert jobs[0].url == "https://www.kofia.or.kr/brd/m_96/view.do?seq=43335"


def test_saramin():
    jobs = c.parse_saramin(read("saramin.html"))
    assert len(jobs) == 2
    j = jobs[0]
    assert (j.id, j.title, j.company) == ("55698042", "증권 IT Specialist 채용", "헌터파트너스(주)")
    assert j.posted == "2026-11-28" and j.deadline == "채용시"
    assert j.meta.startswith("서울 강남구 · 경력4년↑")


def test_jobkorea():
    jobs = c.parse_jobkorea(read("jobkorea.html"), today=date(2026, 11, 30))
    assert [j.id for j in jobs] == ["50397511", "50398937", "50440091"]
    assert jobs[0].title == "(주)퍼시픽캐피탈 투자운용역 경력 채용 공고"
    assert jobs[0].company == "㈜퍼시픽캐피탈"
    assert jobs[0].meta == "서울 강남구 · 캐피탈·대출, 펀드매니저 · 경력5년↑"
    assert jobs[2].posted == "2026-11-18" and jobs[2].deadline == "~12/19(토)"


def test_jobplanet_and_dedupe():
    jobs, jk = c.parse_jobplanet(json.loads(read("jobplanet.json")))
    assert jobs[0].title == "비트코인 선물 프랍 트레이더 모집"
    assert jobs[0].url == "https://www.jobplanet.co.kr/companies/529836/job_postings/1832017/slug"
    assert jobs[0].posted == "2026-11-14" and jobs[0].deadline == "~12/19"
    assert jk == {"1832017": "50352144"}
    # 잡코리아에 같은 공고가 있으면 잡플래닛 쪽은 빠짐
    jkjob = c.Job("jobkorea", "50352144", "x", "y", "u", keywords=["트레이더"])
    for j in jobs:
        j.keywords = ["선물"]
    out = c.dedupe([jkjob, *jobs], jk)
    assert {j.key for j in out} == {"jobkorea:50352144", "jobplanet:1850825"}
    assert jkjob.keywords == ["선물", "트레이더"]


def test_filter_and_merge():
    cfg = {"keywords": ["트레이더"], "exclude": ["트레이더스"], "title_only": True}
    jobs = c.parse_saramin(read("saramin.html"))
    for j in jobs:
        j.keywords = ["트레이더"]
    # '트레이더스'는 제외, IT Specialist는 제목에 키워드가 없어 title_only로 제외
    assert c.filter_jobs(jobs, cfg) == []
    cfg["title_only"] = False
    kept = c.filter_jobs(jobs, cfg)
    assert [j.id for j in kept] == ["55698042"]

    now = datetime(2026, 11, 30, 9, tzinfo=c.KST)
    db, new = c.merge({}, kept, 60, now)
    assert len(new) == 1 and db["jobs"][0]["first_seen"].startswith("2026-11-30")
    db2, new2 = c.merge(db, kept, 60, now)
    assert new2 == [] and len(db2["jobs"]) == 1


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
