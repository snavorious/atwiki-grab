"""ArchiveTeam seesaw pipeline for w.atwiki.jp (@WIKI).

Item formats:
  wiki:<wiki_id>              - archives wiki root, rss10.xml, taglist, /list
  page:<wiki_id>:<page_id>    - archives /<wiki_id>/pages/<page_id>.html + assets
  https://w.atwiki.jp/<wiki>/ - alias for wiki:<wiki_id>
  https://w.atwiki.jp/<wiki>/pages/<page_id>.html - alias for page:<wiki_id>:<page_id>

Tracker-facing parameters match the other projects in this warrior family:
  TRACKER_ID = "atwiki"
  TRACKER_HOST = "legacy-api.arpa.li"
  MULTI_ITEM_SIZE = 20
"""
import collections
import collections.abc
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time

for _name in ("MutableMapping", "Mapping", "MutableSequence", "Sequence",
              "Callable", "Iterable", "Container"):
    if not hasattr(collections, _name):
        setattr(collections, _name, getattr(collections.abc, _name))

_IS_WORKER = (__name__ == "__main__" and "--worker" in sys.argv[1:])

if not _IS_WORKER:
    import seesaw
    from seesaw.config import realize, NumberConfigValue
    from seesaw.externalprocess import ExternalProcess
    from seesaw.item import ItemInterpolation, ItemValue
    from seesaw.pipeline import Pipeline
    from seesaw.project import Project
    from seesaw.task import SimpleTask, LimitConcurrent
    from seesaw.tracker import GetItemFromTracker, PrepareStatsForTracker, \
        UploadWithTracker, SendDoneToTracker
else:
    class _DummyTask(object):
        pass
    SimpleTask = ExternalProcess = PrepareStatsForTracker = _DummyTask
    UploadWithTracker = SendDoneToTracker = _DummyTask


def _version_tuple(text):
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


if not _IS_WORKER and _version_tuple(seesaw.__version__) < (0, 8, 5):
    raise Exception("This pipeline needs seesaw version 0.8.5 or higher "
                    "(found %s)." % seesaw.__version__)

try:
    HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    HERE = os.getcwd()
sys.path.insert(0, HERE)
import atwikicore                                          # noqa: E402
import warcutil                                            # noqa: E402
from warcutil import WarcWriter, SOFTWARE, fetch_zstd_dict_meta, \
    submit_backfeed, verify_warc_integrity                 # noqa: E402

###########################################################################
VERSION = "20261204.01"
USER_AGENT = atwikicore.UA
OPERATOR = "Archive Team"
TRACKER_ID = "atwiki"
TRACKER_HOST = "legacy-api.arpa.li"
MULTI_ITEM_SIZE = 20
DELAY = 0.5

URLS_BACKFEED_KEY = os.environ.get("URLS_BACKFEED_KEY") or None
try:
    import zstandard as _zstd
    _HAS_ZSTD = True
except ImportError:
    _zstd = None
    _HAS_ZSTD = False


class ZstdDict(object):
    """TTL-cached zstd dictionary metadata (1800s TTL)."""
    created = 0
    data = None
    dict_id = None
    dict_project = None

    @classmethod
    def get(cls):
        if not _HAS_ZSTD:
            return None, None, None
        now = time.time()
        if now - cls.created >= 1800:
            cls.data, cls.dict_id, cls.dict_project = fetch_zstd_dict_meta(
                TRACKER_HOST, TRACKER_ID)
            cls.created = now
        return cls.data, cls.dict_id, cls.dict_project


_WIKI_URL_RE = re.compile(
    r"^https?://(?:w|www\d+)\.atwiki\.jp/([A-Za-z0-9_-]+)/?$"
)
_PAGE_URL_RE = re.compile(
    r"^https?://(?:w|www\d+)\.atwiki\.jp/([A-Za-z0-9_-]+)/pages/(\d+)\.html$"
)
_WIKI_ITEM_RE = re.compile(r"^wiki:([A-Za-z0-9_-]+)$")
_PAGE_ITEM_RE = re.compile(r"^page:([A-Za-z0-9_-]+):(\d+|top)$")


