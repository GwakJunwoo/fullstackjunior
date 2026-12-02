"""장외 호가 데스크 — otcdesk.api 전달자 (2026-11-04 사용자 지시 · 화면 = tools/otc/).

라우터는 *전달자*다(H3): otcdesk.api 화면 함수가 돌려준 dict 를 변형 없이 JSON 으로 내보낸다.
수치·체결 판정·에피소드·괴리를 여기서 계산/보정하지 않는다(엔진 = Bond Quant House/otcdesk 정본).
쿼리 인자는 *받은 것만* 엔진에 넘긴다 → 안 준 인자는 엔진 기본값(period 등)을 그대로 쓴다.

★공개 범위 = "사이트 탭·비공개"(사용자 선택): 타사 딜러 실명·호가 원문이 실리므로
  데이터 API 는 전부 X-QH-KEY 필수(GET 포함) — qh_ops 와 같은 키(server/.env QH_OPS_KEY).
  공개 터널(cloudflare) 경유를 막지는 않는다(사용자는 fullstackjunior.com 에서 터널로 본다) — 키가 문.
★otcdesk 는 BQH 쪽 파일이라 uvicorn --reload 가 감시하지 않는다 → 엔진을 고치면 이 파일을 touch.
"""
from __future__ import annotations

import gzip
import hmac
import json
import os
import sys
import threading
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response

from .qh_ops import SERVER_ROOT, _require_key

QH_ROOT = Path(os.getenv("QH_ROOT", r"C:\Users\infomax\Desktop\Bond Quant House"))


def _key(x_qh_key: str | None = Header(default=None, alias="X-QH-KEY")) -> None:
    """같은 키 체계(qh_ops._require_key) — 읽기에도 필수. 거부 문구는 원문 그대로 + 맥락 한 마디."""
    try:
        _require_key(x_qh_key)
    except HTTPException as e:
        raise HTTPException(e.status_code, f"장외 호가 API 는 읽기에도 X-QH-KEY 필요 — {e.detail}")


def _pw(x_otc_pw: str | None = Header(default=None, alias="X-OTC-PW")) -> None:
    """내 포지션(/pnl*) 두 번째 문(사용자 2026-11-11) — X-QH-KEY(라우터 공통) 위에 X-OTC-PW 가 server/.env 의 OTC_PNL_PW 와 같아야 한다.
    _require_key 와 같은 방식: 요청마다 .env 재로드 시도(기존 환경변수는 덮어쓰지 않음) · 미설정 = 403 · 없음/불일치 = 401(화면은 401 을 받으면 비밀번호 카드로 되돌아감).
    값은 .env 에만(git 밖) — 이 파일·정적 파일 어디에도 없다."""
    try:
        from dotenv import load_dotenv
        load_dotenv(SERVER_ROOT / ".env")
    except Exception:
        pass
    pw = os.getenv("OTC_PNL_PW")
    if not pw:
        raise HTTPException(403, "내 포지션 비밀번호(OTC_PNL_PW) 미설정")
    if not x_otc_pw:
        raise HTTPException(401, "내 포지션 비밀번호 필요")
    if not hmac.compare_digest(str(x_otc_pw), str(pw)):
        raise HTTPException(401, "비밀번호 불일치")


router = APIRouter(prefix="/otc", tags=["otc"], dependencies=[Depends(_key)])


# ── 엔진 로더 (지연 import · 실패 = 정직 에러, 가짜 응답 금지) ────────────────
def _api():
    if str(QH_ROOT) not in sys.path:
        sys.path.insert(0, str(QH_ROOT))
    try:
        from otcdesk import api
        return api
    except Exception as e:
        raise HTTPException(500, f"otcdesk.api import 실패: {type(e).__name__}: {e}")


