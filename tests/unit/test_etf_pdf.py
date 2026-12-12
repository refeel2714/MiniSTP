"""ETF 구성종목(PDF) 받기 (R-154): KIS 응답 읽기, 날짜별 폴더 저장, 명령. 네트워크 없음."""
import datetime as dt
import json
import urllib.parse

from ministp import etf_pdf
from ministp.__main__ import _run
from ministp.broker import KisClient, KisConfig

NOW = dt.datetime(2026, 12, 14, 16, 0)  # noqa: DTZ001  (KisClient는 PC 현지 시각을 써요)
ENV = {"MINISTP_KIS_APP_KEY": "fake-app-key-1234", "MINISTP_KIS_APP_SECRET": "fake-secret",
       "MINISTP_KIS_ACCOUNT": "50001234-01"}
BODY = {"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "정상처리되었습니다.",
        "output1": {"stck_prpr": "77150", "nav": "77162.35", "etf_cu_unit_scrt_cnt": "100000",
                    "etf_cnfg_issu_cnt": "3", "etf_ntas_ttam": "8123456"},
        "output2": [
            {"stck_shrn_iscd": "005930", "hts_kor_isnm": "삼성전자", "stck_prpr": "71000",
             "etf_vltn_amt": "596400000", "etf_cnfg_issu_rlim": "30.12"},
            {"stck_shrn_iscd": "000660", "hts_kor_isnm": "SK하이닉스", "stck_prpr": "180000",
             "etf_vltn_amt": "200000000", "etf_cnfg_issu_rlim": "10.10"},
            {"stck_shrn_iscd": "", "hts_kor_isnm": "원화현금", "stck_prpr": "0",
             "etf_vltn_amt": "1000000", "etf_cnfg_issu_rlim": "0.05"}]}


class Fake:
    def __init__(self, body=BODY):
        self.body, self.calls = body, []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers))
        if url.endswith("/oauth2/tokenP"):
            return 200, {}, {"access_token": "tok", "access_token_token_expired": "2026-12-15 09:00:00"}
        return 200, {"tr_cont": "D"}, self.body


def _client(tmp_path, fake):
    c = KisConfig.from_env(ENV)
    cfg = KisConfig(c.app_key, c.app_secret, c.account_no, c.product_code, token_cache=tmp_path / "t.json")
    return KisClient(cfg, fake, now=lambda: NOW, sleep=lambda s: None)


def test_client_asks_the_component_tr_with_the_symbol(tmp_path):
    fake = Fake()
    body = _client(tmp_path, fake).get_etf_components("069500")
    method, url, headers = fake.calls[-1]
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert method == "GET" and url.split("?")[0].endswith("/uapi/etfetn/v1/quotations/inquire-component-stock-price")
    assert headers["tr_id"] == "FHKST121600C0"
    assert q["FID_INPUT_ISCD"] == ["069500"] and q["FID_COND_SCR_DIV_CODE"] == ["11216"]
    assert body["output2"][0]["hts_kor_isnm"] == "삼성전자"


def test_parse_reads_head_and_components():
    c = etf_pdf.parse("069500", BODY)
    assert (c.nav, c.cu_units, c.count) == (77162.35, 100000, 3)
    assert [x.code for x in c.components] == ["005930", "000660", ""]
    assert round(c.weight_sum, 2) == 40.27 and c.missing == ()


def test_parse_names_the_fields_the_answer_lacks():
    c = etf_pdf.parse("069500", {"output1": [{"nav": "1"}], "output2": [{"stck_shrn_iscd": "005930"}]})
    assert "output1.etf_cu_unit_scrt_cnt" in c.missing and "output2.etf_cnfg_issu_rlim" in c.missing
    assert c.components[0].weight is None


def test_save_keeps_the_answer_and_sets_aside_an_earlier_different_one(tmp_path):
    first = etf_pdf.save(tmp_path, NOW.date(), "069500", BODY, NOW)
    assert first.changed and first.path == tmp_path / "2026-12-14" / "069500.json"
    assert json.loads(first.path.read_text(encoding="utf-8"))["body"] == BODY
    assert not etf_pdf.save(tmp_path, NOW.date(), "069500", BODY, NOW + dt.timedelta(minutes=5)).changed
    other = {**BODY, "output2": BODY["output2"][:1]}
    assert etf_pdf.save(tmp_path, NOW.date(), "069500", other, NOW + dt.timedelta(minutes=9)).changed
    names = sorted(p.name for p in (tmp_path / "2026-12-14").iterdir())
    assert names == ["069500.20261214T160000.json", "069500.json"]


def test_command_saves_each_symbol_and_writes_no_database(tmp_path, capsys):
    fake = Fake()

    def factory(cfg):
        return KisClient(KisConfig(cfg.app_key, cfg.app_secret, cfg.account_no, cfg.product_code,
                                   token_cache=tmp_path / "t.json"), fake, now=lambda: NOW, sleep=lambda s: None)

    def no_db(*a, **k):
        raise AssertionError("DB에 붙으면 안 돼요")

    rc = _run(["etf-pdf", "fetch", "069500", "--keys"], environ={**ENV, "MINISTP_ETF_PDF_DIR": str(tmp_path / "pdf")},
              client_factory=factory, connect=no_db, now=lambda: NOW)
    out = capsys.readouterr().out
    assert rc == 0 and (tmp_path / "pdf" / "2026-12-14" / "069500.json").exists()
    assert "구성종목 3개" in out and "삼성전자" in out and "output2 키:" in out


def test_command_refuses_the_live_server(tmp_path, capsys):
    rc = _run(["etf-pdf", "fetch", "069500"], environ={**ENV, "MINISTP_KIS_ENV": "live", "MINISTP_ALLOW_LIVE": "1"},
              client_factory=lambda cfg: None, connect=None, now=lambda: NOW)
    assert rc == 2 and "모의투자" in capsys.readouterr().out


class Paged(Fake):
    """연속 표시 M이 오면 다음 쪽을 주는 가짜 서버."""

    def __init__(self, pages):
        super().__init__()
        self.pages = list(pages)

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers))
        if url.endswith("/oauth2/tokenP"):
            return 200, {}, {"access_token": "tok", "access_token_token_expired": "2026-12-15 09:00:00"}
        cont, rows = self.pages.pop(0)
        return 200, {"tr_cont": cont}, {**BODY, "output2": rows}


def test_client_follows_continuation_and_stops_on_a_repeated_page(tmp_path):
    a, b, c = BODY["output2"]
    fake = Paged([("M", [a]), ("M", [b, c]), ("M", [b, c])])
    body = _client(tmp_path, fake).get_etf_components("069500")
    assert [r["hts_kor_isnm"] for r in body["output2"]] == ["삼성전자", "SK하이닉스", "원화현금"]
    assert body["ministp_tr_cont"] == ["M", "M", "M"]
    assert [h["tr_cont"] for _, u, h in fake.calls if "tokenP" not in u] == ["", "N", "N"]


def test_one_page_answer_is_kept_as_is(tmp_path):
    body = _client(tmp_path, Paged([("D", BODY["output2"][:1])])).get_etf_components("069500")
    assert len(body["output2"]) == 1 and body["ministp_tr_cont"] == ["D"]
