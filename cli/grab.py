# coding=utf-8
"""Grab command — manual testing for content extraction on a single URL.

Use ``grab-one`` to test downloading, parsing, and image extraction
against a single URL before running the full cloud ``crawl`` pipeline.
"""

import sys

import typer

from cli import app
from config import load_config
from news.crawler import Crawler, OutputStyle
from storage.files import LocalStorage
from utils import clean_url


@app.command()
def grab_one(
    url: str = typer.Argument(..., help="Web page URL to fetch and parse"),
    output_style: OutputStyle = typer.Option(
        ..., "--output-style", "-o",
        help="Storage target for the result [required]",
    ),
    with_content: bool = typer.Option(
        True, "--content", help="Download article body and save to storage"
    ),
    with_image: bool = typer.Option(
        False, "--images",
        help="Download article images (markdown/html: local images/xxx; "
             "postgresql: requires storage.resource S3)",
    ),
):
    """Fetch a single URL, parse content, optionally download images.

    Default: download article body → Markdown files (no images).
    ``--images``: also download images referenced in the article
    (markdown/html: local images/xxx; postgresql: requires storage.resource S3).
    ``--no-content``: fetch metadata only, skip body download.
    """
    config = load_config("config/config.yaml")
    if output_style == OutputStyle.POSTGRESQL and with_image:
        resource_cfg = config.get("storage", {}).get("resource", {})
        required = ("endpoint_url", "bucket_name",
                    "access_key_id", "secret_access_key")
        if not all(resource_cfg.get(k) for k in required):
            print(
                "抓取失败: output_style=postgresql 下载图片需要配置 "
                "storage.resource S3（RESOURCE_S3_ENDPOINT_URL / "
                "RESOURCE_S3_BUCKET_NAME / RESOURCE_S3_ACCESS_KEY_ID / "
                "RESOURCE_S3_SECRET_ACCESS_KEY）",
                file=sys.stderr,
            )
            raise typer.Exit(code=1)
    data_path = (
        config.get("storage", {}).get("local", {}).get("data_path", "output")
    )
    storage = LocalStorage(data_path)
    crawler = Crawler(config=config)
    try:
        if with_image and output_style in (OutputStyle.MARKDOWN,
                                           OutputStyle.HTML):
            crawler.fetch_with_local_images(
                url, output_style, with_content=with_content,
                image_storage=storage)
        else:
            crawler.fetch(url, output_style, with_content=with_content)
            if with_image:
                if output_style == OutputStyle.POSTGRESQL:
                    crawler.update_images(
                        article_urls=[clean_url(url)], force=True)
                else:
                    crawler.update_images(
                        article_urls=[clean_url(url)], force=True,
                        image_storage=storage)
    except Exception as e:
        print(f"抓取失败: {e}", file=sys.stderr)
        crawler.close()
        raise typer.Exit(code=1)
    crawler.close()
