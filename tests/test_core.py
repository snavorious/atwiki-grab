#!/usr/bin/env python3
"""Offline unit tests for atwikicore.py."""
import io
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import atwikicore
import warcutil


class _FakeResp:
    def __init__(self, status, url, headers, body, reason="OK"):
        self.status = status
        self._url = url
        self.headers = headers
        self._body = body
        self.reason = reason

    def geturl(self):
        return self._url

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_ssrf_guard():
    for bad in (
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "file:///etc/passwd",
    ):
        try:
            atwikicore._check_public_url(bad)
            raise AssertionError("should have blocked %s" % bad)
        except ValueError:
            pass
    assert atwikicore._is_reserved_ip("127.0.0.1")
    assert atwikicore._is_reserved_ip("192.168.1.1")
    assert not atwikicore._is_reserved_ip("93.184.216.34")


def test_extractors_exclude_admin_endpoints():
    sample_html = """
    <html><head><title>テストページ - テストwiki | @WIKI</title>
    <link rel="stylesheet" href="//img.atwiki.jp/testwiki/css/123.css" />
    <link rel="stylesheet" href="/common/_skin/base_128n.css?t=1" />
    </head><body>
    <a href="//w.atwiki.jp/testwiki/editx/10.html">編集</a>
    <a href="//w.atwiki.jp/testwiki/backupx/10/list.html">バックアップ</a>
    <a href="//w.atwiki.jp/testwiki/diffx/10.html">差分</a>
    <a href="//w.atwiki.jp/testwiki/attach_backup/10.html">添付履歴</a>
    <a href="//w.atwiki.jp/testwiki/pages/42.html">ページ42</a>
    <a href="https://www49.atwiki.jp/testwiki/pages/99.html">ページ99</a>
    <a href="/testwiki/pages/7.html">ページ7</a>
    <img src="//img.atwiki.jp/testwiki/attach/10/1/pic.png" />
    <img src="//img.atwiki.jp/otherwiki/pub/other.png" />
    <a href="https://example.org/docs/info">外部リンク</a>
    </body></html>
    """
    assets = atwikicore.extract_wiki_assets(sample_html, "testwiki")
    assert assets == [
        "https://img.atwiki.jp/testwiki/css/123.css",
        "https://w.atwiki.jp/common/_skin/base_128n.css?t=1",
        "https://img.atwiki.jp/testwiki/attach/10/1/pic.png",
    ], assets

    pids = atwikicore.extract_page_ids(sample_html, "testwiki")
    assert pids == ["7", "42", "99"], pids

    outlinks = atwikicore.extract_outlinks(sample_html, "testwiki")
    assert outlinks == ["https://example.org/docs/info"], outlinks


def test_archive_page_writes_warc_with_revisit_and_404():
    real_check = atwikicore._check_public_url
    real_build = atwikicore.urllib.request.build_opener
    atwikicore._check_public_url = lambda url: "93.184.216.34"

    page_html = (
        '<html><head><title>Page 4</title>'
        '<link rel="stylesheet" href="//img.atwiki.jp/kuroi/css/1.css">'
        '</head><body><a href="//w.atwiki.jp/kuroi/pages/5.html">p5</a>'
        '<a href="https://ext.example/a">ext</a></body></html>'
    ).encode("utf-8")

    class FakeOpener:
        def open(self, req, timeout=30):
            u = req.full_url
            if u.endswith("/pages/4.html") or u.endswith("/pages/5.html"):
                return _FakeResp(200, u, {"Content-Type": "text/html; charset=utf-8"}, page_html)
            if u.endswith("/css/1.css"):
                return _FakeResp(200, u, {"Content-Type": "text/css"}, b"body{}")
            if u.endswith("/pages/999.html"):
                raise atwikicore.urllib.error.HTTPError(
                    u, 404, "Not Found", {"Content-Type": "text/html"}, io.BytesIO(b"404"))
            raise AssertionError("unexpected URL: " + u)

    atwikicore.urllib.request.build_opener = lambda *a: FakeOpener()
    tmp = tempfile.mkdtemp()
    try:
        wpath = os.path.join(tmp, "test.warc.gz")
        w = warcutil.WarcWriter(wpath, compress="gzip")
        seen = {}
        r1 = atwikicore.archive_page("kuroi", "4", warc=w, delay=0.0, seen_assets=seen)
        r2 = atwikicore.archive_page("kuroi", "5", warc=w, delay=0.0, seen_assets=seen)
        r404 = atwikicore.archive_page("kuroi", "999", warc=w, delay=0.0, seen_assets=seen)
        w.close()

        assert r1["status"] == "archived" and r1["assets_fetched"] == 1
        assert r2["status"] == "archived" and r2["assets_fetched"] == 0 and r2["assets_revisited"] == 1
        assert r404["status"] == "not_found" and r404["http_status"] == 404

        warcutil.verify_warc_integrity(wpath)
        recs = list(warcutil.read_records(wpath))
        types = [h.splitlines()[1] for h, _ in recs]
        assert "WARC-Type: revisit" in types, types
        # Verify request_line and WARC-IP-Address on response
        resp_heads = [h for h, _ in recs if "WARC-Type: response" in h]
        assert any("WARC-IP-Address: 93.184.216.34" in h for h in resp_heads)
    finally:
        atwikicore._check_public_url = real_check
        atwikicore.urllib.request.build_opener = real_build
        import shutil
        shutil.rmtree(tmp)


