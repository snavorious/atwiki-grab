"""atwikicore.py - archives w.atwiki.jp (@WIKI) wikis and wiki pages into WARCs.

Verified live against w.atwiki.jp / atwiki.jp:
  GET https://w.atwiki.jp/<wiki>/
      Wiki front page (200 HTML, or 404 when nonexistent).
  GET https://w.atwiki.jp/<wiki>/pages/<page_id>.html
      Individual wiki page (200 HTML, or 404 when deleted/missing).
  GET https://w.atwiki.jp/<wiki>/list  and  /list?pp=<N>
      Paginated page index for the wiki (<ul class="atwiki_pagination">
      links to the last page `?pp=<N>`).
  GET https://w.atwiki.jp/<wiki>/rss10.xml
      RDF/RSS 1.0 recent-changes feed.
  GET https://w.atwiki.jp/<wiki>/taglist
      Tag index when tags exist (404 when a wiki has no tags).
  GET https://img.atwiki.jp/<wiki>/(attach|pub|css|icon)/...
      Wiki-hosted attachments, images, icons, and custom stylesheets.

Editor/admin/search/history endpoints (pedit, editx, editxx, backupx, diffx,
attach_backup, child, chmod, chkind, copy, copy2, upload, search, tagsearch,
random_page, login.atwiki.jp) are excluded from asset/page harvesting so
pages do not trigger useless 403/404 bursts.
"""
import html
import ipaddress
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

import warcutil

BASE = "https://w.atwiki.jp"
IMG_BASE = "https://img.atwiki.jp"
UA = ("Mozilla/5.0 (compatible; atwiki-grab/1.0; "
      "+https://github.com/snavorious/atwiki-grab)")

WIKI_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PAGE_ID_RE = re.compile(r"^(?:top|\d+)$")

TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
PAGE_LINK_RE = re.compile(
    r'(?:https?:)?//(?:w|www\d+)\.atwiki\.jp/([A-Za-z0-9_-]+)/pages/(\d+)\.html',
    re.I,
)
REL_PAGE_LINK_RE = re.compile(
    r'(?:href=["\'])(/[A-Za-z0-9_-]+/pages/(\d+)\.html)',
    re.I,
)
PAGINATION_PP_RE = re.compile(r'\?pp=(\d+)')
ATTR_URL_RE = re.compile(r'(?:src|href)=["\']([^"\']+)["\']', re.I)
OUTLINK_RE = re.compile(r'https?://[^\s<>"\')\]]+')

_SKIP_PATH_SEGMENTS = (
    "/pedit/", "/editx/", "/editxx/", "/backupx/", "/diffx/",
    "/attach_backup/", "/child/", "/chmod/", "/chkind/", "/renamex/",
    "/copy", "/copy2/", "/upload", "/areaedit/", "/preview",
    "/page_operate_history/", "/search", "/tagsearch", "/random_page",
)


def _is_reserved_ip(ip_str):
    try:
        addr = ipaddress.ip_address(ip_str)
        return (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved or addr.is_unspecified)
    except ValueError:
        return True


def _resolve_public_ip(host):
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    ips = [info[4][0] for info in infos]
    if not ips:
        raise ValueError("DNS returned no addresses for %r" % host)
    for ip in ips:
        if _is_reserved_ip(ip):
            raise ValueError("refusing reserved/private IP %s for %r" % (ip, host))
    return ips[0]


