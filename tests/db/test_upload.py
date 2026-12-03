"""일괄 업로드 (R-108): 법인이 가진 기준정보를 엑셀·CSV 한 파일로 검증·미리보기·적용하고 이력에 남겨요."""
import datetime as dt
from decimal import Decimal

import pytest

from db.test_approval import DAY, as_  # noqa: F401
from db.test_ops import conn  # noqa: F401
from ministp import __main__ as cli
from ministp import accounts, approval, limits, upload
from ministp.upload import UploadError

psycopg = pytest.importorskip("psycopg")
openpyxl = pytest.importorskip("openpyxl")

SHEETS = {
    "법인": [["법인ID*", "별칭*", "법인명", "사업자등록번호", "결산월", "ERP회사코드", "적용시작일", "사유"],
           ["C0002", "제조", "(주)가나제조", "123-45-67890", 12, "2000", "2026-11-20", "도입"],
           ["C0003", "유통", "(주)다라유통", None, 3, None, dt.date(2026, 11, 20), None]],
    "위탁계좌": [["계좌ID*", "법인ID*", "별칭*", "인증정보이름*", "개설일*", "상태", "상태적용일", "사유"],
             ["A0002", "C0002", "제조 운용", "KIS_2", "2026-11-20", None, None, None],
             ["A0003", "C0003", "유통 운용", "KIS_3", "2026-11-20", "SUSPENDED", "2026-11-20", "해지 예정"]],
    "사용자": [["사용자ID*", "이름*"], ["kim", "김"], ["lee", "이"]],
    # 권한 관리 행이 뒤에 있어도 먼저 넣어요 (권한 관리자가 없는 DB)
    "결재권한": [["사용자ID*", "권한*", "계좌ID", "부여", "1건한도", "셀프승인", "적용시작일", "사유"],
             ["lee", "ORDER_WRITE", "A0002", "Y", None, None, None, None],
             ["kim", "ORDER_APPROVE", None, "Y", "10,000,000", "Y", None, None],
             ["kim", "RIGHTS_ADMIN", None, None, None, None, None, None]],
    "한도종류": [["종류코드*", "이름*", "계산방식*", "위반기준", "근거", "사용", "순서", "설명"],
             ["OWNERSHIP_RC", "내규 지분율", "OWNERSHIP", "3", "투자 내규 5조", "Y", None, None]],
    "투자지침": [["지침ID*", "이름*", "설명"], ["G02", "제조 지침", "보수적"]],
    "지침한도": [["지침ID*", "종류코드*", "한도*", "적용시작일", "사유"],
             ["G02", "SYMBOL_WEIGHT", "20", None, None],
             ["G02", "OWNERSHIP_RC", "2.5", None, None],
             ["G02", "FLAGGED_BUY", "on", None, None]],
    "계좌지침": [["계좌ID*", "지침ID*", "적용시작일", "사유"], ["A0002", "G02", None, None], ["A0003", "없음", None, None]],
}


def workbook(path, sheets=SHEETS, guide=True):
    wb = openpyxl.Workbook()
    wb.active.title = "안내"
    if guide:
        wb.active.append(["이 시트는 읽지 않아요"])
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    wb.save(path)
    return path


def snapshot(conn):
    return {t: conn.execute(f"select count(*) from {t}").fetchone()[0]  # noqa: S608 - fixed names
            for t in ("companies", "company_profiles", "company_erp_codes", "trading_accounts",
                      "account_status_history", "app_users", "user_rights", "limit_kinds", "investment_guides",
                      "guide_limits", "account_guides", "upload_batches", "audit_log")}


