#!/usr/bin/env python3
"""Offline test of pipeline.py with seesaw stubbed out."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
sys.path.insert(0, ROOT)


class _Item(dict):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.logs = []

    def log_output(self, msg, full_line=True):
        self.logs.append(msg)

    def description(self):
        return self.get("item_name", "")


def install_stub():
    seesaw = types.ModuleType("seesaw")
    seesaw.__version__ = "0.10.3"
    for sub in ("config", "externalprocess", "item", "pipeline",
                "project", "task", "tracker"):
        m = types.ModuleType("seesaw." + sub)
        setattr(seesaw, sub, m)
        sys.modules["seesaw." + sub] = m
    sys.modules["seesaw"] = seesaw

    class SimpleTask:
        def __init__(self, name):
            self.name = name

    class ExternalProcess:
        def __init__(self, name, args, max_tries=1, accept_on_exit_code=None,
                     retry_on_exit_code=None, env=None):
            self.name = name
            self.args = args
            self.max_tries = max_tries
            self.accept_on_exit_code = accept_on_exit_code or [0]
            self.retry_on_exit_code = retry_on_exit_code
            self.env = env

    class LimitConcurrent:
        def __init__(self, n, task):
            self.n, self.task = n, task

    class _TrackerTask(SimpleTask):
        calls = []

        def __init__(self, *a, **kw):
            super().__init__("tracker-stub")
            self.args, self.kwargs = a, kw
            _TrackerTask.calls.append((type(self).__name__, a, kw))

    class ItemInterpolation:
        def __init__(self, s):
            self.s = s

    class ItemValue:
        def __init__(self, s):
            self.s = s

    class Pipeline:
        def __init__(self, *tasks):
            self.tasks = list(tasks)

    class Project:
        def __init__(self, **kw):
            self.kw = kw

    sys.modules["seesaw.task"].SimpleTask = SimpleTask
    sys.modules["seesaw.task"].LimitConcurrent = LimitConcurrent
    sys.modules["seesaw.externalprocess"].ExternalProcess = ExternalProcess
    sys.modules["seesaw.config"].realize = lambda v, i: v
    sys.modules["seesaw.config"].NumberConfigValue = lambda **kw: kw
    sys.modules["seesaw.item"].ItemInterpolation = ItemInterpolation
    sys.modules["seesaw.item"].ItemValue = ItemValue
    sys.modules["seesaw.pipeline"].Pipeline = Pipeline
    sys.modules["seesaw.project"].Project = Project
    tr = sys.modules["seesaw.tracker"]
    for fn in ("GetItemFromTracker", "PrepareStatsForTracker",
               "UploadWithTracker", "SendDoneToTracker"):
        setattr(tr, fn, _TrackerTask)
    return LimitConcurrent, _TrackerTask


LimitConcurrent, _TrackerTask = install_stub()
import builtins
builtins.downloader = "testwarrior"
import pipeline as P
import atwikicore
import warcutil

P.ZstdDict.created = time.time()
P.DELAY = 0.0


def _fake_item(tmp, name="wiki:kuroiwiki2\0page:kuroiwiki2:4"):
    it = _Item(item_name=name, data_dir=tmp)
    P.ResolveItem().process(it)
    P.PrepareDirectories("atwiki").process(it)
    return it


def test_resolve():
    it = _Item(item_name="wiki:kuroiwiki2\0page:demo:42\0https://w.atwiki.jp/a/pages/7.html\0https://w.atwiki.jp/b/")
    P.ResolveItem().process(it)
    assert it["item_count"] == 4
    assert [s["name"] for s in it["subitems"]] == [
        "wiki:kuroiwiki2", "page:demo:42", "page:a:7", "wiki:b"
    ]
    for bad in ("", "junk:1", "https://example.com/demo"):
        try:
            P.ResolveItem().process(_Item(item_name=bad))
            raise AssertionError("should have rejected %r" % bad)
        except ValueError:
            pass
    print("test_pipeline: ResolveItem parses wiki:/page:/URLs, rejects junk")


def test_prepare_dirs():
    tmp = tempfile.mkdtemp()
    try:
        it = _fake_item(tmp)
        assert os.path.isdir(it["item_dir"])
        assert it["upload_warc_name"].endswith(".warc.gz")
        assert it["warc_path"].startswith(it["item_dir"])
    finally:
        shutil.rmtree(tmp)
    print("test_pipeline: PrepareDirectories creates canonical filenames")


def test_archive_item_mixed_and_not_found():
    tmp = tempfile.mkdtemp()
    real_wiki = atwikicore.archive_wiki
    real_page = atwikicore.archive_page

    atwikicore.archive_wiki = lambda wid, warc=None, delay=0.0, seen_assets=None, log=print: {
        "id": wid, "wiki_id": wid, "status": "archived", "http_status": 200,
        "title": "Kuroi", "assets_fetched": 1, "assets_revisited": 0,
        "outlinks": ["https://ext.example/1"],
    }
    atwikicore.archive_page = lambda wid, pid, warc=None, delay=0.0, seen_assets=None, log=print: {
        "id": "%s:%s" % (wid, pid), "wiki_id": wid, "page_id": pid,
        "status": "not_found" if pid == "999" else "archived",
        "http_status": 404 if pid == "999" else 200,
        "title": None if pid == "999" else "P",
        "assets_fetched": 0, "assets_revisited": 0,
        "outlinks": [],
    }
    try:
        it = _fake_item(tmp, name="wiki:kuroi\0page:kuroi:999")
        P.run_archive_item(it)
        manifest = json.loads(open("%(item_dir)s/%(warc_file_base)s_data.txt" % it).read())
        assert manifest["archived"] == 2
        assert manifest["failed"] == 0
        assert open("%(item_dir)s/%(warc_file_base)s_bad-items.txt" % it).read().strip() == ""
    finally:
        atwikicore.archive_wiki = real_wiki
        atwikicore.archive_page = real_page
        shutil.rmtree(tmp)
    print("test_pipeline: not_found archived cleanly, not marked bad")


def test_archive_item_transient_failure_bad():
    tmp = tempfile.mkdtemp()
    real_page = atwikicore.archive_page
    atwikicore.archive_page = lambda *a, **kw: {
        "id": "kuroi:1", "wiki_id": "kuroi", "page_id": "1",
        "status": "rate_limited", "http_status": 429,
    }
    try:
        it = _fake_item(tmp, name="page:kuroi:1")
        P.run_archive_item(it)
        assert it["bad_items"] == ["page:kuroi:1"]
        assert not os.path.exists(it["warc_path"])
        P.SetBadUrls().process(it)
        assert it["item_name"] == ""
    finally:
        atwikicore.archive_page = real_page
        shutil.rmtree(tmp)
    print("test_pipeline: transient 429 marks _bad-items.txt and SetBadUrls clears item_name")


def test_check_integrity_and_movefiles():
    tmp = tempfile.mkdtemp()
    try:
        it = _fake_item(tmp, name="wiki:demo")
        w = warcutil.WarcWriter(it["warc_path"], compress="gzip")
        w.write_record("response", "https://w.atwiki.jp/demo/", b"ok", "text/html",
                       http_head=b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        w.close()
        with open(it["data_txt_path"], "w") as fh:
            fh.write('{"archived": 1}')
        P.CheckIntegrity().process(it)
        P.MoveFiles().process(it)
        assert os.path.exists(it["upload_warc_path"])
        # _data.txt must be promoted alongside the WARC, not deleted with the
        # rest of item_dir -- the real ArchiveTeam convention (confirmed from
        # pastebin-grab/reddit-grab/etc.'s own live source) uploads both.
        assert os.path.exists(it["upload_data_txt_path"])
        assert not os.path.isdir(it["item_dir"])
    finally:
        shutil.rmtree(tmp)
    print("test_pipeline: CheckIntegrity and MoveFiles verified")


def test_pipeline_shape_and_worker():
    names = []
    for t in P.pipeline.tasks:
        inner = t.task if isinstance(t, LimitConcurrent) else t
        names.append("LimitConcurrent(%s)" % inner.name if isinstance(t, LimitConcurrent) else inner.name)
    assert names == [
        "CheckIP", "tracker-stub", "ResolveItem", "PrepareDirectories",
        "ArchiveItem", "SetBadUrls", "CheckIntegrity", "tracker-stub",
        "MoveFiles", "LimitConcurrent(tracker-stub)", "tracker-stub",
    ], names
    upload_tasks = [
        (t.task if isinstance(t, LimitConcurrent) else t)
        for t in P.pipeline.tasks
        if isinstance((t.task if isinstance(t, LimitConcurrent) else t), _TrackerTask)
        and "files" in (t.task if isinstance(t, LimitConcurrent) else t).kwargs
    ]
    # Two files (the WARC + its _data.txt stats sidecar) in ONE upload task:
    # confirmed directly from pastebin-grab/reddit-grab/egloos-grab/
    # github-grab/recroom-grab's own real, live RsyncUpload calls -- the
    # single-file restriction in seesaw only applies to the unused CurlUpload
    # fallback.
    assert len(upload_tasks) == 1 and len(upload_tasks[0].kwargs["files"]) == 2

    ai = P.ArchiveItem()
    assert isinstance(ai, P.ExternalProcess)
    assert "--worker" in ai.args
    with tempfile.TemporaryDirectory() as tmp:
        payload = {
            "item_name": "", "item_dir": tmp, "warc_file_base": "t",
            "warc_path": os.path.join(tmp, "t.warc.gz"), "warc_ext": "gz",
            "dict_project": "atwiki", "dict_id": None, "zstd_dict_path": None,
            "item_count": 0, "subitems": [],
        }
        res = subprocess.run(
            [sys.executable, os.path.join(ROOT, "pipeline.py"), "--worker"],
            input=json.dumps(payload), capture_output=True, text=True, timeout=15,
        )
        assert res.returncode == 0, res.stderr
    print("test_pipeline: canonical 11-stage shape, 1-file upload, and --worker verified")


def main():
    test_resolve()
    test_prepare_dirs()
    test_archive_item_mixed_and_not_found()
    test_archive_item_transient_failure_bad()
    test_check_integrity_and_movefiles()
    test_pipeline_shape_and_worker()
    print("test_pipeline: all passed")


if __name__ == "__main__":
    main()