def _check_public_url(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("disallowed URL scheme: %r" % url)
    host = parsed.hostname
    if not host:
        raise ValueError("missing host in URL: %r" % url)
    return _resolve_public_ip(host)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        _check_public_url(abs_url)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def normalize_url(raw_url, base_url=BASE):
    if not raw_url:
        return None
    u = html.unescape(raw_url.strip())
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = urllib.parse.urljoin(base_url, u)
    elif not u.startswith(("http://", "https://")):
        return None
    parsed = urllib.parse.urlsplit(u)
    host = (parsed.hostname or "").lower()
    if re.match(r"^www\d+\.atwiki\.jp$", host):
        netloc = "w.atwiki.jp"
        if parsed.port:
            netloc = "%s:%d" % (netloc, parsed.port)
        parsed = parsed._replace(netloc=netloc)
    return urllib.parse.urlunsplit(parsed._replace(fragment=""))


def _build_request_head(url):
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path or "/"
    if parsed.query:
        path = "%s?%s" % (path, parsed.query)
    req_line = "GET %s HTTP/1.1" % path
    req_headers = [
        ("Host", parsed.netloc),
        ("User-Agent", UA),
        ("Accept", "*/*"),
        ("Accept-Language", "ja,en;q=0.8"),
        ("Accept-Encoding", "identity"),
        ("Connection", "close"),
    ]
    return req_line, req_headers


def _raw_http_head(status, reason, headers_dict):
    lines = ["HTTP/1.1 %d %s" % (status, reason or "OK")]
    for k, v in headers_dict.items():
        lines.append("%s: %s" % (k, v))
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8", "replace")


def http_get(url, warc=None, log=print, retries=3, timeout=30, record_warc=True):
    """Fetch `url` with SSRF protection, 429/5xx retries, and WARC/1.0 recording.

    Returns (status, final_url, headers_dict, body_bytes).
    """
    ip = _check_public_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req_line, req_headers = _build_request_head(url)

    last_exc = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept-Language": "ja,en;q=0.8",
            "Accept-Encoding": "identity",
        })
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = resp.status
                final_url = resp.geturl()
                hdrs = dict(resp.headers.items())
                body = resp.read()
                reason = getattr(resp, "reason", "OK")
        except urllib.error.HTTPError as err:
            status = err.code
            final_url = err.geturl() or url
            hdrs = dict(err.headers.items()) if err.headers else {}
            body = err.read() if err.fp else b""
            reason = getattr(err, "reason", "Error")
            if status == 429 or 500 <= status < 600:
                retry_after = hdrs.get("Retry-After")
                wait = 2.0 * (attempt + 1)
                if retry_after and retry_after.isdigit():
                    wait = min(60.0, max(1.0, float(retry_after)))
                if attempt < retries - 1:
                    log("  HTTP %d for %s; sleeping %.1fs before retry"
                        % (status, url, wait))
                    time.sleep(wait)
                    continue
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            last_exc = exc
            if isinstance(exc, ValueError) and "refusing reserved" in str(exc):
                raise
            if attempt < retries - 1:
                wait = 2.0 * (attempt + 1)
                log("  fetch error %s for %s; sleeping %.1fs before retry"
                    % (exc, url, wait))
                time.sleep(wait)
                continue
            raise

        if warc is not None and record_warc:
            ctype = hdrs.get("Content-Type", "application/octet-stream")
            http_head = _raw_http_head(status, reason, hdrs)
            rec_ip = ip
            if final_url != url:
                try:
                    rec_ip = _check_public_url(final_url)
                except Exception:
                    pass
            warc.write_record(
                "response",
                final_url,
                body,
                ctype,
                http_head=http_head,
                request_line=req_line,
                request_headers=req_headers,
                ip=rec_ip,
            )
        return status, final_url, hdrs, body

    if last_exc:
        raise last_exc
    raise RuntimeError("unreachable")


def extract_title(html_text):
    m = TITLE_RE.search(html_text)
    if not m:
        return None
    return html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()


def detect_access_state(status, html_text, final_url):
    if status in (404, 410):
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "failed"
    parsed = urllib.parse.urlsplit(final_url or "")
    if (parsed.hostname or "").lower() == "login.atwiki.jp":
        return "restricted"
    if status in (401, 403):
        return "restricted"
    lowered = html_text.lower()
    if ("閲覧するにはパスワード" in html_text
            or "このページを表示するにはログイン" in html_text
            or "非公開wiki" in lowered):
        return "restricted"
    return "archived"


def extract_wiki_assets(html_text, wiki_id, base_url=BASE):
    """Return deduplicated wiki-hosted CSS/icon/attach/pub asset URLs."""
    assets = []
    seen = set()
    for raw in ATTR_URL_RE.findall(html_text):
        u = normalize_url(raw, base_url=base_url)
        if not u:
            continue
        parsed = urllib.parse.urlsplit(u)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if any(seg in path for seg in _SKIP_PATH_SEGMENTS):
            continue
        is_img_asset = (
            host == "img.atwiki.jp"
            and path.startswith("/%s/" % wiki_id)
        )
        is_wiki_pub_or_attach = (
            host == "w.atwiki.jp"
            and (
                path.startswith("/%s/pub/" % wiki_id)
                or path.startswith("/%s/attach/" % wiki_id)
                or path.startswith("/common/_skin/")
            )
        )
        if is_img_asset or is_wiki_pub_or_attach:
            if u not in seen:
                seen.add(u)
                assets.append(u)
    return assets