def parse_item(raw):
    raw = raw.strip()
    m = _WIKI_ITEM_RE.match(raw)
    if m:
        wid = m.group(1)
        return {"name": "wiki:%s" % wid, "type": "wiki", "wiki_id": wid}
    m = _PAGE_ITEM_RE.match(raw)
    if m:
        wid, pid = m.group(1), m.group(2)
        return {"name": "page:%s:%s" % (wid, pid), "type": "page",
                "wiki_id": wid, "page_id": pid}
    m = _PAGE_URL_RE.match(raw)
    if m:
        wid, pid = m.group(1), m.group(2)
        return {"name": "page:%s:%s" % (wid, pid), "type": "page",
                "wiki_id": wid, "page_id": pid}
    m = _WIKI_URL_RE.match(raw)
    if m:
        wid = m.group(1)
        return {"name": "wiki:%s" % wid, "type": "wiki", "wiki_id": wid}
    raise ValueError("Unrecognized atwiki item name: %r" % raw)


###########################################################################
class CheckIP(SimpleTask):
    _HOSTS = [
        ("ifconfig.me", "https://ifconfig.me/ip"),
        ("icanhazip.com", "https://icanhazip.com"),
        ("ipinfo.io", "https://ipinfo.io/ip"),
        ("checkip.amazonaws.com", "https://checkip.amazonaws.com"),
        ("api.ipify.org", "https://api.ipify.org"),
    ]
    _idx = 0

    def __init__(self):
        SimpleTask.__init__(self, "CheckIP")
        self._counter = 0

    def process(self, item):
        if self._counter <= 0:
            host, _url = self._HOSTS[CheckIP._idx % len(self._HOSTS)]
            CheckIP._idx += 1
            try:
                socket.gethostbyname(host)
            except OSError as exc:
                raise Exception("CheckIP failed for %s: %s" % (host, exc))
            item.log_output("CheckIP ok (%s).\n" % host)
            self._counter = 10
        else:
            self._counter -= 1


class ResolveItem(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "ResolveItem")

    def process(self, item):
        raw = item["item_name"]
        parts = [p for p in raw.split("\0") if p.strip()]
        if not parts:
            raise ValueError("Empty item_name")
        subs = [parse_item(p) for p in parts]
        item["subitems"] = subs
        item["item_count"] = len(subs)
        item["item_type"] = subs[0]["type"]
        item["item_value"] = subs[0]["wiki_id"]
        item.log_output("resolved %d item(s); first: %s\n"
                        % (len(subs), subs[0]["name"]))


class PrepareDirectories(SimpleTask):
    def __init__(self, warc_prefix):
        SimpleTask.__init__(self, "PrepareDirectories")
        self.warc_prefix = warc_prefix

    def process(self, item):
        item_name = item["item_name"]
        dirname = "/".join((item["data_dir"],
                            hashlib.sha1(item_name.encode("utf-8")).hexdigest()))
        if os.path.isdir(dirname):
            shutil.rmtree(dirname)
        os.makedirs(dirname)

        item_dir = os.path.abspath(dirname)
        item["item_dir"] = item_dir
        base = "-".join((
            self.warc_prefix,
            hashlib.sha1(item_name.encode("utf-8")).hexdigest(),
            time.strftime("%Y%m%d-%H%M%S"),
        ))
        item["warc_file_base"] = base

        zdata, zdict_id, zproj = ZstdDict.get()
        if zdata and zdict_id and _HAS_ZSTD:
            ext = "zst"
            zpath = os.path.join(item_dir, "zstd_dict_%s.zstdict" % zdict_id)
            with open(zpath, "wb") as fh:
                fh.write(zdata)
            item["zstd_dict_path"] = zpath
            item["dict_id"] = str(zdict_id)
            item["dict_project"] = zproj or TRACKER_ID
            upload_name = "%s.%s.%s.warc.zst" % (base, item["dict_project"], zdict_id)
        else:
            ext = "gz"
            item["zstd_dict_path"] = None
            item["dict_id"] = None
            item["dict_project"] = TRACKER_ID
            upload_name = "%s.warc.gz" % base

        item["warc_ext"] = ext
        item["warc_path"] = os.path.join(item_dir, "%s.warc.%s" % (base, ext))
        item["upload_warc_name"] = upload_name
        item["upload_warc_path"] = os.path.join(item["data_dir"], upload_name)
        item["data_txt_path"] = os.path.join(item_dir, "%s_data.txt" % base)
        item["upload_data_txt_path"] = os.path.join(
            item["data_dir"], "%s_data.txt" % base)