def _prewarm() -> None:
    """첫 사용자 호출의 캐시 적재(~15초) 대기 방지 — 서버 기동 직후 데몬 스레드로 한 번."""
    try:
        if str(QH_ROOT) not in sys.path:
            sys.path.insert(0, str(QH_ROOT))
        from otcdesk import api, store
        store.ensure()
        api._team_tables()
        api.board()            # 첫 화면(보드) 블록도 데워 둔다
        api.pnl_start()        # 포지션 장중 손익 시계열 기록 스레드(사용자 2026-11-11) — 탭을 안 열어도 서버 기동 때부터 쌓이게(포지션 있을 때만 기록 · 실패해도 서버는 뜸)
    except Exception as e:   # 예열 실패는 조용히 넘기지 않는다 — 로그에 남기고 첫 호출이 정직 에러를 낸다
        print(f"[otc] prewarm 실패: {type(e).__name__}: {e}", flush=True)


threading.Thread(target=_prewarm, name="otc-prewarm", daemon=True).start()


# ── 응답: 엔진 dict 그대로 직렬화 (NaN 등 비표준 값이 새면 500 으로 드러낸다 — 보정 0) ──
def _send(request: Request, fn, **kwargs) -> Response:
    try:
        out = fn(**{k: v for k, v in kwargs.items() if v not in (None, "")})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")
    try:
        body = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as e:
        raise HTTPException(500, f"엔진 응답 JSON 직렬화 실패(라우터는 보정하지 않음): {type(e).__name__}: {e}")
    headers = {"Cache-Control": "private, no-store"}
    if len(body) > 2048 and "gzip" in (request.headers.get("accept-encoding") or "").lower():
        body = gzip.compress(body, compresslevel=5)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
    return Response(content=body, media_type="application/json", headers=headers)


# ════════════════════════════════════════════════════════════════════════════
# 엔드포인트 — 전부 sync def(스레드풀) · 전부 X-QH-KEY
# ════════════════════════════════════════════════════════════════════════════
@router.get("/meta")
def otc_meta(request: Request):
    """기준일·영업일·팀(id·label·members)·종목/브로커 자동완성·기간 프리셋 — api.meta() 그대로."""
    return _send(request, _api().meta)


@router.get("/bond")
def otc_bond(request: Request, alias: str = Query(...), date: str | None = Query(default=None)):
    """장외종목분석 — api.bond_day(alias, date) 그대로."""
    return _send(request, _api().bond_day, alias=alias, date=date)


@router.get("/broker")
def otc_broker(request: Request, name: str = Query(...), asof: str | None = Query(default=None),
               period: str | None = Query(default=None)):
    """장외브로커분석 — api.broker_view(name, asof, period) 그대로(name = 브로커 또는 meta.team.id)."""
    return _send(request, _api().broker_view, name=name, asof=asof, period=period)


@router.get("/team/overview")
def otc_team_overview(request: Request, member: str | None = None, start: str | None = None,
                      end: str | None = None, period: str | None = None):
    return _send(request, _api().team_overview, member=member, start=start, end=end, period=period)


@router.get("/team/heatmap")
def otc_team_heatmap(request: Request, member: str | None = None, start: str | None = None,
                     end: str | None = None, period: str | None = None):
    return _send(request, _api().team_heatmap, member=member, start=start, end=end, period=period)


@router.get("/team/bond")
def otc_team_bond(request: Request, alias: str = Query(...), member: str | None = None,
                  start: str | None = None, end: str | None = None, period: str | None = None):
    return _send(request, _api().team_bond, alias=alias, member=member, start=start, end=end, period=period)


@router.get("/team/intraday")
def otc_team_intraday(request: Request, member: str | None = None, start: str | None = None,
                      end: str | None = None, period: str | None = None):
    return _send(request, _api().team_intraday, member=member, start=start, end=end, period=period)


@router.get("/team/daily")
def otc_team_daily(request: Request, member: str | None = None, start: str | None = None,
                   end: str | None = None, period: str | None = None, agg: str | None = None):
    return _send(request, _api().team_daily, member=member, start=start, end=end, period=period, agg=agg)


@router.get("/team/position")
def otc_team_position(request: Request, member: str | None = None, start: str | None = None,
                      end: str | None = None, period: str | None = None):
    """포지션 추정(체결 표시 누적 · DV01 · 추정 선물 계약 · 장중 짝 검사) — api.team_position 그대로(보정·계산 0)."""
    return _send(request, _api().team_position, member=member, start=start, end=end, period=period)


