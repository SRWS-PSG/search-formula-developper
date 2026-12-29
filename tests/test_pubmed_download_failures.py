"""PubMedダウンロードの終了コードと出力ファイルを通信なしで検証する。"""
import re
import sys
import time
from unittest.mock import Mock

import pytest
import requests

from scripts.search.pubmed import download_pubmed_results as download
from scripts.search.query_executor import export_with_abstracts as export


FORMULAS = {
    download: "## PubMed/MEDLINE\n```\n#1 foo\n#2 bar\n#3 #1 AND #2\n```",
    export: "## 1. PubMed/MEDLINE\n```\nfoo\n```\n\n```\nbar\n```",
}
KEY = "test-secret-key"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block_request(*args, **kwargs):
        pytest.fail("Unexpected network request")

    monkeypatch.setattr(requests.sessions.Session, "request", block_request)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("NCBI_API_KEY", KEY)


@pytest.fixture(params=[download, export], ids=["download", "export"])
def script(request):
    return request.param


def run_main(script, tmp_path, monkeypatch, total, *, failures=0, fetched=None,
             search_error=False, missing=None, invalid_formula=False,
             wrong_subquery=False, html=None):
    formula = tmp_path / "search_formula.md"
    formula.write_text("invalid" if invalid_formula else FORMULAS[script], encoding="utf-8")
    output = tmp_path / "results"
    monkeypatch.setattr(sys, "argv", [
        script.__file__, "--formula-file", str(formula), "--output-dir", str(output)
    ])
    starts = []
    searches = []

    def post(url, data, timeout):
        assert data["api_key"] == KEY
        response = Mock(status_code=200)
        if url == script.pubmed_esearch.ESEARCH:
            assert data["term"] == "(foo) AND (bar)"
            searches.append(data)
            if search_error:
                raise requests.Timeout(KEY)
            result = {
                "count": str(total), "webenv": "history", "querykey": "1",
                "idlist": [str(i + 1) for i in range(min(total, data["retmax"]))],
            }
            if wrong_subquery:
                result["querykey"] = "-1"
                result["warninglist"] = {"outputmessages": ["Wrong subquery #42"]}
            if missing:
                del result[missing]
            response.json.return_value = {"esearchresult": result}
            return response

        assert url == script.pubmed_esearch.EFETCH
        if script is download:
            assert data["WebEnv"] == "history" and data["query_key"] == "1"
            start = data["retstart"]
            end = min(start + data["retmax"], total)
        else:
            ids = data["id"].split(",")
            start = int(ids[0]) - 1
            end = start + len(ids)
        starts.append(start)
        if start > 0 and html is not None:
            response.text = html
            return response
        if start > 0 and starts.count(start) <= failures:
            raise requests.Timeout(KEY)
        if fetched is not None:
            end = min(end, fetched)
        response.text = "".join(
            f"PMID- {i + 1}\nTI  - Example\nAB  - PMID- embedded\n"
            for i in range(start, end)
        ) or "No MEDLINE records"
        return response

    monkeypatch.setattr(requests, "post", post)
    code = script.main()
    return code, output, searches, starts


def test_middle_batch_failure(script, tmp_path, monkeypatch, capsys):
    size = 200 if script is download else 100
    code, output, _, starts = run_main(script, tmp_path, monkeypatch, 3 * size, failures=5)
    assert code == 3
    assert starts == [0] + [size] * 4
    assert not list(output.glob("*"))
    out, err = capsys.readouterr()
    assert "EFetch" in err and f"{size + 1}-{2 * size}" in err
    assert KEY not in out + err and "[REDACTED]" in err


@pytest.mark.parametrize("html", ["\n<!DOCTYPE HTML><html>Error</html>", " <HtMl>Error</HtMl>"])
def test_middle_batch_html(script, tmp_path, monkeypatch, capsys, html):
    size = 200 if script is download else 100
    code, output, _, starts = run_main(script, tmp_path, monkeypatch, 3 * size, html=html)
    assert code == 3
    assert starts == [0] + [size] * 4
    assert not list(output.glob("*"))
    assert "HTML" in capsys.readouterr().err


def test_efetch_accepts_xml():
    xml = '<?xml version="1.0"?><PubmedArticleSet/>'
    assert download.pubmed_esearch._parse_efetch(Mock(text=xml)) == xml