def _result_summary(done_entry):
    rec = done_entry["record"]
    return {
        "name": done_entry["name"],
        "type": done_entry["type"],
        "status": rec["status"],
        "http_status": rec.get("http_status"),
        "title": rec.get("title"),
        "assets_fetched": rec.get("assets_fetched", 0),
        "assets_revisited": rec.get("assets_revisited", 0),
    }


def run_archive_item(item, log=print):
    t0 = time.time()
    warc_path = item.get("warc_path") or (
        "%(item_dir)s/%(warc_file_base)s.warc.%(warc_ext)s" % item
    )
    warc_ext = item.get("warc_ext") or ("zst" if warc_path.endswith(".zst") else "gz")
    compress = "zstd" if warc_ext == "zst" else "gzip"
    zdict = None
    zpath = item.get("zstd_dict_path")
    if zpath and os.path.exists(zpath):
        with open(zpath, "rb") as fh:
            zdict = fh.read()
    elif compress == "zstd" and ZstdDict.data:
        zdict = ZstdDict.data

    extra_fields = {
        "operator": OPERATOR,
        "http-header-user-agent": USER_AGENT,
        "x-wget-at-project-version": VERSION,
        "x-wget-at-project-name": TRACKER_ID,
        "x-wget-at-project-item-name":
            item["item_name"].replace("\0", " ")[:200],
        "x-wget-at-project-item-count": str(item["item_count"]),
        "archiver": SOFTWARE,
    }

    warc = WarcWriter(
        warc_path,
        compress=compress,
        zstd_dict=zdict,
        extra_fields=extra_fields,
    )

    done = []
    bad = []
    restricted = 0
    seen_assets = {}
    outlinks_path = "%(item_dir)s/%(warc_file_base)s_outlinks.txt" % item

    try:
        for sub in item["subitems"]:
            try:
                if sub["type"] == "wiki":
                    rec = atwikicore.archive_wiki(
                        sub["wiki_id"],
                        warc=warc,
                        delay=DELAY,
                        seen_assets=seen_assets,
                        log=log,
                    )
                else:
                    rec = atwikicore.archive_page(
                        sub["wiki_id"],
                        sub["page_id"],
                        warc=warc,
                        delay=DELAY,
                        seen_assets=seen_assets,
                        log=log,
                    )
            except Exception as exc:
                bad.append((sub["name"], "%s: %s" % (type(exc).__name__, exc)))
                log("  sub-item failed %s: %s" % (sub["name"], exc))
                continue

            if rec["status"] == "not_found":
                log("  %s: not found (archived)" % sub["name"])
                done.append({"name": sub["name"], "type": sub["type"], "record": rec})
                continue

            if rec["status"] in ("rate_limited", "failed"):
                bad.append((sub["name"], "%s (HTTP %s)" % (rec["status"], rec.get("http_status"))))
                log("  %s: %s (HTTP %s)" % (sub["name"], rec["status"], rec.get("http_status")))
                continue

            if rec["status"] == "restricted":
                restricted += 1

            ol = rec.get("outlinks") or []
            if ol:
                with open(outlinks_path, "a", encoding="utf-8") as ol_fh:
                    for u in ol:
                        ol_fh.write("%s\n" % u)

            done.append({"name": sub["name"], "type": sub["type"], "record": rec})
    finally:
        warc.close()

    bad_path = "%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item
    with open(bad_path, "w", encoding="utf-8") as fh:
        for name, _why in bad:
            fh.write("%s\n" % name)
    item["bad_items"] = [b[0] for b in bad]
    item["bad_item_reasons"] = dict(bad)

    if not done:
        if os.path.exists(warc_path):
            os.remove(warc_path)
        log("all %d sub-item(s) failed transiently; marked bad for tracker retry"
            % len(item["subitems"]))
        return item

    if URLS_BACKFEED_KEY and os.path.exists(outlinks_path):
        with open(outlinks_path, encoding="utf-8") as fh:
            all_outlinks = sorted({line.strip() for line in fh if line.strip()})
        if all_outlinks:
            submit_backfeed(all_outlinks, URLS_BACKFEED_KEY, log=log)

    manifest = {
        "item": item["item_name"],
        "pipeline_version": VERSION,
        "item_count": item["item_count"],
        "archived": len(done),
        "restricted": restricted,
        "failed": len(bad),
        "bad_items": item["bad_items"],
        "bad_item_reasons": item["bad_item_reasons"],
        "results": [_result_summary(d) for d in done],
    }
    data_path = item.get("data_txt_path") or (
        "%(item_dir)s/%(warc_file_base)s_data.txt" % item)
    with open(data_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)

    dt = time.time() - t0
    log("item complete: %d/%d archived (%d restricted), %d failed, %.1fs"
        % (len(done), item["item_count"], restricted, len(bad), dt))
    return item