def test_check_previews_every_row_and_writes_nothing(conn, tmp_path):  # noqa: F811
    f = workbook(tmp_path / "도입.xlsx")
    before = snapshot(conn)
    with as_("kim"):
        out = upload.check(conn, f, DAY)
    assert snapshot(conn) == before
    assert not out.errors and (out.count("NEW"), out.count("CHANGE"), out.count("SAME")) == (14, 1, 1)
    # 새 계좌는 G00으로 시작해서 A0002는 G00→G02 바뀜, A0003은 이미 G00이라 같음
    assert out.kinds == ["COMPANY", "ACCOUNT", "USER", "RIGHT", "LIMIT_KIND", "GUIDE", "GUIDE_LIMIT", "ACCOUNT_GUIDE"]
    rights = [r.key for r in out.results if r.kind == "RIGHT"]
    assert rights == ["lee:ORDER_WRITE:A0002", "kim:ORDER_APPROVE:*", "kim:RIGHTS_ADMIN:*"]   # 결과는 파일 순서
    a3 = next(r for r in out.results if r.key == "A0003" and r.kind == "ACCOUNT")
    assert a3.changes["status"] == "SUSPENDED" and a3.changes["credential_ref"] == "KIS_3"


def test_apply_puts_the_whole_file_in_through_the_usual_functions(conn, tmp_path):  # noqa: F811
    f = workbook(tmp_path / "도입.xlsx")
    with as_("kim"):
        out = upload.apply(conn, f, DAY)
    assert out.applied and out.batch_id == 1
    p = accounts.profile_on(conn, "C0002", DAY)
    assert (p.legal_name, p.biz_reg_no, p.fiscal_end_month) == ("(주)가나제조", "1234567890", 12)
    assert accounts.erp_code_on(conn, "C0002", DAY) == "2000" and accounts.erp_code_on(conn, "C0003", DAY) is None
    assert accounts.profile_on(conn, "C0003", DAY).fiscal_end_month == 3
    assert accounts.get_account(conn, "A0003").status == "SUSPENDED"
    r = approval.rights_of(conn, "kim", "A0002", DAY)
    assert set(r) == {"ORDER_APPROVE", "RIGHTS_ADMIN"} and r["ORDER_APPROVE"].max_order_value == 10_000_000
    assert r["ORDER_APPROVE"].self_approve
    assert set(approval.rights_of(conn, "lee", "A0002", DAY)) == {"ORDER_WRITE"}
    assert limits.kind(conn, "OWNERSHIP_RC").breach == Decimal(3)
    rows = {x.kind: x.value for x in limits.rows_on(conn, "G02", DAY)}
    assert rows["SYMBOL_WEIGHT"] == Decimal(20) and rows["OWNERSHIP_RC"] == Decimal("2.5") and rows["FLAGGED_BUY"] is True
    assert limits.assigned_on(conn, "A0002", DAY) == ("G02", DAY) and limits.assigned_on(conn, "A0003", DAY)[0] == "G00"
    # 이력: 파일 한 행과 행별 결과, 감사 로그에는 업로드 한 줄과 원래 명령의 행위들
    assert upload.history(conn)[0][3:] == ("도입.xlsx", "COMPANY,ACCOUNT,USER,RIGHT,LIMIT_KIND,GUIDE,GUIDE_LIMIT,"
                                          "ACCOUNT_GUIDE", "APPLIED", 14, 1, 1, 0)
    assert len(upload.rows_of(conn, 1)) == 16
    acts = [a for (a,) in conn.execute("select action from audit_log order by id")]
    assert acts[-1] == "UPLOAD" and acts.count("COMPANY_ADD") == 2 and "RIGHT_GRANT" in acts
    with as_("lee"):                                                  # 그 뒤로는 권한 관리자만 올려요
        with pytest.raises(UploadError, match="권한 관리자만"):
            upload.check(conn, f, DAY)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):       # 이력은 고치지 않아요
        conn.execute("update upload_batches set outcome = 'REFUSED'")