@pytest.mark.parametrize("total, failures", [(2, 0), (201, 1), (9999, 0)])
def test_success(script, tmp_path, monkeypatch, capsys, total, failures):
    code, output, searches, starts = run_main(script, tmp_path, monkeypatch, total, failures=failures)
    assert code == 0 and starts
    assert searches[0]["retmax"] == (0 if script is download else 9999)
    if failures:
        assert starts[1] == starts[2]
    ris, = output.glob("*.ris")
    ids = re.findall(r"^ID  - (\d+)", ris.read_text(encoding="utf-8"), re.MULTILINE)
    assert ids == [str(i + 1) for i in range(total)]
    out, err = capsys.readouterr()
    assert not err
    if script is download:
        assert re.fullmatch(rf"\d{{8}}_{total}_pubmed\.ris", ris.name)
        assert "Download complete!" in out and f"Records: {total:,}" in out
    else:
        assert re.fullmatch(r"search_results_all_\d{8}_\d{6}\.ris", ris.name)
        assert "[OK] 保存完了" in out
        summary, = output.glob("search_summary_*.md")
        assert f"取得レコード数: {total:,}件" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("fetched", [0, 1])
def test_mismatch(script, tmp_path, monkeypatch, capsys, fetched):
    code, output, _, _ = run_main(script, tmp_path, monkeypatch, 2, fetched=fetched)
    assert code == 4
    out, err = capsys.readouterr()
    assert f"件数不一致: ESearch 2件 / EFetch {fetched}件" in err
    assert "complete" not in out and "[OK]" not in out
    assert not list(output.glob("*.ris"))
    ris, = output.glob("*.ris.partial")
    assert str(ris) in err and "取り込みの対象にならないよう .ris.partial" in err
    assert ris.read_text(encoding="utf-8").count("TY  - JOUR") == fetched
    if script is download:
        assert re.fullmatch(rf"\d{{8}}_{fetched}of2_pubmed_INCOMPLETE\.ris\.partial", ris.name)
    else:
        assert re.fullmatch(r"search_results_INCOMPLETE_\d{8}_\d{6}\.ris\.partial", ris.name)
        summary, = output.glob("search_summary_*.md")
        text = summary.read_text(encoding="utf-8")
        assert "不完全" in text and f"取得レコード数: {fetched}件" in text
        assert ris.name in text


def test_over_limit(script, tmp_path, monkeypatch, capsys):
    code, output, _, starts = run_main(script, tmp_path, monkeypatch, 10000)
    assert code == 1 and not starts and not list(output.glob("*"))
    err = capsys.readouterr().err
    assert "9,999" in err and "出版年" in err and "E-utilities" in err


def test_wrong_subquery(script, tmp_path, monkeypatch, capsys):
    code, output, _, starts = run_main(script, tmp_path, monkeypatch, 0, wrong_subquery=True)
    assert code == 1 and not starts and not list(output.glob("*"))
    out, err = capsys.readouterr()
    assert "Wrong subquery #42" in err
    assert "No results found." not in out + err


def test_no_results(script, tmp_path, monkeypatch, capsys):
    code, output, _, starts = run_main(script, tmp_path, monkeypatch, 0)
    assert code == 0 and not starts and not list(output.glob("*"))
    assert "No results found." in capsys.readouterr().out


def test_search_failure(script, tmp_path, monkeypatch, capsys):
    code, output, searches, starts = run_main(script, tmp_path, monkeypatch, 2, search_error=True)
    assert code == 3 and len(searches) == 4 and not starts
    assert not list(output.glob("*"))
    out, err = capsys.readouterr()
    assert "ESearch" in err and "[REDACTED]" in err
    assert KEY not in out + err and "No results found." not in out


@pytest.mark.parametrize("missing", ["webenv", "querykey"])
def test_missing_history(tmp_path, monkeypatch, missing):
    code, output, _, starts = run_main(download, tmp_path, monkeypatch, 2, missing=missing)
    assert code == 3 and not starts and not list(output.glob("*"))


def test_invalid_formula(script, tmp_path, monkeypatch):
    code, output, searches, starts = run_main(
        script, tmp_path, monkeypatch, 2, invalid_formula=True
    )
    assert code == 1 and not searches and not starts and not list(output.glob("*"))