def extract_page_ids(html_text, wiki_id):
    """Return sorted distinct numeric page IDs belonging to `wiki_id`."""
    found = set()
    for w, pid in PAGE_LINK_RE.findall(html_text):
        if w == wiki_id:
            found.add(pid)
    prefix = "/%s/pages/" % wiki_id
    for href, pid in REL_PAGE_LINK_RE.findall(html_text):
        if href.startswith(prefix):
            found.add(pid)
    return sorted(found, key=int)


def extract_last_list_page(html_text):
    nums = [int(n) for n in PAGINATION_PP_RE.findall(html_text)]
    return max(nums) if nums else 1


def extract_outlinks(html_text, wiki_id):
    """Return external outlinks (excluding atwiki admin/chrome domains)."""
    links = set()
    for raw in OUTLINK_RE.findall(html_text):
        u = raw.rstrip(".,;:!?\"'")
        parsed = urllib.parse.urlsplit(u)
        host = (parsed.hostname or "").lower()
        if not host:
            continue
        if host.endswith("atwiki.jp"):
            # Only keep other wikis' canonical pages as internal outlinks if desired
            if host == "w.atwiki.jp" and not any(seg in (parsed.path or "") for seg in _SKIP_PATH_SEGMENTS):
                m = re.match(r"^/([A-Za-z0-9_-]+)/(?:pages/\d+\.html)?$", parsed.path or "")
                if m and m.group(1) != wiki_id:
                    links.add("https://w.atwiki.jp%s" % parsed.path)
            continue
        links.add(u)
    return sorted(links)


def _archive_assets(asset_urls, warc, seen_assets, log):
    fetched = 0
    revisited = 0
    for u in asset_urls:
        if seen_assets is not None and u in seen_assets:
            if warc is not None:
                prev_digest, prev_date = seen_assets[u]
                warc.write_revisit(u, u, prev_date, prev_digest)
                revisited += 1
            continue
        try:
            st, _final_u, _hdrs, data = http_get(u, warc=warc, log=log)
            fetched += 1
            if seen_assets is not None and st == 200 and warc is not None:
                seen_assets[u] = (warcutil.sha1_digest(data), warcutil._warc_date())
        except Exception as exc:
            log("  asset fetch skipped %s: %s" % (u, exc))
    return fetched, revisited


def archive_page(wiki_id, page_id, out_dir=None, warc=None, delay=0.5,
                 seen_assets=None, log=print):
    """Archive one w.atwiki.jp wiki page (`<page_id>.html` or `top`) + its assets."""
    if not WIKI_ID_RE.match(wiki_id) or not PAGE_ID_RE.match(str(page_id)):
        raise ValueError("invalid wiki_id/page_id: %r / %r" % (wiki_id, page_id))

    if str(page_id) == "top":
        url = "%s/%s/" % (BASE, wiki_id)
    else:
        url = "%s/%s/pages/%s.html" % (BASE, wiki_id, page_id)

    st, final_url, _hdrs, body = http_get(url, warc=warc, log=log)
    text = body.decode("utf-8", "replace")
    state = detect_access_state(st, text, final_url)
    title = extract_title(text)

    if state in ("not_found", "rate_limited", "failed", "restricted"):
        return {
            "id": "%s:%s" % (wiki_id, page_id),
            "wiki_id": wiki_id,
            "page_id": str(page_id),
            "url": url,
            "status": state,
            "http_status": st,
            "title": title,
            "bytes": len(body),
            "assets_fetched": 0,
            "assets_revisited": 0,
            "page_links": [],
            "outlinks": [],
        }

    assets = extract_wiki_assets(text, wiki_id, base_url=url)
    fetched, revisited = _archive_assets(assets, warc, seen_assets, log)
    page_ids = extract_page_ids(text, wiki_id)
    outlinks = extract_outlinks(text, wiki_id)

    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        fname = "%s_%s.html" % (wiki_id, page_id)
        with open(os.path.join(out_dir, fname), "wb") as fh:
            fh.write(body)

    if delay:
        time.sleep(delay)

    return {
        "id": "%s:%s" % (wiki_id, page_id),
        "wiki_id": wiki_id,
        "page_id": str(page_id),
        "url": final_url,
        "status": "archived",
        "http_status": st,
        "title": title,
        "bytes": len(body),
        "assets_fetched": fetched,
        "assets_revisited": revisited,
        "page_links": ["%s/%s/pages/%s.html" % (BASE, wiki_id, pid) for pid in page_ids],
        "outlinks": outlinks,
    }