# ── 보드(첫 화면 · 5초 갱신) ────────────────────────────────────────────────
#   since(직전 응답의 cursor)는 쿼리가 아니라 헤더 X-OTC-Since 로 받는다 — 폴링 URL 이 매번 같아야
#   브라우저가 CORS 사전요청(OPTIONS)을 캐시한다. 값은 encodeURIComponent 된 문자열(종목 별칭에 한글 가능) · '-' = 없음.
def _since(v: str | None) -> str | None:
    if not v or v == "-":
        return None
    return unquote(v)


@router.get("/board")
def otc_board(request: Request, aliases: str | None = None, days: str | None = None,
              x_otc_since: str | None = Header(default=None, alias="X-OTC-Since")):
    """보드 — api.board(aliases, days, since) 그대로(same / 오늘 블록만 / 전체는 엔진이 정한다)."""
    return _send(request, _api().board, aliases=aliases, days=days, since=_since(x_otc_since))


@router.get("/board/detail")
def otc_board_detail(request: Request, alias: str = Query(...), days: str | None = None,
                     x_otc_since: str | None = Header(default=None, alias="X-OTC-Since")):
    """보드에서 차트를 눌렀을 때 — api.bond_span(alias, days, since) 그대로."""
    return _send(request, _api().bond_span, alias=alias, days=days, since=_since(x_otc_since))


@router.get("/pair")
def otc_pair(request: Request, a: str = Query(...), b: str | None = None, days: str | None = None,
             mode_a: str | None = None, mode_b: str | None = None,
             x_otc_since: str | None = Header(default=None, alias="X-OTC-Since")):
    """종목 스프레드(종목−종목 / 종목−3선 · 사용자 2026-11-10) — api.pair_live(a, b, days, since, mode_a, mode_b) 그대로.
    선1·선2·미드·출처·15:45 전환·same/오늘만/전체 판정은 전부 엔진 — 라우터 계산·보정 0 · 안 준 인자는 엔진 기본값(b=3선 · days=1 · mode=auto).
    since 는 보드와 같이 헤더 X-OTC-Since(폴링 URL 고정 → CORS 사전요청 캐시)."""
    return _send(request, _api().pair_live, a=a, b=b, days=days, since=_since(x_otc_since), mode_a=mode_a, mode_b=mode_b)


@router.get("/basis")
def otc_basis(request: Request, days: str | None = None, x_otc_since: str | None = Header(default=None, alias="X-OTC-Since")):
    """실시간 집행 가능 저평(3선) — api.rt_basis(since, days) 그대로(엑셀이 닫혀 있으면 ok:false + why 를 엔진이 준다 · 보정 0).
    days(당일 1 · 3 · 5 · 10 · 사용자 2026-11-11) = 지난 날 저평 시계열을 앞에 이어 붙임 — 날 경계·솎음 간격도 엔진이 준다."""
    return _send(request, _api().rt_basis, since=_since(x_otc_since), days=days)


@router.get("/pnl", dependencies=[Depends(_pw)])
def otc_pnl(request: Request):
    """내 포지션 실시간 손익(사용자 2026-11-11) — api.pnl_live() 그대로(현물 = 장내/장외 호가 · 선물 = 엑셀/키인 · 폴백은 warn) · 라우터 계산 0."""
    return _send(request, _api().pnl_live)


@router.post("/pnl/add", dependencies=[Depends(_pw)])
def otc_pnl_add(request: Request, body: dict | None = Body(default=None)):
    """포지션 등록 — api.pnl_add(kind, alias, side, qty, entry, date, note, group) 그대로. 본문 {"kind":"bond"|"fut","alias":"26-3","side":1|-1,"qty":110,"entry":3.72,"date"?,"note"?,"group"?}.
    group = 그룹 id(선택 · 사용자 2026-11-30 · 없으면 미할당). 종목 존재·범위·숫자·그룹 존재 검증은 엔진이 ok:false + why 로(라우터 검증·보정 0). 쓰기 = 이 PC 의 otcdesk/_cache/positions.json."""
    b = body or {}
    return _send(request, _api().pnl_add, kind=b.get("kind"), alias=b.get("alias"), side=b.get("side"), qty=b.get("qty"),
                 entry=b.get("entry"), date=b.get("date"), note=b.get("note"), group=b.get("group"))