def test_the_same_file_again_changes_nothing_and_a_changed_file_adds_history_rows(conn, tmp_path):  # noqa: F811
    f = workbook(tmp_path / "도입.xlsx")
    with as_("kim"):
        upload.apply(conn, f, DAY)
        before = snapshot(conn)
        again = upload.apply(conn, f, DAY)
    assert again.count("SAME") == 16 and again.count("NEW") == 0
    after = snapshot(conn)
    assert {k: after[k] - before[k] for k in after if after[k] != before[k]} == {"upload_batches": 1, "audit_log": 1}
    later = DAY + dt.timedelta(days=10)
    sheets = {k: [list(r) for r in v] for k, v in SHEETS.items()}
    sheets["법인"][1][2], sheets["법인"][1][6] = "(주)가나제조홀딩스", "2026-12-01"     # 법인명 변경
    sheets["지침한도"][1][2] = "15"
    sheets["위탁계좌"][2][5], sheets["위탁계좌"][2][6] = "OPEN", None
    g = workbook(tmp_path / "변경.xlsx", sheets)
    with as_("kim"):
        out = upload.apply(conn, g, later)
    changed = {(r.kind, r.key): r.changes for r in out.results if r.action == "CHANGE"}
    assert changed == {("COMPANY", "C0002"): {"legal_name": ["(주)가나제조", "(주)가나제조홀딩스"]},
                       ("ACCOUNT", "A0003"): {"status": ["SUSPENDED", "OPEN"]},
                       ("GUIDE_LIMIT", "G02:SYMBOL_WEIGHT"): {"value": ["20", "15"]}}
    assert accounts.profile_on(conn, "C0002", DAY).legal_name == "(주)가나제조"          # 지난 행은 그대로
    assert accounts.profile_on(conn, "C0002", dt.date(2026, 12, 1)).legal_name == "(주)가나제조홀딩스"


def test_one_bad_row_refuses_the_whole_file_and_the_refusal_is_kept(conn, tmp_path):  # noqa: F811
    sheets = {k: [list(r) for r in v] for k, v in SHEETS.items()}
    sheets["위탁계좌"].append(["A0004", "C0009", "없는 법인", "KIS_4", "2026-11-20", None, None, None])
    sheets["위탁계좌"].append(["A0002", "C0002", "또", "KIS_5", "2026-11-20", None, None, None])    # 같은 키
    sheets["지침한도"].append(["G02", "SYMBOL_WEIGHT_X", "10", None, None])
    sheets["사용자"].append(["park", None])
    sheets["한도종류"].append(["OWN2", "지분율2", "OWNERSHIP", "300", None, None, None, None])
    f = workbook(tmp_path / "오류.xlsx", sheets)
    before = snapshot(conn)
    with as_("kim"):
        with pytest.raises(UploadError, match="오류 5행이 있어 아무것도 넣지 않았어요"):
            upload.apply(conn, f, DAY)
        out = upload.check(conn, f, DAY)
    after = snapshot(conn)
    assert {k: after[k] - before[k] for k in after if after[k] != before[k]} == {"upload_batches": 1}
    batch = upload.history(conn)[0]
    assert batch[5] == "REFUSED" and batch[9] == 5
    errs = {(e.kind, e.sheet_row): e.message for e in out.errors}
    assert "등록되지 않은 법인" in errs[("ACCOUNT", 4)]
    assert "같은 키가 2행에도" in errs[("ACCOUNT", 5)]
    assert "필수 칸이 비었어요: 이름*" in errs[("USER", 4)]
    assert "한도 종류" in errs[("GUIDE_LIMIT", 5)] or "없는" in errs[("GUIDE_LIMIT", 5)]
    assert "100" in errs[("LIMIT_KIND", 3)]
    kept = [r for r in upload.rows_of(conn, batch[0]) if r[4] == "ERROR"]
    assert len(kept) == 5 and all(r[6] for r in kept)


def test_columns_outside_the_template_and_fixed_values_are_refused(conn, tmp_path):  # noqa: F811
    with as_("kim"):
        upload.apply(conn, workbook(tmp_path / "도입.xlsx"), DAY)
        f = workbook(tmp_path / "열.xlsx", {
            "위탁계좌": [["계좌ID*", "법인ID*", "별칭*", "인증정보이름*", "개설일*", "계좌번호"],
                     ["A0005", "C0002", "새", "KIS_6", "2026-11-20", "12345678-01"]],
            "법인": [["법인ID", "별칭"], ["C0002", "제조2"]],
            "투자지침": [["지침ID", "이름"], ["G02", "다른 이름"]],
            "한도종류": [["종류코드", "이름", "계산방식"], ["OWNERSHIP_RC", "내규 지분율", "SYMBOL_WEIGHT"]]})
        out = upload.check(conn, f, DAY)
    msgs = [e.message for e in out.errors]
    assert any("양식에 없는 열이에요: '계좌번호'" in m for m in msgs)
    assert not any(r.key == "A0005" for r in out.results)          # 그 시트는 한 행도 읽지 않아요
    assert any("별칭은 등록한 뒤 바꾸지 않아요" in m for m in msgs)
    assert any("지침 이름은 등록한 뒤 바꾸지 않아요" in m for m in msgs)
    assert any("계산 방식은 등록한 뒤 바꾸지 않아요" in m for m in msgs)