class ArchiveItem(ExternalProcess):
    """Non-blocking download stage running in a child OS process."""

    def __init__(self):
        ExternalProcess.__init__(
            self,
            name="ArchiveItem",
            args=[sys.executable, os.path.join(HERE, "pipeline.py"), "--worker"],
            max_tries=1,
            accept_on_exit_code=[0],
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        )

    def stdin_data(self, item):
        payload = {
            "item_name": item["item_name"],
            "item_dir": item["item_dir"],
            "warc_file_base": item["warc_file_base"],
            "warc_ext": item.get("warc_ext", "gz"),
            "warc_path": item.get("warc_path"),
            "item_count": item["item_count"],
            "subitems": item["subitems"],
            "item_type": item.get("item_type"),
            "item_value": item.get("item_value"),
            "dict_id": item.get("dict_id"),
            "zstd_dict_path": item.get("zstd_dict_path"),
        }
        return json.dumps(payload).encode("utf-8")


class SetBadUrls(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "SetBadUrls")

    def process(self, item):
        bad_path = "%(item_dir)s/%(warc_file_base)s_bad-items.txt" % item
        if not os.path.exists(bad_path):
            return
        with open(bad_path, encoding="utf-8") as fh:
            bad = {line.strip() for line in fh if line.strip()}
        if not bad:
            return
        good = [p for p in item["item_name"].split("\0") if p and p not in bad]
        item["item_name"] = "\0".join(good)
        if not item["item_name"]:
            item.log_output("Item aborted (all sub-items failed transiently).\n")


class CheckIntegrity(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "CheckIntegrity")

    def process(self, item):
        if len(item["item_name"]) == 0:
            item.log_output("Skipping CheckIntegrity.\n")
            return
        warc_path = item.get("warc_path") or (
            "%(item_dir)s/%(warc_file_base)s.warc.%(warc_ext)s" % item
        )
        zdict = None
        zpath = item.get("zstd_dict_path")
        if zpath and os.path.exists(zpath):
            with open(zpath, "rb") as fh:
                zdict = fh.read()
        warcutil.verify_warc_integrity(warc_path, zstd_dict=zdict, log=item.log_output)


class MaybePrepareStatsForTracker(PrepareStatsForTracker):
    def process(self, item):
        if len(item["item_name"]) == 0:
            item["stats"] = {}
            return
        return super(MaybePrepareStatsForTracker, self).process(item)


class MaybeUploadWithTracker(UploadWithTracker):
    def enqueue(self, item):
        if len(item["item_name"]) == 0:
            item.log_output("Skipping UploadWithTracker.\n")
            return self.complete_item(item)
        return super(MaybeUploadWithTracker, self).enqueue(item)


class MaybeSendDoneToTracker(SendDoneToTracker):
    def enqueue(self, item):
        if len(item["item_name"]) == 0:
            return self.complete_item(item)
        return super(MaybeSendDoneToTracker, self).enqueue(item)


