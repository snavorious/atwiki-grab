# Submission notes: atwiki-grab

## 1. What this project is

Two repositories following the ArchiveTeam warrior/seeder split:

* [`atwiki-items`](https://github.com/snavorious/atwiki-items) (seeder): consumes `https://atwiki.jp/atwiki_sitemap_index.xml` (32 gzipped child sitemaps covering ~1.55M canonical `w.atwiki.jp` URLs), plus optional `/total_ranking` / `/rising_ranking` / `/<wiki>/list?pp=N` walks, emitting `wiki:<wiki_id>` and `page:<wiki_id>:<page_id>` items.
* `atwiki-grab` (this repo): consumes `wiki:<wiki_id>` and `page:<wiki_id>:<page_id>` items in batches (`MULTI_ITEM_SIZE = 20`) inside a non-blocking `ExternalProcess` worker (`pipeline.py --worker`) and archives pages, feeds, paginated page indexes, and `img.atwiki.jp` assets into WARC/1.0.

## 2. Live site behavior verified against `w.atwiki.jp`

* **Sitemap index**: `https://w.atwiki.jp/robots.txt` declares `sitemap: https://atwiki.jp/atwiki_sitemap_index.xml`, pointing at `sitemap.xml.gz` through `sitemap31.xml.gz`.
* **Editor/admin endpoints**: every page renders edit/history/backup chrome links (`/pedit/`, `/editx/`, `/editxx/`, `/backupx/`, `/diffx/`, `/attach_backup/`, `/child/`, `/chmod/`, `/chkind/`, `/copy`, `/upload`), many of which return HTTP 403 or are editor forms. `atwikicore.py` explicitly excludes these paths while preserving canonical `/pages/<id>.html`, `/list?pp=N`, `/rss10.xml`, `/taglist`, and `img.atwiki.jp/<wiki>/...` assets.
* **Host normalization & WARC deduplication**: `www<N>.atwiki.jp` mirrors and protocol-relative `//img.atwiki.jp/...` URLs are normalized to HTTPS (`w.atwiki.jp` / `img.atwiki.jp`), and repeated wiki stylesheets/icons within a batch emit WARC `revisit` records.
* **404 vs transient errors**: deleted/nonexistent pages return HTTP 404 (archived in WARC without poisoning the batch); HTTP 429 and 5xx retry with backoff and mark `_bad-items.txt` on exhaustion.
