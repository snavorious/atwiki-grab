# atwiki-grab

ArchiveTeam-style seesaw warrior project for [w.atwiki.jp](https://w.atwiki.jp/) (@WIKI).

## Item format

* `wiki:<wiki_id>` — archives the wiki root (`/<wiki_id>/`), RDF/RSS 1.0 feed (`/<wiki_id>/rss10.xml`), optional `/<wiki_id>/taglist`, paginated `/<wiki_id>/list` (`?pp=N`), and wiki-hosted CSS/icons/attachments on `img.atwiki.jp/<wiki_id>/...`.
* `page:<wiki_id>:<page_id>` — archives `/<wiki_id>/pages/<page_id>.html` and embedded wiki-hosted assets (deduplicated across sub-items in a batch via WARC `revisit` records).
* Full `https://w.atwiki.jp/<wiki_id>/` and `https://w.atwiki.jp/<wiki_id>/pages/<page_id>.html` URLs are also accepted by `ResolveItem`.

Seeder counterpart: [`atwiki-items`](https://github.com/snavorious/atwiki-items).

## Tests

```bash
python3 -m pytest -q tests/test_core.py
python3 tests/test_pipeline.py
```
