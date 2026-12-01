#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
legal_monitor.py - ESG 법률 모니터링 (의안정보시스템 + 국가법령정보센터)

* 의안  : 열린국회정보 Open API(의안정보)로 목록 수집 + 의안정보시스템(likms) 상세페이지에서
          '제안이유 및 주요내용'·정부이송/공포 일자 확보
* 법령  : 국가법령정보센터 Open API(lawSearch / lawService)로 공포일 기준 목록·제개정이유 수집
* 분류  : (0) 이름 키워드 사전 필터(제외어 -> 포함어, 호출 없음)
          (1) Gemini 이름 선별(관대하되 업종 무관 건은 제외, 호출 1회에 100건)
          (2) Gemini 본문 판별: 회사 업종(도소매 유통) 기준으로 ENV_REG / DISC_MANDATE / SOC_CONTRIB / IRRELEVANT
              + 제·개정 배경, 주요 내용 요약. 근거 인용문이 원문에서 확인되지 않으면 IRRELEVANT.
* 상태  : 적재된 의안은 삭제하지 않고 단계를 갱신한다.
          접수 -> 본회의 심의 -> 정부이송 -> 공포, 또는 폐기·부결·철회 시 '종료'(사유·일자 저장)
* 저장  : docs/legal/bills.json, laws.json, meta.json, state.json  (원문 전체는 저장하지 않고 요약만 저장)
* 최근 2개년(기본 730일) 먼저 적재, 이후 매 실행마다 신규/변경분만 Gemini 호출. 호출 상한에 걸려도 다음 실행에서 이어감.

필요 환경변수
  ASSEMBLY_API_KEY  열린국회정보 인증키 (open.assembly.go.kr, 즉시 발급)
  LAW_OC            국가법령정보센터 Open API 인증값(OC, 신청 시 사용한 이메일 ID)
  GEMINI_API_KEY    (선택: GEMINI_MODEL, GEMINI_MIN_INTERVAL)
  LAW_REFERER       (선택) 법제처에 등록한 도메인. 지정하면 Referer 헤더로 전송

사용 예
  python scripts/legal_monitor.py --diagnose          # Gemini 호출 없이 API 연결/필드/본문 추출 점검
  python scripts/legal_monitor.py                      # 초기 적재 + 일일 갱신(동일 명령)
  python scripts/legal_monitor.py --only bills --max-calls 40
  python scripts/legal_monitor.py --recheck            # 이미 적재된 건을 새 기준으로 재판별(무관 건 제거)
  python scripts/legal_monitor.py --no-prefilter       # 키워드 사전 필터 끄기
