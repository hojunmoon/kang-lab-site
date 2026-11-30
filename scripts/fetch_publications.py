"""
Google Scholar 프로필에서 논문 목록을 가져와 docs/publications.json으로 저장합니다.

로컬 실행:
    pip install -r requirements.txt
    python fetch_publications.py

GitHub Actions에서는 .github/workflows/update-publications.yml 이 이 스크립트를
주기적으로 실행하고, 결과를 자동으로 커밋합니다.

■ 차단 대응
GitHub Actions 러너 IP는 Google Scholar에 자주 차단됩니다. 차단되면 Scholar는
프로필 페이지 대신 "Sorry..." / 캡처 페이지를 돌려주는데, 예전에는 이걸 프로필로
착각하고 파싱하다가 예외로 죽었습니다(워크플로 빨간불). 지금은:

  1) 무료 프록시를 바꿔가며 최대 MAX_ATTEMPTS 회 재시도하고,
  2) 받아온 데이터가 말이 되는지(이름/논문 수) 검사한 뒤에만 파일을 쓰고,
  3) 끝까지 실패하면 기존 docs/publications.json을 그대로 둔 채 정상 종료(exit 0)합니다.

즉, Scholar가 막힌 날은 "사이트 데이터는 그대로, 워크플로는 성공"이 됩니다.
갱신이 며칠 밀리면 로그/요약에 경고가 남습니다.
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from scholarly import scholarly, ProxyGenerator
import scholarly.publication_parser as publication_parser

# ── 설정 ──────────────────────────────────────────────────────────────
# Google Scholar 프로필 URL에서 user=XXXXXXXX 부분이 SCHOLAR_ID 입니다.
# 예: https://scholar.google.com/citations?user=JHrp3gcAAAAJ -> JHrp3gcAAAAJ
#
# 아래 ID는 강미숙(Misook Kang) 교수님의 Google Scholar 프로필입니다.
# 본인 개인 프로필로 바꾸고 싶다면 이 값만 교체하면 됩니다.
SCHOLAR_ID = "JHrp3gcAAAAJ"

# 프록시를 바꿔가며 시도할 최대 횟수. 무료 프록시는 죽은 것이 섞여 있어
# 한 번에 성공하지 못하는 날이 많습니다. 1회당 30초 안팎이라 여유를 둡니다.
MAX_ATTEMPTS = 5

# 한 번의 요청에 기다릴 시간(초). 프록시가 느려도 여기서 끊고 다음 프록시로 넘어갑니다.
REQUEST_TIMEOUT = 20

# 프록시 하나로 재시도할 횟수. 기본값(5)은 403을 만났을 때 1~2분씩 쉬어가며
# 오래 매달리므로 줄입니다.
REQUEST_RETRIES = 2

# 저자 이름이 잘린 논문을 개별 페이지로 보강하는 시도 횟수 상한.
# 논문 수가 많은 저자는 이 기능 하나 때문에 전체 실행 시간이 너무 길어질
# 수 있어서, 최대 이만큼만 시도하고 나머지는 잘린 이름 그대로 둡니다.
MAX_AUTHOR_EXPANSIONS = 40

# 보강 요청이 이만큼 연속으로 실패하면(= 개별 논문 페이지도 막힌 상태)
# 남은 논문은 포기합니다. 잘린 이름은 그대로 두고, 쓸데없는 요청으로
# 차단 위험과 실행 시간을 늘리지 않기 위한 것입니다.
MAX_AUTHOR_EXPANSION_FAILURES = 3

# 시도 사이에 쉬는 시간(초). 프록시 풀이 갱신되고 구글이 잠시 띄운 차단이 풀리기를
# 기다리는 의미가 있어, 실패가 이어질수록 조금씩 늘립니다(최대 60초).
RETRY_BACKOFF_SECONDS = 20
RETRY_BACKOFF_MAX = 60

# 저장 전 검사 기준. 차단 페이지를 억지로 파싱했거나 일부만 받아온 응답이
# 기존 데이터를 덮어쓰지 않도록 막는 안전장치입니다.
MIN_PUBLICATIONS = 100        # 이보다 적으면 비정상 응답으로 봅니다.
MIN_KEEP_RATIO = 0.5          # 기존 논문 수의 절반 미만이면 비정상으로 봅니다.

OUTPUT_PATH = Path(__file__).resolve().parent.parent / "docs" / "publications.json"


def build_scholar_url(scholar_id: str, author_pub_id: str) -> str:
    """개별 논문의 Google Scholar 상세 페이지 링크를 생성합니다."""
    return (
        "https://scholar.google.com/citations?"
        f"view_op=view_citation&hl=en&user={scholar_id}&citation_for_view={author_pub_id}"
    )


def patch_author_names() -> None:
    """scholarly는 논문 목록 페이지를 가져올 때 제목/연도/저널만 파싱하고
    저자 이름은 버립니다 (개별 논문 페이지를 또 열어야 얻을 수 있는 구조라서).
    이미 받아온 같은 HTML 안에 저자 이름 줄이 그대로 들어있으므로,
    추가 요청 없이 그 줄만 더 읽어오도록 파서를 살짝 보강합니다.
    """
    original = publication_parser.PublicationParser._citation_pub

    def patched(self, __data, publication):
        publication = original(self, __data, publication)
        gray_lines = __data.find_all("div", class_="gs_gray")
        if gray_lines:
            publication["bib"]["author"] = gray_lines[0].text.strip()
        return publication

    publication_parser.PublicationParser._citation_pub = patched


def setup_proxy(attempt: int) -> None:
    """시도할 때마다 새 무료 프록시 목록으로 갈아끼웁니다.
    (한 번 물린 프록시를 계속 쓰면 다음 시도도 똑같이 실패합니다.)
    """
    print(f"  프록시 준비 중... ({attempt}/{MAX_ATTEMPTS}회차)")
    pg = ProxyGenerator()
    if not pg.FreeProxies():
        raise RuntimeError("무료 프록시 목록을 받지 못했습니다")
    scholarly.use_proxy(pg)
    print("  프록시 준비 완료")


def expand_truncated_authors(
    pub: dict, authors_text: str, expanded_so_far: int, failures_so_far: int
) -> tuple[str, bool]:
    """목록 페이지에서 저자 이름이 '…' 로 잘려있는 논문만, 그 논문의 개별
    페이지를 한 번 더 열어 전체 저자 목록을 가져옵니다. (실패해도 스크립트가
    멈추지 않고 잘린 이름을 그대로 씁니다. MAX_AUTHOR_EXPANSIONS를 넘거나
    연속 실패가 MAX_AUTHOR_EXPANSION_FAILURES에 닿으면 더 시도하지 않습니다.)

    반환값: (쓸 저자 문자열, 이번 요청이 실패했는지)
    """
    if not authors_text.rstrip().endswith(("…", "...")):
        return authors_text, False
    if expanded_so_far >= MAX_AUTHOR_EXPANSIONS:
        return authors_text, False
    if failures_so_far >= MAX_AUTHOR_EXPANSION_FAILURES:
        return authors_text, False
    try:
        filled = scholarly.fill(pub)
        full_author = filled.get("bib", {}).get("author", "")
        if full_author:
            return full_author.replace(" and ", ", "), False
    except Exception as e:
        print(f"  ↳ 저자 전체 목록 가져오기 실패, 잘린 목록 유지: {e}")
        return authors_text, True
    return authors_text, False


def fetch_author() -> dict:
    """Scholar에서 저자 정보 + 논문 목록을 한 번 가져옵니다.
    차단되면 scholarly가 예외를 던지거나(요청 실패), 프로필이 아닌 페이지를
    돌려주기도 합니다(이때는 이름/논문 수 검사에서 걸립니다).
    """
    print(f"  {SCHOLAR_ID} 저자 정보를 가져오는 중...")
    author = scholarly.search_author_id(SCHOLAR_ID)
    # sections=['publications']만 채우면 논문마다 추가 요청을 보내지 않고
    # 저자 페이지 목록에서 바로 제목/저널/연도/피인용수를 가져옵니다.
    # (개별 논문 fill()은 요청 수가 급격히 늘어 차단 위험이 커서 사용하지 않습니다.)
    author = scholarly.fill(
        author,
        sections=["basics", "indices", "publications"],
        sortby="year",
    )
    return author


def to_payload(author: dict) -> dict:
    """scholarly 결과를 사이트가 쓰는 JSON 스키마로 변환합니다."""
    pubs_raw = author.get("publications") or []
    print(f"  논문 {len(pubs_raw)}건 정리 중...")

    # 여기부터는 부가 기능(저자 보강)이라, 막힌 논문 하나 때문에 오래
    # 기다리지 않도록 재시도 횟수와 타임아웃을 줄입니다.
    scholarly.set_retries(REQUEST_RETRIES)
    scholarly.set_timeout(REQUEST_TIMEOUT)

    publications = []
    expanded_count = 0
    expansion_failures = 0
    for pub in pubs_raw:
        bib = pub.get("bib", {})
        author_pub_id = pub.get("author_pub_id", "")
        authors_text = bib.get("author", "")
        expanded, failed = expand_truncated_authors(
            pub, authors_text, expanded_count, expansion_failures
        )
        if failed:
            expansion_failures += 1
        elif expanded != authors_text:
            expanded_count += 1
            expansion_failures = 0
        publications.append(
            {
                "title": bib.get("title", ""),
                "authors": expanded,
                "year": str(bib.get("pub_year") or ""),
                "venue": bib.get("citation", bib.get("journal", "")),
                "num_citations": pub.get("num_citations", 0),
                "link": build_scholar_url(SCHOLAR_ID, author_pub_id) if author_pub_id else "",
            }
        )
    if expanded_count:
        print(f"  ↳ 저자 목록이 잘려있던 논문 중 {expanded_count}건, 전체 이름으로 보강함 (상한 {MAX_AUTHOR_EXPANSIONS}건)")
    if expansion_failures >= MAX_AUTHOR_EXPANSION_FAILURES:
        print("  ↳ 개별 논문 페이지가 막혀 저자 보강은 중단하고, 잘린 이름 그대로 저장합니다")

    # 연도 내림차순 정렬 (연도 정보 없는 항목은 맨 뒤로)
    publications.sort(key=lambda p: p["year"] or "0", reverse=True)

    return {
        "name": author.get("name", ""),
        "affiliation": author.get("affiliation", ""),
        "citedby": author.get("citedby", 0),
        "hindex": author.get("hindex", 0),
        "i10index": author.get("i10index", 0),
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "publications": publications,
    }


def load_previous() -> dict:
    """기존 파일을 읽습니다. (비교·안전장치용. 없거나 깨졌으면 빈 dict)"""
    try:
        return json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def data_age_days(previous: dict) -> int | None:
    """기존 데이터가 며칠 전 것인지. (updated 필드를 못 읽으면 None)"""
    try:
        saved = datetime.strptime(str(previous.get("updated") or ""), "%Y-%m-%d").date()
    except ValueError:
        return None
    return (datetime.now(timezone.utc).date() - saved).days


def write_atomic(data: dict) -> None:
    """쓰다가 중간에 죽어도 기존 파일이 깨지지 않도록 임시 파일에 쓴 뒤 바꿔치기합니다."""
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(OUTPUT_PATH)


def check_plausible(data: dict, previous: dict) -> tuple[bool, str]:
    """받아온 데이터가 기존 사이트 데이터를 덮어써도 될 만한지 검사합니다."""
    pubs = data.get("publications") or []
    if not str(data.get("name") or "").strip():
        return False, "저자 이름이 비어 있음 (프로필 페이지가 아닌 응답일 가능성)"
    if len(pubs) < MIN_PUBLICATIONS:
        return False, f"논문이 {len(pubs)}건뿐 (최소 {MIN_PUBLICATIONS}건 기대)"
    prev_count = len(previous.get("publications") or [])
    if prev_count and len(pubs) < prev_count * MIN_KEEP_RATIO:
        return False, f"논문이 기존 {prev_count}건에서 {len(pubs)}건으로 급감 (일부만 받아온 것으로 판단)"
    return True, ""


def report_skip(reason_lines: list[str], previous: dict) -> None:
    """갱신을 건너뛴 사실을 로그·요약·경고로 남깁니다."""
    age = data_age_days(previous)
    saved = previous.get("updated") or "?"
    print("\nGoogle Scholar 데이터를 새로 받아오지 못해 이번 갱신은 건너뜁니다.")
    print(f"기존 docs/publications.json(마지막 갱신 {saved})은 그대로 유지되며, 사이트에는 그 데이터가 계속 보입니다.")
    for line in reason_lines:
        print(f"  · {line}")

    if os.environ.get("GITHUB_ACTIONS") == "true":
        # 워크플로를 실패시키지 않되, 실행 화면에는 경고로 눈에 띄게 남깁니다.
        print(
            "::warning title=Google Scholar 접근 차단::"
            f"논문 데이터를 새로 받아오지 못해 기존 publications.json(마지막 갱신 {saved})을 유지했습니다. "
            "대개 GitHub Actions IP 차단 때문이고, 다음 예약 실행에서 다시 시도합니다."
        )
        # 며칠씩 밀리면(= 차단이 길어지면) 더 눈에 띄게 알립니다.
        if age is not None and age >= 7:
            print(
                f"::warning title=논문 데이터가 {age}일째 갱신되지 않음::"
                "Google Scholar 접근이 계속 막혀 기존 데이터를 쓰고 있습니다. 실행 로그를 확인하세요."
            )
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            try:
                with open(summary_path, "a", encoding="utf-8") as f:
                    f.write("### ⚠️ publications 갱신 건너뜀\n\n")
                    f.write(
                        f"Google Scholar 데이터를 받아오지 못해 기존 `docs/publications.json`"
                        f"(마지막 갱신 {saved})을 유지했습니다.\n\n"
                    )
                    for line in reason_lines:
                        f.write(f"- {line}\n")
            except Exception:
                pass


def main() -> int:
    patch_author_names()
    scholarly.set_retries(REQUEST_RETRIES)
    scholarly.set_timeout(REQUEST_TIMEOUT)

    previous = load_previous()
    prev_count = len(previous.get("publications") or [])
    if prev_count:
        print(f"기존 데이터: 논문 {prev_count}건 (updated {previous.get('updated', '?')})")

    reasons: list[str] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = time.monotonic()
        try:
            setup_proxy(attempt)
            author = fetch_author()
            data = to_payload(author)
        except Exception as e:
            elapsed = time.monotonic() - started
            msg = f"{attempt}회차 실패({elapsed:.0f}초): {type(e).__name__}: {e}"
            print(f"  ✗ {msg}")
            reasons.append(msg)
            if attempt < MAX_ATTEMPTS:
                wait = min(RETRY_BACKOFF_SECONDS * attempt, RETRY_BACKOFF_MAX)
                print(f"  {wait}초 쉬었다가 다시 시도합니다...")
                time.sleep(wait)
            continue

        ok, why = check_plausible(data, previous)
        if not ok:
            msg = f"{attempt}회차 응답이 비정상: {why}"
            print(f"  ✗ {msg}")
            reasons.append(msg)
            if attempt < MAX_ATTEMPTS:
                wait = min(RETRY_BACKOFF_SECONDS * attempt, RETRY_BACKOFF_MAX)
                print(f"  {wait}초 쉬었다가 다시 시도합니다...")
                time.sleep(wait)
            continue

        write_atomic(data)
        print(f"\n저장 완료 → {OUTPUT_PATH} ({len(data['publications'])}건)")
        if prev_count:
            print(
                f"  논문 {prev_count} → {len(data['publications'])}건, "
                f"피인용 {previous.get('citedby', '?')} → {data.get('citedby', '?')}"
            )
        return 0

    report_skip(reasons, previous)
    return 0


if __name__ == "__main__":
    sys.exit(main())