@router.post("/pnl/del", dependencies=[Depends(_pw)])
def otc_pnl_del(request: Request, body: dict | None = Body(default=None)):
    """포지션 삭제 — api.pnl_del(id) 그대로. 본문 {"id": n}."""
    return _send(request, _api().pnl_del, id=(body or {}).get("id"))


@router.post("/pnl/group", dependencies=[Depends(_pw)])
def otc_pnl_group(request: Request, body: dict | None = Body(default=None)):
    """그룹 만들기 · 이름 바꾸기(사용자 2026-11-30) — api.pnl_group_save(name, id) 그대로. 본문 {"name":"그룹1","id"?: n}(id 없으면 새 그룹).
    빈 이름·같은 이름·30자 초과·없는 id 는 엔진이 ok:false + why 로(라우터 검증·보정 0) · 성공 = live 동봉."""
    b = body or {}
    return _send(request, _api().pnl_group_save, name=b.get("name"), id=b.get("id"))


@router.post("/pnl/group/del", dependencies=[Depends(_pw)])
def otc_pnl_group_del(request: Request, body: dict | None = Body(default=None)):
    """그룹 지우기 — api.pnl_group_del(id) 그대로. 본문 {"id": n} · 그 그룹 줄들은 엔진이 미할당으로(포지션은 그대로)."""
    return _send(request, _api().pnl_group_del, id=(body or {}).get("id"))


@router.post("/pnl/assign", dependencies=[Depends(_pw)])
def otc_pnl_assign(request: Request, body: dict | None = Body(default=None)):
    """포지션 줄 → 그룹 — api.pnl_assign(id, group) 그대로. 본문 {"id": n 또는 [n…], "group": gid|null}.
    group 이 null/'' 이면 _send 가 인자를 빼서 엔진 기본값(None = 미할당) · 0 도 엔진이 미할당으로 · 검증은 엔진 ok:false + why."""
    b = body or {}
    return _send(request, _api().pnl_assign, id=b.get("id"), group=b.get("group"))


@router.post("/pnl/net", dependencies=[Depends(_pw)])
def otc_pnl_net(request: Request, body: dict | None = Body(default=None)):
    """같은 그룹 · 같은 종목 줄 넷팅(사용자 2026-12-02 · BQH 13da9f4e) — api.pnl_net(group) 그대로. 본문 {"group": "all" | 그룹 id | 0(미할당)} · 생략/null = 엔진 기본값 'all'.
    대상 선정(오늘 매매 + 진입값 줄 제외)·순수량·0 줄 없앰·실행 전 positions 백업은 전부 엔진 — 라우터 검증·보정 0 · 합칠 줄 없으면 엔진이 ok:true · netted [] · why · 성공 = live 동봉."""
    return _send(request, _api().pnl_net, group=(body or {}).get("group"))


@router.post("/basis/keyin")
def otc_basis_keyin(request: Request, body: dict | None = Body(default=None)):
    """3선 선물 가격 키인(사용자 2026-11-05) — api.rt_basis_keyin(price) 그대로. 쓰기 경로는 이것과 /pnl/add · /pnl/del · /pnl/group · /pnl/group/del · /pnl/assign · /pnl/net(내 포지션) 뿐.
    본문 {"price": number|null} · null/생략 = 해제(_send 가 None 인자를 빼고 부르므로 엔진 기본값 = 해제).
    허용 시각(15:45 이후)·범위·숫자 여부는 엔진이 판정해 ok:false + why 로 답한다 — 라우터 검증·보정 0."""
    return _send(request, _api().rt_basis_keyin, price=(body or {}).get("price"))
