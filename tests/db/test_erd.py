"""The committed ERD must match the schema, with a Korean name on everything."""
import os
from pathlib import Path

import pytest

from ministp.store import erd

psycopg = pytest.importorskip("psycopg")
URL = os.environ.get("MINISTP_TEST_DATABASE_URL")
pytestmark = [pytest.mark.db, pytest.mark.skipif(not URL, reason="MINISTP_TEST_DATABASE_URL not set")]
DOCS = Path(__file__).resolve().parents[2] / "docs" / "erd"


@pytest.fixture
def conn():
    with psycopg.connect(URL) as c:
        yield c


def test_committed_erd_is_current(conn):
    committed = (DOCS / "ERD.md").read_text(encoding="utf-8")
    fresh = erd.generate(conn, (DOCS / "HISTORY.md").read_text(encoding="utf-8"), committed)
    assert fresh == committed, "스키마가 바뀌었어요: python scripts/gen_erd.py 로 ERD를 다시 만들어 주세요"


def test_every_table_and_column_has_a_korean_name(conn):
    catalog = erd.build_catalog(conn, erd.schema_sql())
    assert len([t for t in catalog.values() if t["kind"] == "table"]) == 157   # v2.0: +고객(v2.14 법인), 계좌, 상태 이력, 마이그레이션 기록 · v2.1: +공통코드 그룹, 공통코드 · v2.2: +일 마감 · v2.3: +감사 로그 · v2.4: +권리 원장 · v2.7: +종목 마스터 이력, 적재 기록 · v2.8: +사용자, 결재 권한, 주문 요청, 요청 줄, 결재 이력, 전송 이력 · v2.11: +ERP 전송 이력, 전송 전표, 전송 무효 · v2.12: +마감 점검 단계 기준, 점검 결과, 단계별 결과 · v2.14: +법인 ERP 회사코드 이력 · v2.15: +법인 정보 이력 · v2.16: +한도 종류, 투자 지침, 지침 한도 이력, 계좌 지침 매핑 · v2.17: +적재별 전일 거래량 · v2.18: +업로드 이력, 업로드 행별 결과 · v2.19: +법인 계정과목표, 계정 매핑, 모형 줄 매핑, ERP 설정 · v2.20: +기초 잔고 · v2.21: +계좌 수수료율 · v2.23: +기관, 기관명·역할·식별자 이력, 종목 발행사, 법인 기관, 외부 적재·차이·종료, 상장 정보 이력, 업종 이력 · v2.24: +배분 장부, 장부 배분, 체결 배분, 배분 비율표, 비율표 장부별 비율, 비율표 이력, 계좌 배분 여부 이력, 미배분 체결, 배분 정정, 배분 정정 결정, 장부 지침 매핑 · v2.25: +종목 자산군 이력, 목표 자산배분 세트, 자산군별 목표 · v2.27: +장부 전표, 장부 전표 명세 · v2.29: +입출금 장부 지정 · v2.31: +장부 간 대체 요청, 장부 간 대체 결정 · v2.32: +그룹 주문, 그룹 주문 계좌별 요청 · v2.33: +계좌 법인 이력, 장부 계좌 매핑 · v2.34: +종목 마스터 상세 이력 · v2.35: +전략, 전략 버전, 전략 승인 이력, 전략 주문 · v2.36: +AI 작업·이력·호출·검토, AI 법인 설정·킬 스위치·모델·한도·작업자, 블록 요청서·잇댐·처리, 위임·처리·위임 주문·사후 확인, 전략 실험 · v2.39~v2.44: 채권 12 · v2.45: +종목 목표, 리밸런싱 일정, 리밸런싱 실행 · v2.46: +계정 변경 이력, 관리 분개 모형, 모형 이력, 모형 줄 · v2.47: +ETF 구성종목 적재, ETF 구성종목 줄 · v2.48: +사용자 정보 이력, 권한 그룹, 권한 그룹 이력, 그룹별 화면 권한, 사용자 그룹 배정, 비밀번호 이력, 로그인 기록 · v2.49: +공지 규칙 · v2.51: +개발 요청, 요청서 판, 단계 이력, AI 해석서, 증적, 개발 기록, 소스 반출 설정 · v2.52: +저장 바스켓, 저장 바스켓 줄 · v2.53: +날짜별 거래시간 · v2.54: +자산 묶음, 상품 유형 · v2.59: +자산현황 맞춰 보기
    assert erd.missing_names(catalog) == []


def test_missing_comment_is_reported(conn):
    sql = erd.schema_sql() + "\ncreate table extra_t (x int);\n"
    assert set(erd.missing_names(erd.build_catalog(conn, sql))) == {"extra_t", "extra_t.x"}


def test_schema_change_needs_a_version_bump(conn, monkeypatch):
    committed = (DOCS / "ERD.md").read_text(encoding="utf-8")
    changed = (f"-- ERD version: {erd.schema_version(erd.schema_sql())}\ncreate table t (x int);\n"
               "comment on table t is 't'; comment on column t.x is 'x';")
    monkeypatch.setattr(erd, "schema_sql", lambda: changed)
    with pytest.raises(erd.ErdError, match="버전"):
        erd.generate(conn, (DOCS / "HISTORY.md").read_text(encoding="utf-8"), committed)


def test_committed_html_is_current(conn):
    sql = erd.schema_sql()
    html = erd.render_html(erd.build_catalog(conn, sql), erd.schema_version(sql), erd.schema_hash(sql),
                           erd.history_rows((DOCS / "HISTORY.md").read_text(encoding="utf-8")))
    assert html == (DOCS / "erd.html").read_text(encoding="utf-8"), "python scripts/gen_erd.py 로 다시 만들어 주세요"