def test_csv_in_cp949_with_the_kind_read_from_its_header(conn, tmp_path):  # noqa: F811
    f = tmp_path / "법인.csv"
    f.write_bytes("법인ID,별칭,법인명\r\nC0002,제조,(주)가나제조\r\n".encode("cp949"))
    with as_("kim"):
        out = upload.apply(conn, f, DAY)
    assert [(r.kind, r.key, r.action) for r in out.results] == [("COMPANY", "C0002", "NEW")]
    g = tmp_path / "모름.csv"
    g.write_text("코드,이름\nX,Y\n", encoding="utf-8")
    with pytest.raises(UploadError, match="--kind"):
        upload.check(conn, g, DAY)


def test_a_template_filled_with_the_database_uploads_as_all_same(conn, tmp_path):  # noqa: F811
    with as_("kim"):
        upload.apply(conn, workbook(tmp_path / "도입.xlsx"), DAY)
        t = upload.write_template(tmp_path / "지금.xlsx", upload.KINDS.values(), conn, DAY)
        out = upload.check(conn, t, DAY)
    assert not out.errors and out.count("NEW") == 0 and out.count("CHANGE") == 0
    assert out.count("SAME") >= 16
    wb = openpyxl.load_workbook(t)
    assert wb.sheetnames[0] == "안내" and wb["법인"]["A1"].value == "법인ID*"
    blank = upload.write_template(tmp_path / "빈.csv", [upload.kind_by_name("account")])
    assert blank.read_bytes().startswith(b"\xef\xbb\xbf") and "계좌ID*" in blank.read_text(encoding="utf-8-sig")
    with pytest.raises(UploadError, match="이미 있는 파일"):
        upload.write_template(blank, [upload.kind_by_name("account")])


def test_the_command(conn, tmp_path, capsys):  # noqa: F811
    from db.test_accounts import ENV, at
    kw = dict(environ=ENV, now=at(8, 0))
    nobody = workbook(tmp_path / "남.xlsx", {"사용자": [["사용자ID", "이름"], ["kim", "김"]]})
    assert cli.run(["upload", "check", str(nobody)], **kw) == 2      # 올리는 사람이 파일에 없으면 시작할 수 없어요
    assert "올리는 사람" in capsys.readouterr().out
    import getpass
    me = getpass.getuser()                                          # 명령은 PC 로그인 이름으로 올려요
    sheets = {k: [[me if c == "kim" else c for c in r] for r in v] for k, v in SHEETS.items()}
    f = workbook(tmp_path / "도입.xlsx", sheets)
    assert cli.run(["upload", "check", str(f)], **kw) == 0
    out = capsys.readouterr().out
    assert "[법인] 새로 2" in out and "미리보기예요" in out
    assert cli.run(["upload", "apply", str(f)], **kw) == 0
    assert "적용했어요: UPLOAD-1" in capsys.readouterr().out
    assert cli.run(["upload", "history"], **kw) == 0
    assert "UPLOAD-1" in capsys.readouterr().out
    assert cli.run(["upload", "show", "1"], **kw) == 0
    assert "법인    2행 C0002: 새로" in capsys.readouterr().out
    bad = workbook(tmp_path / "오류.xlsx", {"사용자": [["사용자ID", "이름"], ["x y", "공백"]]})
    assert cli.run(["upload", "check", str(bad)], **kw) == 2
    assert cli.run(["upload", "apply", str(bad)], **kw) == 1
    out = capsys.readouterr().out
    assert "공백을 넣지 않아요" in out and "아무것도 넣지 않았어요" in out
    t = tmp_path / "양식.xlsx"
    assert cli.run(["upload", "template", "--out", str(t)], **kw) == 0 and t.exists()