이메일은 발송하지 않는다.
"""
import os
import re
import sys
import json
import html as htmllib
import time
import argparse
import datetime as dt
from collections import Counter

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import esg_classifier as clf  # noqa: E402  (parse_response / evidence_in_text / make_gemini_caller 재사용)

ASSEMBLY_BASE = "https://open.assembly.go.kr/portal/openapi/"
BILL_SERVICE = os.environ.get("ASSEMBLY_BILL_SERVICE", "TVBPMBILL11")  # 의안정보(통합) 서비스명
LAW_SEARCH = "https://www.law.go.kr/DRF/lawSearch.do"
LAW_SERVICE = "https://www.law.go.kr/DRF/lawService.do"
LAW_BODY_URL = "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=%s"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept-Language": "ko-KR,ko;q=0.9"}

CATEGORIES = ("ENV_REG", "DISC_MANDATE", "SOC_CONTRIB")
CATEGORY_LABEL = {"ENV_REG": "환경규제", "DISC_MANDATE": "의무공시", "SOC_CONTRIB": "사회공헌"}

TRIAGE_BATCH = 100   # 이름 선별은 1회 호출에 100건 (22대 법률안이 많아 호출 수 절감)
CLASSIFY_BATCH = 4
TEXT_LIMIT = 3000

# ============================================================================ 공통 유틸
KST = dt.timezone(dt.timedelta(hours=9))


def today_kst():
    return dt.datetime.now(KST).date()


def ymd(s):
    """'20241124' / '2024-11-24' / '2024.11.24' -> '2024-11-24' (실패 시 '')"""
    if not s:
        return ""
    m = re.search(r"(\d{4})\D?(\d{2})\D?(\d{2})", str(s))
    return "%s-%s-%s" % m.groups() if m else ""


def g(row, *names, default=""):
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            return v
    return default


def strip_tags(s):
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = htmllib.unescape(s)
    s = re.sub(r"[ \t\u00a0\u3000]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def flatten_text(obj, out=None):
    """중첩 dict/list 안의 문자열을 모두 모은다 (법령 JSON 본문용)."""
    if out is None:
        out = []
    if isinstance(obj, str):
        t = obj.strip()
        if t:
            out.append(t)
    elif isinstance(obj, list):
        for x in obj:
            flatten_text(x, out)
    elif isinstance(obj, dict):
        for v in obj.values():
            flatten_text(v, out)
    return out


def http_get(url, params=None, headers=None, timeout=40, tries=3):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=headers or UA, timeout=timeout)
            if r.status_code >= 500:
                raise RuntimeError("HTTP %d" % r.status_code)
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError("요청 실패: %s (%s)" % (url.split("?")[0], str(last)[:80]))


class SourceError(Exception):
    """한 출처(의안/법령) 전체를 못 쓰는 오류 (키 오류·IP 검증 실패 등)."""


# ============================================================================ 의안: 열린국회정보
def _assembly_rows(data, service):
    """열린국회정보 JSON -> (rows, total, code, message)"""
    if "RESULT" in data and service not in data:  # 오류 응답
        res = data["RESULT"]
        return [], 0, res.get("CODE", ""), res.get("MESSAGE", "")
    blocks = data.get(service) or []
    total, code, msg, rows = 0, "", "", []
    for b in blocks:
        for h in b.get("head", []) or []:
            if "list_total_count" in h:
                total = int(h["list_total_count"])
            if "RESULT" in h:
                code, msg = h["RESULT"].get("CODE", ""), h["RESULT"].get("MESSAGE", "")
        if "row" in b:
            rows = b["row"]
    return rows, total, code, msg


def fetch_bill_rows(key, ages, since, page_size=1000, service=None, max_pages=60):
    """의안 목록(법률안 위주 필터는 호출측). since: 'YYYY-MM-DD' 이후 접수분만."""
    service = service or BILL_SERVICE
    out = []
    for age in ages:
        page = 1
        while page <= max_pages:
            r = http_get(ASSEMBLY_BASE + service,
                         params={"KEY": key, "Type": "json", "pIndex": page, "pSize": page_size, "AGE": age})
            try:
                data = r.json()
            except Exception:
                raise SourceError("의안 API 응답이 JSON이 아닙니다: " + r.text[:100])
            rows, total, code, msg = _assembly_rows(data, service)
            if code.startswith("ERROR"):
                raise SourceError("의안 API 오류 %s: %s" % (code, msg))
            if code == "INFO-200" or not rows:
                break
            out.extend(rows)
            if page * page_size >= total:
                break
            page += 1
    return [r for r in out if ymd(g(r, "PROPOSE_DT")) >= since]


def is_law_bill(row):
    return "법률안" in g(row, "BILL_NAME") or g(row, "BILL_NAME").endswith("법안")


def bill_target_law(name):
    """'법인세법 일부개정법률안(홍길동의원 등 10인)' -> '법인세법'"""
    n = re.sub(r"\(.*?\)\s*$", "", name or "").strip()
    n = re.sub(r"\s*(전부개정|일부개정|폐지|제정)?\s*법률안\s*$", "", n).strip()
    return n


LIKMS = "https://likms.assembly.go.kr"
BILL_DETAIL_API = "BILLINFODETAIL"   # 의안 상세정보(본회의·정부이송·공포 일자) - 열린국회정보
_LIKMS_UA = {"User-Agent": UA["User-Agent"], "Accept-Language": "ko-KR,ko;q=0.9"}


def fetch_bill_dates(bill_id):
    """열린국회정보 BILLINFODETAIL -> {'transfer','promulgation','promulgation_no','plenary_date','plenary_result'}. 실패 시 None."""
    key = os.environ.get("ASSEMBLY_API_KEY", "")
    if not (key and bill_id):
        return None
    try:
        r = http_get(ASSEMBLY_BASE + BILL_DETAIL_API,
                     params={"KEY": key, "Type": "json", "pIndex": 1, "pSize": 1, "BILL_ID": bill_id},
                     timeout=30, tries=2)
        rows, _t, code, _m = _assembly_rows(r.json(), BILL_DETAIL_API)
    except Exception as e:  # noqa: BLE001
        print("    [의안 일정 조회 실패] %s" % str(e)[:80])
        return None
    if not rows:
        return None
    x = rows[0]
    return {"transfer": ymd(g(x, "GVRN_TRSF_DT")), "promulgation": ymd(g(x, "PROM_DT")),
            "promulgation_no": str(g(x, "PROM_NO")), "plenary_date": ymd(g(x, "RGS_RSLN_DT")),
            "plenary_result": g(x, "RGS_CONF_RSLT")}


def parse_bill_summary_html(html):
    """likms billInfo 탭 조각 -> '제안이유 및 주요내용' 텍스트 (<pre id="prntSummary">)."""
    m = re.search(r'(?is)<pre[^>]+id=["\']prntSummary["\'][^>]*>(.*?)</pre>', html)
    if not m:
        return ""
    t = htmllib.unescape(re.sub(r"(?s)<[^>]+>", " ", m.group(1)))
    t = re.sub(r"^\s*제안이유\s*및\s*주요내용\s*", "", t)
    return re.sub(r"\s+", " ", t).strip()[:TEXT_LIMIT * 2]


def fetch_bill_summary(bill_id):
    """의안정보시스템(likms)의 제안이유 및 주요내용.
    상세페이지는 세션+CSRF 토큰이 필요한 AJAX 구조라 (1) 페이지로 토큰/숨은 입력값 확보 -> (2) billInfo 탭을 POST 로 받는다.
    실패 시 ''."""
    try:
        s = requests.Session()
        s.headers.update(_LIKMS_UA)
        page = s.get("%s/bill/bi/billDetailPage.do" % LIKMS, params={"billId": bill_id, "currMenuNo": "2600044"}, timeout=30)
        h = page.text
        tok = re.search(r'name="_csrf" content="([^"]+)"', h)
        if not tok:
            print("    [의안 본문 실패] CSRF 토큰을 찾지 못함 (HTTP %s)" % page.status_code)
            return ""
        form = dict(re.findall(r'<input type="hidden" id="(\w+)" name="\w+" value="([^"]*)"', h))
        form.setdefault("billId", bill_id)
        r = s.post(LIKMS + "/bill/bi/bill/detail/billInfo.do", data=form, timeout=30,
                   headers={"X-CSRF-TOKEN": tok.group(1), "Referer": page.url, "Origin": LIKMS, "Accept": "*/*"})
        if r.status_code != 200:
            print("    [의안 본문 실패] billInfo HTTP %s" % r.status_code)
            return ""
        return parse_bill_summary_html(r.text)
    except Exception as e:  # noqa: BLE001
        print("    [의안 본문 실패] %s" % str(e)[:80])
        return ""


def fetch_bill_detail(row, text=True, dates=True):
    """-> {'text': 제안이유 및 주요내용, 'transfer','promulgation','promulgation_no'}. 둘 다 못 얻으면 None.
    text=False 면 likms 를 호출하지 않는다(일정만 최신화)."""
    bid = str(g(row, "BILL_ID"))
    if not bid:
        return None
    det = {"text": "", "transfer": "", "promulgation": "", "promulgation_no": ""}
    if dates:
        d = fetch_bill_dates(bid)
        if d:
            det.update({k: d[k] for k in ("transfer", "promulgation", "promulgation_no")})
    if text:
        det["text"] = fetch_bill_summary(bid)
    if not (det["text"] or det["transfer"] or det["promulgation"]):
        return None
    return det


# ============================================================================ 법령: 국가법령정보센터
def _law_headers():
    h = dict(UA)
    ref = os.environ.get("LAW_REFERER")
    if ref:
        h["Referer"] = ref
    return h


def fetch_law_rows(oc, since, until, display=100, max_pages=80):
    """공포일자(ancYd) 범위 내 법령 목록. 연혁(1)/시행예정(2)/현행(3) 모두 조회 후 일련번호로 중복 제거."""
    seen, out = set(), []
    rng = "%s~%s" % (since.replace("-", ""), until.replace("-", ""))
    for nw in ("3", "2", "1"):
        page = 1
        while page <= max_pages:
            r = http_get(LAW_SEARCH, params={"OC": oc, "target": "law", "type": "JSON", "display": display,
                                              "page": page, "sort": "ddes", "ancYd": rng, "nw": nw},
                         headers=_law_headers())
            try:
                data = r.json()
            except Exception:
                raise SourceError("법령 API 응답이 JSON이 아닙니다: " + r.text[:100])
            if "result" in data and "LawSearch" not in data:
                raise SourceError("법령 API 오류: %s / %s" % (data.get("result"), data.get("msg", "")))
            body = data.get("LawSearch", {})
            rows = body.get("law") or []
            if isinstance(rows, dict):
                rows = [rows]
            total = int(str(body.get("totalCnt", "0") or "0"))
            for row in rows:
                mst = str(g(row, "법령일련번호"))
                if mst and mst not in seen:
                    seen.add(mst)
                    out.append(row)
            if not rows or page * display >= total:
                break
            page += 1
    return out


def fetch_law_detail(oc, mst):
    """제개정이유 + 개정문(없으면 조문 앞부분) 텍스트. 실패 시 ''."""
    try:
        r = http_get(LAW_SERVICE, params={"OC": oc, "target": "law", "MST": mst, "type": "JSON"},
                     headers=_law_headers(), timeout=40, tries=2)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        print("    [법령 상세 실패] %s" % str(e)[:80])
        return ""
    law = data.get("법령", data)
    parts = []
    for k in ("제개정이유", "개정문"):
        if k in law:
            parts += flatten_text(law[k])
    if not parts and "조문" in law:
        parts = flatten_text(law["조문"])
    return re.sub(r"\s+", " ", " ".join(parts)).strip()[:TEXT_LIMIT * 2]


# ============================================================================ Gemini 프롬프트
COMPANY = """[회사 프로필]
- 도소매 유통업: 편의점, SSM(기업형 슈퍼마켓), 홈쇼핑, 오프라인 기반 이커머스. 자체 상품(PB)·식품·생활용품 취급, 전국 점포·물류센터·배송 차량 운영.
- 상장 기업집단 계열사로 기업의 ESG·지속가능성 공시, 환경·소비자 규제, 세제의 직접 적용 대상.
- 이 회사의 ESG 담당자가 '우리 사업의 의무·비용·공시·세무 처리가 실제로 바뀌는가'를 기준으로 법령을 모니터링한다."""

GUIDE = """[분류 기준] 아래 3개 영역 중 하나에 '이 회사(필수소비재 도소매 유통업)의 사업·의무·비용·공시에 직접 영향'을 줄 때만 선택한다.
법령·의안의 이름(큰 틀)이 아니라 '이번 제·개정의 세부 내용'으로 판단한다.