class MoveFiles(SimpleTask):
    def __init__(self):
        SimpleTask.__init__(self, "MoveFiles")

    def process(self, item):
        if len(item["item_name"]) == 0:
            shutil.rmtree("%(item_dir)s" % item, ignore_errors=True)
            return
        warc_path = item.get("warc_path") or (
            "%(item_dir)s/%(warc_file_base)s.warc.%(warc_ext)s" % item
        )
        upload_warc_path = item.get("upload_warc_path") or (
            "%(data_dir)s/%(warc_file_base)s.warc.gz" % item
        )
        if os.path.exists("%(item_dir)s/%(warc_file_base)s.warc" % item):
            raise Exception("WARC was not compressed -- check warcutil output")
        if not os.path.exists(warc_path) or not os.path.getsize(warc_path):
            raise Exception("WARC is empty -- nothing was captured")
        os.rename(warc_path, upload_warc_path)
        # The real ArchiveTeam convention (confirmed directly from
        # pastebin-grab/reddit-grab/egloos-grab/github-grab/recroom-grab's own
        # live source) uploads the WARC AND its `_data.txt` stats sidecar
        # together, as two files in one RsyncUpload. RsyncUpload (what this
        # project actually uses) has no single-file restriction; that limit
        # only applies to seesaw's unused CurlUpload fallback. Promote
        # `_data.txt` here too, before item_dir is removed, or the per-item
        # stats this records are lost instead of landing in the real upload.
        data_txt_path = item.get("data_txt_path") or (
            "%(item_dir)s/%(warc_file_base)s_data.txt" % item)
        upload_data_txt_path = item.get("upload_data_txt_path") or (
            "%(data_dir)s/%(warc_file_base)s_data.txt" % item)
        if os.path.exists(data_txt_path):
            os.rename(data_txt_path, upload_data_txt_path)
        shutil.rmtree("%(item_dir)s" % item)


def get_hash(filename):
    with open(filename, "rb") as in_file:
        return hashlib.sha1(in_file.read()).hexdigest()


CWD = HERE
PIPELINE_SHA1 = get_hash(os.path.join(CWD, "pipeline.py"))
CORE_SHA1 = get_hash(os.path.join(CWD, "atwikicore.py"))
WARCUTIL_SHA1 = get_hash(os.path.join(CWD, "warcutil.py"))


def stats_id_function(item):
    return {
        "pipeline_hash": PIPELINE_SHA1,
        "atwikicore_hash": CORE_SHA1,
        "warcutil_hash": WARCUTIL_SHA1,
        "python_version": sys.version,
    }


###########################################################################
if not _IS_WORKER:
    project = Project(
        title="atwiki (@WIKI)",
        project_html="""
        <img class="project-logo" alt="logo"
             src="https://w.atwiki.jp/favicon.ico" height="50px"/>
        <h2>w.atwiki.jp
            <span class="links">
                <a href="https://w.atwiki.jp/">Website</a> &middot;
                <a href="https://github.com/snavorious/atwiki-grab">GitHub</a>
            </span>
        </h2>
        <p>Archiving wikis and wiki pages from w.atwiki.jp (@WIKI).</p>
        """,
    )

    pipeline = Pipeline(
        CheckIP(),
        GetItemFromTracker("https://%s/%s/multi=%d/"
                           % (TRACKER_HOST, TRACKER_ID, MULTI_ITEM_SIZE),
                           downloader, VERSION),
        ResolveItem(),
        PrepareDirectories(warc_prefix="atwiki"),
        ArchiveItem(),
        SetBadUrls(),
        CheckIntegrity(),
        MaybePrepareStatsForTracker(
            defaults={"downloader": downloader, "version": VERSION},
            file_groups={
                "data": [
                    ItemInterpolation("%(warc_path)s")
                ]
            },
            id_function=stats_id_function,
        ),
        MoveFiles(),
        LimitConcurrent(
            NumberConfigValue(min=1, max=4, default="1",
                              name="shared:rsync_threads", title="Rsync threads",
                              description="The maximum number of concurrent uploads."),
            MaybeUploadWithTracker(
                "https://%s/%s" % (TRACKER_HOST, TRACKER_ID),
                downloader=downloader,
                version=VERSION,
                files=[
                    ItemInterpolation("%(upload_warc_path)s"),
                    ItemInterpolation("%(upload_data_txt_path)s")
                ],
                rsync_target_source_path=ItemInterpolation("%(data_dir)s/"),
                rsync_extra_args=[
                    "--recursive",
                    "--partial",
                    "--partial-dir", ".rsync-tmp",
                    "--min-size", "1",
                    "--no-compress",
                    "--compress-level", "0",
                ],
            ),
        ),
        MaybeSendDoneToTracker(
            tracker_url="https://%s/%s" % (TRACKER_HOST, TRACKER_ID),
            stats=ItemValue("stats"),
        ),
    )


def _worker_main():
    raw = sys.stdin.read()
    payload = json.loads(raw)
    run_archive_item(payload, log=lambda m: print(m, flush=True))
    return 0


if _IS_WORKER:
    sys.exit(_worker_main())