def test_archive_wiki_walks_paginated_list():
    real_check = atwikicore._check_public_url
    real_build = atwikicore.urllib.request.build_opener
    atwikicore._check_public_url = lambda url: "93.184.216.34"

    top_html = b'<html><title>Top</title><a href="//w.atwiki.jp/demo/pages/1.html">1</a></html>'
    list1 = b'<html><a href="//w.atwiki.jp/demo/pages/2.html">2</a><ul class="atwiki_pagination"><li><a href="?pp=2">2</a></li></ul></html>'
    list2 = b'<html><a href="//w.atwiki.jp/demo/pages/3.html">3</a></html>'

    class FakeOpener:
        def open(self, req, timeout=30):
            u = req.full_url
            if u == "https://w.atwiki.jp/demo/":
                return _FakeResp(200, u, {"Content-Type": "text/html"}, top_html)
            if u == "https://w.atwiki.jp/demo/rss10.xml":
                return _FakeResp(200, u, {"Content-Type": "application/xml"}, b"<rdf:RDF/>")
            if u == "https://w.atwiki.jp/demo/taglist":
                raise atwikicore.urllib.error.HTTPError(u, 404, "Not Found", {}, io.BytesIO(b""))
            if u == "https://w.atwiki.jp/demo/list":
                return _FakeResp(200, u, {"Content-Type": "text/html"}, list1)
            if u == "https://w.atwiki.jp/demo/list?pp=2":
                return _FakeResp(200, u, {"Content-Type": "text/html"}, list2)
            raise AssertionError("unexpected URL: " + u)

    atwikicore.urllib.request.build_opener = lambda *a: FakeOpener()
    tmp = tempfile.mkdtemp()
    try:
        wpath = os.path.join(tmp, "wiki.warc.gz")
        w = warcutil.WarcWriter(wpath, compress="gzip")
        rec = atwikicore.archive_wiki("demo", warc=w, delay=0.0)
        w.close()
        assert rec["status"] == "archived"
        assert rec["list_pages"] == 2
        assert rec["discovered_pages"] == [
            "https://w.atwiki.jp/demo/pages/1.html",
            "https://w.atwiki.jp/demo/pages/2.html",
            "https://w.atwiki.jp/demo/pages/3.html",
        ], rec["discovered_pages"]
    finally:
        atwikicore._check_public_url = real_check
        atwikicore.urllib.request.build_opener = real_build
        import shutil
        shutil.rmtree(tmp)


def test_http_get_retries_429():
    real_check = atwikicore._check_public_url
    real_build = atwikicore.urllib.request.build_opener
    real_sleep = atwikicore.time.sleep
    atwikicore._check_public_url = lambda url: "93.184.216.34"
    atwikicore.time.sleep = lambda s: None
    calls = {"n": 0}

    class FakeOpener:
        def open(self, req, timeout=30):
            calls["n"] += 1
            if calls["n"] == 1:
                raise atwikicore.urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {"Retry-After": "1"}, io.BytesIO(b"slow"))
            return _FakeResp(200, req.full_url, {"Content-Type": "text/plain"}, b"ok")

    atwikicore.urllib.request.build_opener = lambda *a: FakeOpener()
    try:
        st, _u, _h, body = atwikicore.http_get("https://w.atwiki.jp/demo/")
        assert st == 200 and body == b"ok" and calls["n"] == 2
    finally:
        atwikicore._check_public_url = real_check
        atwikicore.urllib.request.build_opener = real_build
        atwikicore.time.sleep = real_sleep