1. ENV_REG (환경규제) - 선택하는 경우
- 포장재·일회용품·플라스틱·비닐봉투·일회용컵 등 판매업자·유통업자의 포장·자원순환 의무, 생산자책임재활용(EPR)·재활용부과금·폐기물부담금 중 유통회사(판매자·PB 상품 판매자)가 지는 의무
- 기업의 온실가스 배출 관리·보고(목표관리제, 배출권거래제), 환경정보공개제도 등에 보고하는 에너지·온실가스·폐기물 배출량 데이터의 산정·보고 기준
- 이 회사가 도입할 수 있는 재생에너지: 태양광·태양열 발전 설치, PPA(전력구매계약), REC(재생에너지 공급인증서), 녹색프리미엄
- 대규모 건물·사업장(점포·물류센터)의 에너지 사용 규제: 에너지사용계획, 에너지진단, 에너지 사용량 신고·목표관리, 건물 에너지효율 기준
- 냉매·냉장냉동설비, 음식물류·식품 폐기물 감량 등 점포·물류 운영과 직접 접점이 있는 환경 규제
- 환경성적표지, 친환경 인증, 그린워싱(부당한 환경성 표시·광고) 규제
- PB(자체 브랜드) 상품을 제조 위탁·판매하는 자로서 직접 지는 의무: PB 식품·생활용품의 포장·재질 표시, 환경성 표시, 유해물질 함유 기준·표시 등

2. DISC_MANDATE (의무공시) - 선택하는 경우
- 지속가능성 공시(KSSB 등 기후 관련 공시), 자연자본·생물다양성 공시
- 자본시장법·외부감사법·상법에 따른 상장사/대기업의 ESG·기후 정보 공시, 이사회·주주·지배구조(Governance) 관련 의무, 공시 범위·시기·제재

3. SOC_CONTRIB (사회공헌) - 선택하는 경우 (매우 엄격하게 적용)
- 법인세법(시행령·시행규칙 포함)상 기업 기부금의 손금산입 '일반 규정'(한도·대상 범위·이월공제) 변경
- 상증세법상 공익법인의 출연재산 사용·공시·사후관리 등 '기업 계열 공익재단'에 일반적으로 적용되는 규정
- 공익법인법·기부금품법 개정 중 이 회사가 공익법인에 기부금을 집행하거나 사회공헌사업을 하는 데 직접 영향을 주는 사항(기부금 접수·사용·공시, 출연, 사업 수행 요건 등)
- 조세특례제한법은 위 내용(기업이 공익재단을 통해 기부금을 집행하거나 사회공헌사업을 하는 데 일반적으로 적용되는 세제)을 직접 바꾸는 경우에만 SOC_CONTRIB. 그 외 조세특례제한법 개정은 환경·에너지·투자·R&D 등 어떤 주제든 모두 IRRELEVANT.

4. IRRELEVANT (해당없음) - 아래는 반드시 IRRELEVANT
(가) 공통
- 농업·임업·축산·어업·광업·건설업·제조업·화학산업 등 '다른 특정 업종'만을 대상으로 하는 지원·규제 (영농, 가업상속공제, 건설폐기물, 농림축산부산물, 토양오염, 잔류성오염물질 등)
- 개인 소득세·상속·증여, 가업·영농 승계(가업상속공제 대상 확대 포함), 중소기업 투자세액공제·분할납부 등 중소기업 전용 특례, 출산장려금·고용·투자 세액공제, 중고품·재화 매입 부가가치세 등 일반 조세특례
- 공공부문(정부·지자체·공공기관) 사업·조직 신설, 연구개발 지원, 정부 위원회·전담기관·지원센터 설치 등 민간 유통기업의 의무 변화가 없는 것
- 규제 재검토기한 정비·해제, 서식 정비, 용어·명칭 변경, 공고·통지 방식 변경 등 실질적인 의무·기준 변화가 없는 일괄·타법개정
- 'ESG', '친환경', '재활용', '기부', '표시·광고' 같은 단어가 있어도 위 1~3번 중 하나에 직접 해당하지 않으면 IRRELEVANT

(나) 환경 분야 법령이라도 아래 세부 주제는 IRRELEVANT (유통업 점포·물류·판매 활동과 무관한 산업·공공 영역)
- 폐기물관리법 계열(폐기물의 국가 간 이동법 포함): 폐기물 수집·운반업자·처리업자의 안전기준·영업·실적 관리, 청소차량 장비, 처리현장정보 입력, 의료폐기물, 폐기물 수출입·우수재활용시설, 성토·복토·매립, 불법 투기 처벌, 폐기물 사용 시멘트·재활용 골재, 생활폐기물 반입·반출과 지자체 수집 지원. (유통회사가 보고하는 폐기물 배출량 데이터나 EPR 의무가 바뀌는 경우만 예외적으로 ENV_REG)
- 대기환경보전법 계열: 전기·수소차 등 저공해차 충전시설의 설치·등록·관리·과태료, 주유소 VOC, 시멘트 소성시설 등 특정 산업·배출시설의 배출허용기준·설치 의무
- 물환경보전법·하천법·환경오염시설통합관리법: 산업단지·폐수배출시설·비점오염원·완충저류시설·하천 점용·통합관리사업장 배출기준
- 에너지이용 합리화법 계열: 보일러·압력용기 등 검사대상기기·열사용기자재의 검사·안전·관리자 지정. (태양광·태양열, PPA, REC, 대규모 건물 에너지 사용 규제가 바뀌는 경우만 ENV_REG)
- 재생에너지 발전사업 허가, 재생에너지 도시·녹색융합클러스터 조성 등 에너지 공급 측·산업단지 육성 제도
- 화학물질의 등록 및 평가 등에 관한 법률 계열: 화학물질 제조·수입자의 등록·공동등록 협의체·비용 분담·분쟁 조정·대리인 제도, 중소기업 유해화학물질 저감 지원 (PB 상품 판매자에게 직접 의무가 생기는 경우만 ENV_REG)
- 환경오염피해 배상책임 및 구제법: 환경오염시설 사업자·보험회사의 환경책임보험·피해 준비금·보상 기준
- 전기·전자제품 및 자동차 자원순환법: 대형 가전 설치 시 무상회수, 거점수거센터, 재활용업자의 재활용 방법·기준, 자동차 재활용 등 가전·자동차 제조·판매·재활용업자 대상 사항 (필수소비재 유통업과 무관). 이 회사가 판매하는 소형 전기·전자제품·배터리의 판매자 회수 의무가 바뀌는 경우만 ENV_REG
- 조세특례제한법상 친환경차 개별소비세 감면, 철강·반도체·핵심광물 등 특정 산업 세액공제, 해상풍력 선박 관세 등 특정 산업·품목 세제 지원

(다) 표시·광고 분야
- 식품 등의 표시·광고법, 먹는물관리법 등 식품 표시·광고 규정은 그린워싱(친환경·탄소·재활용 등 환경성 표시·광고)에 관한 내용일 때만 ENV_REG. 알레르기 유발물질, 내용량 표시, AI 가상광고, 부당광고 모니터링·소비자 알림, 광고 금지 대상 등 일반 식품 안전·광고 규제는 IRRELEVANT
- 표시·광고 공정화법도 환경성 표시·광고(그린워싱)와 직접 관련된 개정일 때만 ENV_REG