def archive_wiki(wiki_id, out_dir=None, warc=None, delay=0.5,
                 max_list_pages=100, seen_assets=None, log=print):
    """Archive a wiki's root `/`, `/rss10.xml`, `/taglist`, and paginated `/list`."""
    if not WIKI_ID_RE.match(wiki_id):
        raise ValueError("invalid wiki_id: %r" % wiki_id)

    root_url = "%s/%s/" % (BASE, wiki_id)
    st, final_url, _hdrs, body = http_get(root_url, warc=warc, log=log)
    text = body.decode("utf-8", "replace")
    state = detect_access_state(st, text, final_url)
    title = extract_title(text)

    if state in ("not_found", "rate_limited", "failed", "restricted"):
        return {
            "id": wiki_id,
            "wiki_id": wiki_id,
            "url": root_url,
            "status": state,
            "http_status": st,
            "title": title,
            "list_pages": 0,
            "discovered_pages": [],
            "assets_fetched": 0,
            "assets_revisited": 0,
            "outlinks": [],
        }

    assets = extract_wiki_assets(text, wiki_id, base_url=root_url)
    fetched, revisited = _archive_assets(assets, warc, seen_assets, log)
    discovered = set(extract_page_ids(text, wiki_id))
    outlinks = set(extract_outlinks(text, wiki_id))

    # Fetch RSS 1.0 feed & optional taglist
    for suffix in ("rss10.xml", "taglist"):
        u = "%s/%s/%s" % (BASE, wiki_id, suffix)
        try:
            http_get(u, warc=warc, log=log)
        except Exception as exc:
            log("  optional %s skipped for %s: %s" % (suffix, wiki_id, exc))

    # Walk /list and ?pp=2..last_page
    list_pages_fetched = 0
    list_url = "%s/%s/list" % (BASE, wiki_id)
    try:
        lst_st, _fu, _lh, lst_body = http_get(list_url, warc=warc, log=log)
        if lst_st == 200:
            list_pages_fetched += 1
            lst_text = lst_body.decode("utf-8", "replace")
            discovered.update(extract_page_ids(lst_text, wiki_id))
            last_pp = min(extract_last_list_page(lst_text), max_list_pages)
            for pp in range(2, last_pp + 1):
                if delay:
                    time.sleep(delay)
                pp_url = "%s?pp=%d" % (list_url, pp)
                pst, _pfu, _plh, pbody = http_get(pp_url, warc=warc, log=log)
                if pst != 200:
                    break
                list_pages_fetched += 1
                discovered.update(extract_page_ids(pbody.decode("utf-8", "replace"), wiki_id))
    except Exception as exc:
        log("  /list walk stopped for %s: %s" % (wiki_id, exc))

    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, "%s_top.html" % wiki_id), "wb") as fh:
            fh.write(body)

    if delay:
        time.sleep(delay)

    sorted_pages = sorted(discovered, key=int)
    discovered_urls = ["%s/%s/pages/%s.html" % (BASE, wiki_id, pid) for pid in sorted_pages]

    return {
        "id": wiki_id,
        "wiki_id": wiki_id,
        "url": final_url,
        "status": "archived",
        "http_status": st,
        "title": title,
        "list_pages": list_pages_fetched,
        "discovered_pages": discovered_urls,
        "assets_fetched": fetched,
        "assets_revisited": revisited,
        "outlinks": sorted(set(outlinks) | set(discovered_urls)),
    }
