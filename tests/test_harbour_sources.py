from urllib.parse import parse_qs, urlsplit

from src.crawler import crawl_source
from src.quality_gate import check_relevance
from src.sources import SOURCES


def test_harbour_sources_cover_insurer_product_and_broker_articles():
    sources = {source["id"]: source for source in SOURCES}

    insurer = sources["gnews_cn_harbour_life"]
    query = parse_qs(urlsplit(insurer["url"]).query)
    assert query["q"] == ['"海港人寿" when:30d']
    assert query["ceid"] == ["CN:zh-Hans"]

    products = sources["xiaoyusan_products"]
    assert products["url"] == "https://www.xiaoyusan.com/bxzs"
    assert products["url_must_contain"] == "/insurance/detail"

    articles = sources["xiaoyusan_articles"]
    assert articles["url"] == "https://www.xiaoyusan.com/bxzs"
    assert articles["url_must_contain"] == "/shk/wkpage/bxzs/"
    assert articles["title_selector"] == ".article_title"
    assert articles["date_selector"] == ".article_date"

    assert "xiaoyusan_super_mario_18_backfill" not in sources


def test_broker_launch_is_relevant_without_an_ai_summary():
    assert check_relevance({
        "source_id": "xiaoyusan_articles",
        "title": "超级玛丽18号11月30日上线！成人重疾险测评",
        "snippet": "",
        "summary_zh": "",
    })


def test_broker_listing_extracts_article_title_and_original_date(monkeypatch):
    configured = next(s for s in SOURCES if s["id"] == "xiaoyusan_articles")
    source = {**configured, "url": "https://www.xiaoyusan.com/bxzs?page=246"}
    html = """<a class="article_li" href="/shk/wkpage/bxzs/300017627?type=11">
      <div class="article_title">超级玛丽18号11月30日上线！<p class="article_date">2026.11.27</p></div>
      <div class="article_txt">Old summary text must not enter the title.</div>
    </a>"""

    class Response:
        content = html.encode()
        apparent_encoding = "utf-8"

        def raise_for_status(self):
            pass

    monkeypatch.setattr("src.crawler.requests.get", lambda *args, **kwargs: Response())
    results = crawl_source(source)

    assert len(results) == 1
    assert results[0].title == "超级玛丽18号11月30日上线！"
    assert results[0].published == "2026-11-27"
    assert results[0].url == "https://www.xiaoyusan.com/shk/wkpage/bxzs/300017627?type=11"