(라) 세제·공익법인 분야
- 법인세법(시행령·시행규칙 포함): 기부금 손금산입 또는 이 회사의 지배구조(Governance) 평가와 관련된 내용일 때만 선택. 업무추진비·상품권, 스마트공장, 부동산투자회사, 정책금융기관 기금 출연, 세율·과세표준 등 그 밖의 세무 규정은 IRRELEVANT
- 공익법인의 설립·운영에 관한 법률: 임원 결격사유·자격 연령, 설립 허가 절차, 주무관청 감독 행정 등 공익법인 내부 운영 사항은 IRRELEVANT
- 고향사랑 기부금, 지방자치단체·인구감소지역·지방대학·경로당 등 특정 수혜처에 대한 기부금 세액공제·특례
- 특정 산업·사업 지원 법인·기금·위원회·테스트베드 운영 비영리법인 등에 대한 출연·후원·무상제공 손금산입·증여세 면제 (반도체 실증, 미래차 부품 전환기금, 국제문화행사 조직위원회 등)
- 학교법인·사회복지법인·어린이집 등 특정 법인의 재산 양도·해산·잔여재산 처분 특례, 지방자치단체 출자·출연 법인의 기탁금품 심의 절차

[주의사항]
- 판단 질문: "이 개정으로 편의점·SSM·홈쇼핑·이커머스를 운영하는 이 회사(필수소비재 도소매 유통, PB 상품 판매)의 의무, 비용, 공시·보고 데이터, 지배구조, 공익재단을 통한 기부금 집행 세무 처리가 실제로 바뀌는가?" 아니오(또는 불분명)이면 IRRELEVANT.
- 법령의 큰 틀(법 이름)이 위 영역에 속하더라도 이번 개정의 세부 내용이 위 (가)~(라)에 해당하면 IRRELEVANT.
- 여러 영역에 걸치면 직접 영향이 가장 큰 영역 1개만 선택.
- 추측하지 말고 제공된 텍스트의 명확한 근거만 바탕으로 판단. 애매하면 IRRELEVANT."""


def build_triage_prompt(items):
    L = ["당신은 유통기업 ESG 실무 담당자를 돕는 법령 선별 보조자입니다.", "", COMPANY, "",
         "아래 법령/의안의 '이름과 기본정보'만 보고, 이 회사에 영향을 줄 수 있는 다음 3개 영역과 관련될 가능성이 있는지 1차로 거릅니다.",
         "- 환경규제: 포장재·일회용품·자원순환(판매·유통업자 의무), 온실가스·배출권·에너지, 환경성적표지·그린워싱(표시광고)",
         "- 의무공시: 지속가능성·기후·자연자본 공시, 자본시장법·외부감사법·상법상 공시",
         "- 사회공헌: 법인세법 기부금, 상증세법 공익법인, 기부금품법",
         "제목만으로 판단이 어렵더라도 위 영역을 다룰 수 있는 일반 법(법인세법, 상증세법, 자본시장법, 폐기물·자원순환 관련 법, 표시광고법 등)은 maybe=true 입니다.",
         "다음은 maybe=false 입니다: 농림·축산·어업·광업·건설 등 타 업종 전용 법, 특정 기관/지역/개인 대상 제도(고향사랑기부 등),",
         "토양·하수·잔류성오염물질 등 공공·산업 오염 관리, 형사·가사·국방·교육·일반 행정조직 등 명백히 무관한 것.",
         "", "[항목]"]
    for i, it in enumerate(items, 1):
        L.append("%d. [%s] %s | %s" % (i, it.get("kind", ""), it.get("name", ""), it.get("meta", "")))
    L += ["", '출력: JSON 배열만. 예: [{"id":1,"maybe":true},{"id":2,"maybe":false}]  (id는 위 번호, 모든 항목 포함)']
    return "\n".join(L)


def build_classify_prompt(items):
    L = ["당신은 유통기업 ESG 실무 담당자를 돕는 법령 분류 보조자입니다. 아래 회사 프로필과 기준에 따라 각 항목을 분류하고 요약하세요.",
         "", COMPANY, "", GUIDE, "", "[항목]"]
    for i, it in enumerate(items, 1):
        L.append("--- %d ---" % i)
        L.append("구분: %s" % it.get("kind", ""))
        L.append("이름: %s" % it.get("name", ""))
        if it.get("meta"):
            L.append("기본정보: %s" % it["meta"])
        L.append("본문(%s): %s" % (it.get("text_label", "본문"), it.get("text", "")[:TEXT_LIMIT]))
    L += ["",
          "출력: JSON 배열만. 항목당 객체 1개, 필드는 다음과 같습니다.",
          '{"id": 번호, "category": "ENV_REG|DISC_MANDATE|SOC_CONTRIB|IRRELEVANT",',
          ' "evidence": "분류 근거가 되는 문장을 본문에서 글자 그대로 인용(60자 이내). IRRELEVANT면 빈 문자열",',
          ' "reason": "분류 이유 한 줄. 이 회사(유통업)에 어떤 의무/비용/세무 영향이 있는지 포함",',
          ' "background": "제·개정 배경 1~2문장. 본문에 있는 내용만, 없으면 빈 문자열",',
          ' "summary": "주요 내용 핵심 2~4개를 \' / \' 로 구분해 간결하게. 본문에 있는 내용만"}',
          "IRRELEVANT 이면 background/summary 는 빈 문자열로 둡니다. 모든 항목을 포함하세요."]
    return "\n".join(L)


def triage(items, call):
    """-> list[bool|None] (None: 호출/응답 실패 -> 다음 실행에서 재시도)"""
    raw = call(build_triage_prompt(items), timeout=120)
    res = clf.parse_response(raw)
    if res is None:
        return None
    out = []
    for i in range(1, len(items) + 1):
        row = res.get(i)
        out.append(None if row is None else bool(row.get("maybe")))
    return out


def classify(items, call):
    """-> list[dict|None]: {'category','reason','background','summary','evidence'} / None(실패). 근거 미확인 시 IRRELEVANT."""
    raw = call(build_classify_prompt(items), timeout=180)
    res = clf.parse_response(raw)
    if res is None:
        return None
    out = []
    for i, it in enumerate(items, 1):
        row = res.get(i)
        if row is None:
            out.append(None)
            continue
        cat = str(row.get("category", "")).strip().upper()
        if cat not in CATEGORIES:
            out.append({"category": "IRRELEVANT", "reason": str(row.get("reason", ""))[:120], "background": "", "summary": ""})
            continue
        if any(k in it.get("name", "") for k in SOC_ONLY_LAWS) and cat != "SOC_CONTRIB":
            out.append({"category": "IRRELEVANT", "background": "", "summary": "",
                        "reason": "조세특례제한법은 공익재단 기부·사회공헌 일반 세제만 적재(%s)" % cat})
            continue
        hay = (it.get("name", "") + " " + it.get("text", ""))
        if not clf.evidence_in_text(row.get("evidence"), hay):
            out.append({"category": "IRRELEVANT", "background": "", "summary": "",
                        "reason": "근거 인용을 원문에서 확인하지 못해 제외(%s)" % str(row.get("reason", ""))[:60]})
            continue
        out.append({"category": cat, "reason": str(row.get("reason", ""))[:160],
                    "background": str(row.get("background", "")).strip()[:400],
                    "summary": str(row.get("summary", "")).strip()[:700]})
    return out


# ============================================================================ 레코드 생성
PASSED = ("원안가결", "수정가결")
CLOSED_KEYS = ("부결", "폐기", "철회")   # 대안반영폐기·임기만료폐기·철회 등 종료 결과


def is_closed_result(r):
    r = r or ""
    return bool(r) and r not in PASSED and any(k in r for k in CLOSED_KEYS)


def derive_bill_stage(rec):
    """접수 -> 본회의 심의 -> 정부이송 -> 공포, 또는 종료(폐기·부결·철회)."""
    if rec.get("promulgation_date"):
        return "공포"
    if rec.get("transfer_date"):
        return "정부이송"
    if is_closed_result(rec.get("plenary_result")):
        return "종료"
    if rec.get("plenary_date") or rec.get("plenary_result"):
        return "본회의 심의"
    return "접수"


def set_stage(rec):
    """단계를 다시 계산하고, 바뀌었으면 변경일(stage_changed)을 기록한다. 종료(폐기·부결)면 사유·일자도 저장."""
    old = rec.get("stage")
    new = derive_bill_stage(rec)
    rec["stage"] = new
    if old and old != new:
        rec["stage_changed"] = today_kst().isoformat()
    if new == "종료":
        rec["closed_reason"] = rec.get("plenary_result", "")
        rec["closed_date"] = rec.get("plenary_date", "")
    else:
        rec.pop("closed_reason", None)
        rec.pop("closed_date", None)


def apply_bill_row(rec, row):
    rec["bill_no"] = str(g(row, "BILL_NO"))
    rec["name"] = g(row, "BILL_NAME")
    # 열린국회정보 TVBPMBILL11 실제 필드: CURR_COMMITTEE(소관위), PROC_DT/PROC_RESULT_CD(본회의 의결일/결과), LINK_URL
    # 접수 직후에는 소관위가 비어 있을 수 있음 -> 비어 있으면 기존 값 유지, 위원회 배정 후 다음 실행에서 채워짐
    rec["committee"] = g(row, "CURR_COMMITTEE", "COMMITTEE", "COMMITTEE_NM", "CMIT_NM", default=rec.get("committee", ""))
    rec["proposer"] = g(row, "PROPOSER", default=rec.get("proposer", ""))
    rec["age"] = str(g(row, "AGE"))
    rec["receipt_date"] = ymd(g(row, "PROPOSE_DT"))
    rec["plenary_date"] = ymd(g(row, "PROC_DT")) or rec.get("plenary_date", "")
    rec["plenary_result"] = g(row, "PROC_RESULT_CD", "PROC_RESULT", default=rec.get("plenary_result", ""))
    rec["link"] = g(row, "LINK_URL", "DETAIL_LINK") or (LIKMS + "/bill/bi/billDetailPage.do?billId=" + str(g(row, "BILL_ID")))
    set_stage(rec)


def apply_bill_detail(rec, det):
    if not det:
        return
    if det.get("transfer"):
        rec["transfer_date"] = det["transfer"]
    if det.get("promulgation"):
        rec["promulgation_date"] = det["promulgation"]
    if det.get("promulgation_no"):
        rec["promulgation_no"] = det["promulgation_no"]
    set_stage(rec)


def fill_promulgation_from_laws(rec, law_rows):
    """상세페이지에서 공포일을 못 얻은 가결 의안은 법령 목록(공포일자)으로 보완: 같은 법률명 + 의결일 이후 최초 공포."""
    if rec.get("promulgation_date") or rec.get("plenary_result") not in PASSED or not rec.get("plenary_date"):
        return
    target = bill_target_law(rec.get("name", ""))
    if not target:
        return
    cands = [ymd(g(r, "공포일자")) for r in law_rows
             if g(r, "법령명한글") == target and g(r, "법령구분명") == "법률"
             and ymd(g(r, "공포일자")) >= rec["plenary_date"]]
    if cands:
        rec["promulgation_date"] = min(cands)
        rec["promulgation_source"] = "법령정보 공포일자 매칭"
        set_stage(rec)


def make_law_record(row, cls):
    mst = str(g(row, "법령일련번호"))
    return {"id": mst, "law_id": str(g(row, "법령ID")), "name": g(row, "법령명한글"),
            "kind": g(row, "법령구분명"), "ministry": g(row, "소관부처명"),
            "revision_type": g(row, "제개정구분명"), "promulgation_date": ymd(g(row, "공포일자")),
            "promulgation_no": str(g(row, "공포번호")), "effective_date": ymd(g(row, "시행일자")),
            "status": g(row, "현행연혁코드"), "category": cls["category"], "reason": cls["reason"],
            "background": cls["background"], "summary": cls["summary"], "link": LAW_BODY_URL % mst}


# ============================================================================ 저장소
def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json(path, obj, compact=False):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=None if compact else 2, separators=(",", ":") if compact else None)


class Store:
    def __init__(self, d):
        self.dir = d
        self.bills = load_json(os.path.join(d, "bills.json"), [])
        self.laws = load_json(os.path.join(d, "laws.json"), [])
        st = load_json(os.path.join(d, "state.json"), {})
        self.bills_done = set(st.get("bills_done", []))
        self.laws_done = set(st.get("laws_done", []))
        self.bills_maybe = set(st.get("bills_maybe", []))   # 1차 통과, 본문 판별 대기
        self.laws_maybe = set(st.get("laws_maybe", []))
        self.bill_idx = {b["id"]: b for b in self.bills}
        self.law_idx = {x["id"]: x for x in self.laws}

    def requeue_all(self, only):
        """이미 적재된 건을 '본문 판별 대기'로 되돌린다(새 기준 재판별). 이름 선별 단계는 다시 하지 않는다."""
        if only in ("all", "bills"):
            ids = [b["id"] for b in self.bills]
            self.bills, self.bill_idx = [], {}
            self.bills_done -= set(ids)
            self.bills_maybe |= set(ids)
            print("[재판별] 의안 %d건을 새 기준으로 다시 판별합니다." % len(ids))
        if only in ("all", "laws"):
            ids = [x["id"] for x in self.laws]
            self.laws, self.law_idx = [], {}
            self.laws_done -= set(ids)
            self.laws_maybe |= set(ids)
            print("[재판별] 법령 %d건을 새 기준으로 다시 판별합니다." % len(ids))

    def save(self, meta_extra=None):
        self.bills.sort(key=lambda b: (b.get("receipt_date", ""), b.get("bill_no", "")), reverse=True)
        self.laws.sort(key=lambda x: (x.get("promulgation_date", ""), x.get("id", "")), reverse=True)
        save_json(os.path.join(self.dir, "bills.json"), self.bills)
        save_json(os.path.join(self.dir, "laws.json"), self.laws)
        save_json(os.path.join(self.dir, "state.json"),
                  {"bills_done": sorted(self.bills_done), "laws_done": sorted(self.laws_done),
                   "bills_maybe": sorted(self.bills_maybe - self.bills_done),
                   "laws_maybe": sorted(self.laws_maybe - self.laws_done)}, compact=True)
        meta = load_json(os.path.join(self.dir, "meta.json"), {})
        meta.update({"last_updated": dt.datetime.now(KST).isoformat(timespec="seconds"),
                     "bills_total": len(self.bills), "laws_total": len(self.laws)})
        meta.update(meta_extra or {})
        save_json(os.path.join(self.dir, "meta.json"), meta)


# ============================================================================ 처리 파이프라인
DEADLINE = None          # 실행 시간 상한(epoch초). 넘으면 새 작업을 시작하지 않고 저장 후 종료
MAX_DETAIL_FAILS = 8     # 본문 확보가 연속 이 횟수 실패하면 해당 출처 본문 수집을 중단(차단/구조 변경 의심)

GEMINI_ABORT = False     # Gemini 호출이 연속 실패하면 True (한도/장애) -> 이번 실행 종료
MAX_GEMINI_FAILS = 3


def expired():
    return GEMINI_ABORT or (DEADLINE is not None and time.time() > DEADLINE)


def guard_call(call):
    """Gemini 호출 래퍼: 연속 MAX_GEMINI_FAILS 회 응답 없음이면 중단 플래그를 켠다."""
    streak = [0]

    def wrapped(prompt, timeout=120):
        global GEMINI_ABORT
        raw = call(prompt, timeout=timeout)
        if raw:
            streak[0] = 0
        else:
            streak[0] += 1
            if streak[0] >= MAX_GEMINI_FAILS and not GEMINI_ABORT:
                GEMINI_ABORT = True
                print("  [중단] Gemini 호출이 연속 %d회 실패 -> 한도/모델/장애 확인 후 다시 실행하세요 (이번 실행 종료)" % streak[0])
        return raw
    return wrapped


class Budget:
    def __init__(self, n):
        self.left = n
        self.used = 0

    def take(self):
        if self.left <= 0 or expired():
            return False
        self.left -= 1
        self.used += 1
        return True


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ---- 호출량 절감 + 업종 무관 건 제거: 이름 키워드 사전 필터 (Gemini 호출 없음) ----------
# 1) 제외 키워드가 하나라도 있으면 무조건 제외 (타 업종 전용·공공/산업 오염·특정 제도)
PREFILTER_EXCLUDE = (
    "농업", "농림", "농촌", "농어", "농산", "영농", "축산", "가축", "양곡", "비료", "사료", "종자", "식물", "수의", "동물",
    "어업", "수산", "어촌", "어선", "선박", "해운", "항만", "항공", "철도", "도로", "공항",
    "산림", "임업", "광업", "광산", "건설", "건축", "주택", "토지", "택지", "도시", "국토", "지하수",
    "토양", "잔류성", "하수", "상수도", "방사성", "원자력", "핵",
    "고향사랑", "지방", "지역", "특별법", "특례법", "지원법", "군인", "병역", "경찰", "소방", "교육", "학교", "교원",
    "의료", "병원", "약사", "감염", "보건", "노인", "장애", "아동", "청소년", "보훈", "국가유공",
    "형법", "형사", "민사", "가사", "범죄", "수사", "재판", "법원", "헌법재판",
)
# 2) 포함 키워드가 하나 이상 있어야 통과 (3개 영역과 직접 접점이 있는 법 이름)
PREFILTER_KEYWORDS = (
    # 환경규제 (판매·유통업자 의무와 접점)
    "온실가스", "탄소", "기후", "배출권", "녹색", "저탄소", "친환경", "에너지", "자원순환", "순환경제", "폐기물",
    "재활용", "포장", "플라스틱", "일회용", "화학물질", "화학제품", "전기·전자", "전기전자", "자동차의 자원순환", "환경",
    "생물다양성", "자연자본", "표시ㆍ광고", "표시·광고", "표시광고", "소비자", "대규모유통", "유통산업", "전자상거래", "방문판매",
    "식품", "자원의 절약",
    # 의무공시
    "자본시장", "금융투자", "외부감사", "상법", "상장", "공시", "지속가능", "책임투자", "기업지배", "증권",
    # 사회공헌 (기업 기부·공익법인)
    "법인세", "상속세", "증여세", "조세특례", "기부금품", "기부금", "공익법인", "사회적기업", "사회적경제", "사회공헌",
)
PREFILTER_MINISTRY = ("환경", "기후", "에너지")   # 법령 소관부처명에 포함되면 이름 포함 키워드 없이도 통과(제외 키워드는 우선 적용)
# 법령 자체를 통째로 제외 (이름에 포함되면 사전 필터에서 제외, 적재분은 정리 단계에서 삭제)
EXCLUDE_LAW_NAMES = (
    "화학물질관리법", "목재의 지속가능한 이용에 관한 법률", "생활화학제품 및 살생물제의 안전관리에 관한 법률",
    "농림축산부산물 재활용 촉진에 관한 법률", "잔류성오염물질 관리법", "건설폐기물의 재활용촉진에 관한 법률",
    "고향사랑 기부금에 관한 법률", "재생에너지자립도시 조성 및 지원에 관한 특별법",
    "실내공기질 관리법",
)
# 담당자가 무관하다고 확인한 법령(법령일련번호) - 적재분에서 즉시 삭제, 다시 판별하지 않음
EXCLUDE_LAW_IDS = set("""
292043 291947 288005 289779 291941 289905 287787 287437 286767 286301
286039 285829 286037 285827 279805 284747 282243
""".split())
# 담당자가 무관하다고 확인한 의안번호 (적재분에서 즉시 삭제하고 다시 수집되지 않게 처리 완료로 기록)
EXCLUDE_BILL_NOS = set("""
2223042 2222999 2222932 2222910 2222868 2222727 2222562 2222470 2222159 2222177 2222131 2222055 2222029 2221944
2221924 2221912 2221831 2221793 2221769 2221720 2221721 2221683 2221492 2221295 2221122 2221096 2221115 2220972
2220960 2220837 2220866 2220813 2220776 2220722 2220158 2219857 2219573 2219512 2219301 2219261 2218911 2218790
2218181
2223178 2222799 2222510 2221992 2221829 2221565 2220201 2220032 2219691 2218984 2218971
""".split())
# 이 법들은 사회공헌(SOC_CONTRIB)으로 분류될 때만 적재 (환경·에너지·투자 등 다른 분류는 전부 제외)
SOC_ONLY_LAWS = ("조세특례제한법",)


def is_excluded_law_name(name):
    n = name or ""
    return any(k in n for k in EXCLUDE_LAW_NAMES)


def purge_excluded(store):
    """적재된 의안·법령 중 제외 대상을 Gemini 호출 없이 삭제하고 '처리 완료'로 기록(다시 수집되지 않음)."""
    nb = nl = 0
    keep = []
    for b in store.bills:
        if str(b.get("bill_no", "")) in EXCLUDE_BILL_NOS or is_excluded_law_name(b.get("name")):
            store.bills_done.add(b["id"]); store.bills_maybe.discard(b["id"]); store.bill_idx.pop(b["id"], None); nb += 1
        else:
            keep.append(b)
    store.bills = keep
    keep = []
    for x in store.laws:
        if str(x.get("id", "")) in EXCLUDE_LAW_IDS or is_excluded_law_name(x.get("name")):
            store.laws_done.add(x["id"]); store.laws_maybe.discard(x["id"]); store.law_idx.pop(x["id"], None); nl += 1
        else:
            keep.append(x)
    store.laws = keep
    for mid in list(store.laws_maybe):
        if mid in EXCLUDE_LAW_IDS:
            store.laws_maybe.discard(mid); store.laws_done.add(mid)
    if nb or nl:
        print("[제외 목록] 의안 %d건, 법령 %d건을 제외 처리했습니다." % (nb, nl))

def prefilter_pass(name, row=None, ministry_field=None):
    n = name or ""
    if is_excluded_law_name(n):         
        return False
    if any(k in n for k in PREFILTER_EXCLUDE):
        return False
    if any(k in n for k in PREFILTER_KEYWORDS):
        return True
    if ministry_field and row is not None:
        m = str(g(row, ministry_field))
        return any(k in m for k in PREFILTER_MINISTRY)
    return False


def run_pipeline(kind, cands, store, call, budget, detail_fn, make_rec, done_set, maybe_set, rec_list, rec_idx,
                 text_label, meta_fn, save_cb, pre_fn=None):
    """cands: [(id, row, name)] (최신순 정렬 완료). 반환: dict(통계)"""
    stat = {"cands": len(cands), "prefilter_no": 0, "triage_no": 0, "relevant": 0, "irrelevant": 0, "no_text": 0,
            "pending": 0}
    # 0단계: 키워드 사전 필터 (호출 없음). 제외 건은 '처리 완료'로 기록해 다음 실행에서 다시 보지 않는다.
    if pre_fn is not None:
        kept = []
        for c in cands:
            if pre_fn(c):
                kept.append(c)
            else:
                done_set.add(c[0])
                maybe_set.discard(c[0])
                stat["prefilter_no"] += 1
        cands = kept
        print("[%s] 키워드 사전 필터: %d건 제외, %d건 Gemini 판별 대상" % (kind, stat["prefilter_no"], len(cands)))
        save_cb()
    # 1단계: 이름 기준 선별
    maybe = [c for c in cands if c[0] in maybe_set]          # 지난 실행에서 1차 통과한 항목
    cands = [c for c in cands if c[0] not in maybe_set]
    for batch in chunks(cands, TRIAGE_BATCH):
        if not budget.take():
            stat["pending"] += len(batch)
            continue
        items = [{"kind": kind, "name": n, "meta": meta_fn(r)} for (_i, r, n) in batch]
        res = triage(items, call)
        if res is None:
            stat["pending"] += len(batch)
            continue
        for (i, r, n), ok in zip(batch, res):
            if ok is None:
                stat["pending"] += 1
            elif ok:
                maybe.append((i, r, n))
                maybe_set.add(i)
            else:
                done_set.add(i)
                stat["triage_no"] += 1
        save_cb()
    # 2단계: 본문 기준 확정
    fails = 0
    for batch in chunks(maybe, CLASSIFY_BATCH):
        if budget.left <= 0 or expired() or fails >= MAX_DETAIL_FAILS:
            stat["pending"] += len(batch)
            continue
        items, keep = [], []
        for (i, r, n) in batch:
            if expired() or fails >= MAX_DETAIL_FAILS:
                stat["pending"] += 1
                continue
            det = detail_fn(r)
            text = det.get("text") if isinstance(det, dict) else det
            if not text:
                stat["no_text"] += 1   # 본문 확보 실패 -> 판단 보류(다음 실행에서 재시도)
                fails += 1
                if fails == MAX_DETAIL_FAILS:
                    print("  [중단] %s 본문 수집이 연속 %d회 실패 -> 이번 실행에서는 본문 단계를 건너뜁니다 (--diagnose 로 확인)" % (kind, fails))
                continue
            fails = 0
            items.append({"kind": kind, "name": n, "meta": meta_fn(r), "text": text, "text_label": text_label})
            keep.append((i, r, n, det))
        if not items:
            continue
        budget.take()
        res = classify(items, call)
        if res is None:
            stat["pending"] += len(items)
            continue
        for (i, r, n, det), cls in zip(keep, res):
            if cls is None:
                stat["pending"] += 1
                continue
            done_set.add(i)
            if cls["category"] == "IRRELEVANT":
                stat["irrelevant"] += 1
                continue
            rec = make_rec(r, cls, det)
            rec_list.append(rec)
            rec_idx[i] = rec
            stat["relevant"] += 1
            print("  [%s] %s | %s" % (CATEGORY_LABEL[cls["category"]], n[:40], cls["reason"][:40]))
        save_cb()
    return stat


def bill_meta(row):
    return "소관위 %s | 접수 %s" % (g(row, "CURR_COMMITTEE", "COMMITTEE", default="(미정)"), ymd(g(row, "PROPOSE_DT")))


def law_meta(row):
    return "%s | %s | 소관 %s | 공포 %s" % (g(row, "법령구분명"), g(row, "제개정구분명"), g(row, "소관부처명"),
                                          ymd(g(row, "공포일자")))


def process_bills(args, store, call, budget, assembly_key, save_cb):
    since = args.since
    ages = [22] + ([21] if since < "2024-05-30" else [])
    rows = fetch_bill_rows(assembly_key, ages, since)
    rows = [r for r in rows if is_law_bill(r) and g(r, "BILL_ID")]
    print("[의안] 수집 %d건(법률안, 접수 %s 이후)" % (len(rows), since))
    res_cnt = Counter(g(r, "PROC_RESULT_CD") or "(미의결)" for r in rows)
    print("[의안] 의결 결과 분포: " + ", ".join("%s %d" % kv for kv in res_cnt.most_common(12)))

    # 이미 선별된 의안: 단계 최신화 (Gemini 호출 없음). 폐기·부결이어도 삭제하지 않고 '종료'로 표시
    by_id = {str(g(r, "BILL_ID")): r for r in rows}
    refreshed = 0
    detail_budget = args.detail_refresh
    for bid, rec in store.bill_idx.items():
        row = by_id.get(bid)
        if not row:
            continue
        before = (rec.get("stage"), rec.get("plenary_date"), rec.get("plenary_result"), rec.get("committee"))
        apply_bill_row(rec, row)
        # 가결됐는데 아직 공포 전이면 정부이송/공포 일정 확인
        if rec.get("plenary_result") in PASSED and not rec.get("promulgation_date") and detail_budget > 0:
            detail_budget -= 1
            apply_bill_detail(rec, fetch_bill_detail(row, text=False))   # 일정만 (likms 호출 없음)
        if before != (rec.get("stage"), rec.get("plenary_date"), rec.get("plenary_result"), rec.get("committee")):
            refreshed += 1
    closed_n = sum(1 for b in store.bills if b.get("stage") == "종료")
    print("[의안] 기존 선별 의안 %d건 중 상태 변경 %d건 (종료 %d건)" % (len(store.bill_idx), refreshed, closed_n))

    cands = [(bid, r, g(r, "BILL_NAME")) for bid, r in by_id.items()
             if bid not in store.bills_done and bid not in store.bill_idx]
    cands.sort(key=lambda c: ymd(g(c[1], "PROPOSE_DT")), reverse=True)
    if args.limit:
        cands = cands[:args.limit]
    print("[의안] 신규 판별 대상 %d건" % len(cands))

    def make_rec(row, cls, det):
        rec = {"id": str(g(row, "BILL_ID")), "category": cls["category"], "reason": cls["reason"],
               "background": cls["background"], "summary": cls["summary"],
               "transfer_date": "", "promulgation_date": "", "promulgation_no": ""}
        apply_bill_row(rec, row)
        apply_bill_detail(rec, det if isinstance(det, dict) else None)
        return rec

    def bill_detail(row):
        # 본문(제안이유)은 likms, 정부이송/공포 일정은 가결된 의안만 BILLINFODETAIL 로 조회
        return fetch_bill_detail(row, text=True, dates=g(row, "PROC_RESULT_CD") in PASSED)

    stat = run_pipeline("의안", cands, store, call, budget, bill_detail, make_rec, store.bills_done,
                        store.bills_maybe, store.bills, store.bill_idx, "제안이유 및 주요내용", bill_meta, save_cb,
                        pre_fn=None if args.no_prefilter else (lambda c: prefilter_pass(c[2])))
    return stat, rows


def process_laws(args, store, call, budget, oc, save_cb, bill_rows_for_fill=None):
    rows = fetch_law_rows(oc, args.since, today_kst().isoformat())
    print("[법령] 수집 %d건(공포일 %s 이후)" % (len(rows), args.since))
    by_id = {str(g(r, "법령일련번호")): r for r in rows}
    cands = [(mid, r, g(r, "법령명한글")) for mid, r in by_id.items()
             if mid not in store.laws_done and mid not in store.law_idx]
    cands.sort(key=lambda c: ymd(g(c[1], "공포일자")), reverse=True)
    if args.limit:
        cands = cands[:args.limit]
    print("[법령] 신규 판별 대상 %d건" % len(cands))

    def detail(row):
        return {"text": fetch_law_detail(oc, str(g(row, "법령일련번호")))}

    def make_rec(row, cls, det):
        return make_law_record(row, cls)

    stat = run_pipeline("법령", cands, store, call, budget, detail, make_rec, store.laws_done,
                        store.laws_maybe, store.laws, store.law_idx, "제·개정이유/개정문", law_meta, save_cb,
                        pre_fn=None if args.no_prefilter else (lambda c: prefilter_pass(c[2], c[1], "소관부처명")))
    return stat, rows


# ============================================================================ 진단
def diagnose(args, assembly_key, oc):
    print("== 진단 모드 (Gemini 호출 없음) ==")
    if args.only in ("all", "bills"):
        print("\n[의안] 서비스: %s" % BILL_SERVICE)
        try:
            r = http_get(ASSEMBLY_BASE + BILL_SERVICE,
                         params={"KEY": assembly_key, "Type": "json", "pIndex": 1, "pSize": 3, "AGE": 22})
            data = r.json()
            rows, total, code, msg = _assembly_rows(data, BILL_SERVICE)
            print("  결과코드:", code, msg, "| 전체 건수:", total)
            if rows:
                print("  필드:", ", ".join(sorted(rows[0].keys())))
                row = rows[0]
                print("  예시:", {k: row.get(k) for k in ("BILL_NO", "BILL_NAME", "CURR_COMMITTEE", "PROPOSE_DT", "PROC_DT", "PROC_RESULT_CD", "LINK_URL")})
                det = fetch_bill_detail(row)
                print("  상세 조회(제안이유+일정):", None if det is None else {k: (v[:80] if isinstance(v, str) else v) for k, v in det.items()})
                if det is None or not det["text"]:
                    print("  [주의] 의안 제안이유 추출 실패 -> likms 접속/CSRF 방식 확인 필요")
            else:
                print("  [주의] 행이 없습니다. 서비스명/키를 확인하세요 (ASSEMBLY_BILL_SERVICE).")
        except Exception as e:  # noqa: BLE001
            print("  [실패]", str(e)[:200])
    if args.only in ("all", "laws"):
        print("\n[법령] lawSearch")
        try:
            r = http_get(LAW_SEARCH, params={"OC": oc, "target": "law", "type": "JSON", "display": 3, "sort": "ddes"},
                         headers=_law_headers())
            data = r.json()
            if "LawSearch" not in data:
                print("  [실패]", data)
            else:
                rows = data["LawSearch"].get("law") or []
                rows = [rows] if isinstance(rows, dict) else rows
                print("  전체 건수:", data["LawSearch"].get("totalCnt"))
                if rows:
                    print("  필드:", ", ".join(sorted(rows[0].keys())))
                    text = fetch_law_detail(oc, str(g(rows[0], "법령일련번호")))
                    print("  제개정이유/개정문 텍스트 길이:", len(text), "|", text[:80])
        except Exception as e:  # noqa: BLE001
            print("  [실패]", str(e)[:200])


# ============================================================================ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="docs/legal")
    ap.add_argument("--since", default="", help="이 날짜 이후만 적재(YYYY-MM-DD). 기본: 오늘-730일")
    ap.add_argument("--days", type=int, default=730)
    ap.add_argument("--only", choices=["all", "bills", "laws"], default="all")
    ap.add_argument("--max-calls", type=int, default=int(os.environ.get("LEGAL_MAX_CALLS", "150")))
    ap.add_argument("--limit", type=int, default=0, help="출처별 신규 판별 최대 건수(0=전부, 테스트용)")
    ap.add_argument("--detail-refresh", type=int, default=60, help="실행당 공포 확인용 의안 상세 재조회 최대 수")
    ap.add_argument("--max-minutes", type=int, default=int(os.environ.get("LEGAL_MAX_MINUTES", "80")),
                    help="실행 시간 상한(분). 넘으면 새 작업을 멈추고 저장 후 종료(다음 실행에서 이어감)")
    ap.add_argument("--no-prefilter", action="store_true", help="키워드 사전 필터를 끄고 전부 Gemini 로 판별")
    ap.add_argument("--recheck", action="store_true",
                    help="이미 적재된 건을 새 분류 기준으로 다시 본문 판별(업종 무관 건 제거). 호출은 4건당 1회")
    ap.add_argument("--diagnose", action="store_true")
    args = ap.parse_args()
    global DEADLINE
    DEADLINE = time.time() + args.max_minutes * 60
    if not args.since:
        args.since = (today_kst() - dt.timedelta(days=args.days)).isoformat()

    assembly_key = os.environ.get("ASSEMBLY_API_KEY", "")
    oc = os.environ.get("LAW_OC", "")
    if args.diagnose:
        diagnose(args, assembly_key, oc)
        return 0

    store = Store(args.data_dir)
    purge_excluded(store)
    backup = {"bills": list(store.bills), "laws": list(store.laws)}   # ← 추가
    if args.recheck:
        store.requeue_all(args.only)
    call = guard_call(clf.make_gemini_caller())
    budget = Budget(args.max_calls)
    failures = []
    stats = {}
    save_cb = lambda: store.save()  # noqa: E731

    bill_rows = []
    if args.only in ("all", "bills"):
        if not assembly_key:
            failures.append("ASSEMBLY_API_KEY 미설정")
        else:
            try:
                stats["bills"], bill_rows = process_bills(args, store, call, budget, assembly_key, save_cb)
            except Exception as e:  # noqa: BLE001  (SourceError 포함: 실패해도 지금까지 분량은 저장)
                failures.append("의안: %s" % str(e)[:200])
                if args.recheck and not store.bills:                       # ← 추가: 수집 실패 시 기존 의안 복원
                    store.bills = backup["bills"]; store.bill_idx = {b["id"]: b for b in store.bills}; store.bills_done |= set(store.bill_idx)
    if args.only in ("all", "laws"):
        if not oc:
            failures.append("LAW_OC 미설정")
        else:
            try:
                stats["laws"], law_rows = process_laws(args, store, call, budget, oc, save_cb)
                for rec in store.bills:
                    fill_promulgation_from_laws(rec, law_rows)
            except Exception as e:  # noqa: BLE001
                failures.append("법령: %s" % str(e)[:200])
                if args.recheck and not store.laws:                        # ← 추가: 수집 실패 시 기존 법령 복원
                    store.laws = backup["laws"]; store.law_idx = {x["id"]: x for x in store.laws}; store.laws_done |= set(store.law_idx)

    store.save({"since": args.since, "last_stats": stats, "last_failures": failures})
    print("\n==== 완료 ====")
    for k, v in stats.items():
        print("%s: %s" % (k, v))
    if GEMINI_ABORT:
        failures.append("Gemini 호출 연속 실패로 조기 종료(한도 초과/모델명/장애 확인)")
    elif expired():
        print("[알림] 실행 시간 상한(%d분)에 도달해 중간 저장 후 종료했습니다. 다시 실행하면 이어서 진행됩니다." % args.max_minutes)
    print("Gemini 호출 %d회 (상한 %d) | 누적 의안 %d건, 법령 %d건" % (budget.used, args.max_calls, len(store.bills), len(store.laws)))
    pend = sum(s.get("pending", 0) + s.get("no_text", 0) for s in stats.values())
    if pend:
        print("미처리 %d건 -> 다시 실행하면 이어서 진행됩니다." % pend)
    for f in failures:
        print("[경고] " + f)
    return 2 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
