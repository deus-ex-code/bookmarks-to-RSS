#!/usr/bin/env python3
import argparse
import html
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from typing import Iterable, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


class BookmarkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: Set[str] = set()

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            return
        attrs_dict = {k.lower(): v for k, v in attrs}
        href = attrs_dict.get("href")
        if href:
            self.urls.add(href.strip())


class LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: List[Tuple[str, Optional[str], Optional[str]]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "link":
            return
        attrs_dict = {k.lower(): v for k, v in attrs}
        rel = attrs_dict.get("rel")
        link_type = attrs_dict.get("type")
        href = attrs_dict.get("href")
        if href:
            self.links.append((href, rel, link_type))


def read_file_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def parse_bookmark_urls(bookmarks_html: str) -> List[str]:
    parser = BookmarkParser()
    parser.feed(bookmarks_html)
    return sorted(parser.urls)


def fetch_url(url: str, timeout: int, max_bytes: int = 256_000) -> Tuple[Optional[str], bytes]:
    req = Request(
        url,
        headers={
            "User-Agent": "bookmarks-to-rss/1.0 (+https://example.com)",
            "Accept": "text/html,application/xml,application/rss+xml,application/atom+xml;q=0.9,*/*;q=0.8",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        content_type = resp.headers.get("Content-Type")
        data = resp.read(max_bytes)
        return content_type, data


def is_feed_content(content_type: Optional[str], content_bytes: bytes) -> bool:
    if content_type:
        ct = content_type.lower()
        if "application/rss+xml" in ct or "application/atom+xml" in ct:
            return True
        if "application/xml" in ct or "text/xml" in ct:
            # fall through to content sniff
            pass
        if "text/html" in ct:
            return False
    snippet = content_bytes[:4096].lower()
    return b"<rss" in snippet or b"<feed" in snippet


def parse_html_links(html_bytes: bytes) -> List[Tuple[str, Optional[str], Optional[str]]]:
    parser = LinkParser()
    text = html_bytes.decode("utf-8", errors="replace")
    parser.feed(text)
    return parser.links


def extract_feed_title(feed_bytes: bytes) -> Optional[str]:
    # Simple best-effort parse. Avoids full XML parsing for speed/robustness.
    text = feed_bytes[:200_000].decode("utf-8", errors="replace")
    match = re.search(r"<title[^>]*>(.*?)</title>", text, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    title = html.unescape(match.group(1))
    title = re.sub(r"\s+", " ", title).strip()
    return title or None


def normalize_url(url: str) -> Optional[str]:
    url = url.strip()
    if not url:
        return None
    parsed = urlparse(url)
    if not parsed.scheme:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    return url


def normalize_host(value: str, strip_subdomains: bool = True) -> Optional[str]:
    raw = value.strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    if not host:
        return None
    for prefix in ("www.", "app.", "docs."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    if strip_subdomains:
        parts = host.split(".")
        if len(parts) > 2:
            host = ".".join(parts[-2:])
    return host or None


def simplify_to_homepage(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return url
    return f"{parsed.scheme}://{parsed.netloc}/"


def host_to_url(host: str) -> str:
    return f"https://{host}/"


def candidate_feed_urls(base_url: str) -> List[str]:
    return [
        urljoin(base_url, "feed"),
        urljoin(base_url, "rss"),
        urljoin(base_url, "atom.xml"),
    ]


def resolve_feed_links(base_url: str, links: Iterable[Tuple[str, Optional[str], Optional[str]]]) -> List[str]:
    feed_urls: List[str] = []
    for href, rel, link_type in links:
        rel_val = (rel or "").lower()
        type_val = (link_type or "").lower()
        if "alternate" not in rel_val:
            continue
        if "rss" not in type_val and "atom" not in type_val and "xml" not in type_val:
            continue
        feed_urls.append(urljoin(base_url, href))
    return feed_urls


def fetch_feed_info(url: str, timeout: int, verbose: bool) -> Optional[Tuple[str, Optional[str]]]:
    try:
        content_type, data = fetch_url(url, timeout=timeout)
    except Exception:
        if verbose:
            print(f"  - feed fetch failed: {url}", file=sys.stderr)
        return None
    if not is_feed_content(content_type, data):
        if verbose:
            print(f"  - not a feed: {url}", file=sys.stderr)
        return None
    title = extract_feed_title(data)
    return url, title


def find_feed_for_site(url: str, timeout: int, verbose: bool) -> Optional[Tuple[str, Optional[str]]]:
    try:
        content_type, data = fetch_url(url, timeout=timeout)
    except Exception:
        if verbose:
            print(f"[!] fetch failed: {url}", file=sys.stderr)
        return None

    if is_feed_content(content_type, data):
        title = extract_feed_title(data)
        if verbose:
            print(f"[+] feed detected at page URL: {url}", file=sys.stderr)
        return url, title

    links = parse_html_links(data)
    for feed_url in resolve_feed_links(url, links):
        if verbose:
            print(f"  - trying link rel=alternate: {feed_url}", file=sys.stderr)
        info = fetch_feed_info(feed_url, timeout=timeout, verbose=verbose)
        if info:
            return info

    for guess in candidate_feed_urls(url):
        if verbose:
            print(f"  - trying guess: {guess}", file=sys.stderr)
        info = fetch_feed_info(guess, timeout=timeout, verbose=verbose)
        if info:
            return info

    return None


def build_opml(items: List[Tuple[str, str, str]]) -> str:
    outlines = []
    for title, feed_url, site_url in items:
        outlines.append(
            f'    <outline text="{html.escape(title)}" type="rss" xmlUrl="{html.escape(feed_url)}" htmlUrl="{html.escape(site_url)}" />'
        )
    outlines_text = "\n".join(outlines)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<opml version="1.0">\n'
        "  <head>\n"
        "    <title>Bookmarks RSS</title>\n"
        "  </head>\n"
        "  <body>\n"
        f"{outlines_text}\n"
        "  </body>\n"
        "</opml>\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract RSS feeds from Chrome bookmarks.html and export OPML.")
    parser.add_argument("--bookmarks", help="Path to Chrome bookmarks.html")
    parser.add_argument("--domains-file", help="Path to URL/domain list (one per line)")
    parser.add_argument("--out", help="Output OPML path")
    parser.add_argument("--timeout", type=int, default=8, help="HTTP timeout in seconds")
    parser.add_argument("--max", type=int, default=0, help="Max bookmarks to process (0 = all)")
    parser.add_argument("--sleep", type=float, default=0.0, help="Sleep between requests in seconds")
    parser.add_argument("--verbose", action="store_true", help="Print per-URL status")
    parser.add_argument("--workers", type=int, default=1, help="Concurrent workers (default: 1)")
    parser.add_argument(
        "--homepage",
        action="store_true",
        help="Simplify URLs to homepage before searching for feeds",
    )
    parser.add_argument(
        "--strip-subdomains",
        action="store_true",
        help="Strip subdomains (keeps last two labels)",
    )
    parser.add_argument("--list-only", action="store_true", help="Only output URL list and exit")
    parser.add_argument("--list-out", help="Output URL list path (one URL per line)")
    parser.add_argument("--clean-domains-out", help="Output cleaned domains path")
    args = parser.parse_args()

    if not args.bookmarks and not args.domains_file:
        print("Provide --bookmarks or --domains-file.", file=sys.stderr)
        return 2

    if args.domains_file:
        raw_lines = read_file_text(args.domains_file).splitlines()
        cleaned_hosts = [
            host
            for host in (
                normalize_host(line, strip_subdomains=args.strip_subdomains) for line in raw_lines
            )
            if host
        ]
        if args.clean_domains_out:
            with open(args.clean_domains_out, "w", encoding="utf-8") as f:
                f.write("\n".join(sorted(set(cleaned_hosts))) + "\n")
            print(f"Wrote cleaned domains: {args.clean_domains_out}", file=sys.stderr)
        urls = [host_to_url(host) for host in cleaned_hosts]
    else:
        bookmarks_html = read_file_text(args.bookmarks)
        raw_urls = [u for u in (normalize_url(u) for u in parse_bookmark_urls(bookmarks_html)) if u]
        cleaned_hosts = [
            host
            for host in (
                normalize_host(url, strip_subdomains=args.strip_subdomains) for url in raw_urls
            )
            if host
        ]
        if args.clean_domains_out:
            with open(args.clean_domains_out, "w", encoding="utf-8") as f:
                f.write("\n".join(sorted(set(cleaned_hosts))) + "\n")
            print(f"Wrote cleaned domains: {args.clean_domains_out}", file=sys.stderr)
        urls = raw_urls
    if args.max > 0:
        urls = urls[: args.max]

    if not urls:
        print("No valid URLs found in bookmarks file.", file=sys.stderr)
        return 1

    if args.homepage:
        urls = [simplify_to_homepage(u) for u in urls]
        urls = sorted(set(urls))

    print(f"Input URLs: {len(urls)}", file=sys.stderr)
    print(
        "Pipeline: input -> clean domains -> optional homepage -> feed discovery",
        file=sys.stderr,
    )
    print(
        f"Timeout: {args.timeout}s | Sleep: {args.sleep}s | Max: {args.max or 'all'} | Workers: {args.workers}",
        file=sys.stderr,
    )

    if args.list_out:
        with open(args.list_out, "w", encoding="utf-8") as f:
            f.write("\n".join(urls) + "\n")
        print(f"Wrote URL list: {args.list_out}", file=sys.stderr)
        if args.list_only:
            return 0

    if args.list_only:
        print("\n".join(urls))
        return 0

    if not args.out:
        print("Missing --out for OPML output.", file=sys.stderr)
        return 2

    feed_items: List[Tuple[str, str, str]] = []
    seen_feeds: Set[str] = set()

    def process_target(target_url: str) -> Tuple[str, Optional[str], Optional[str]]:
        if args.verbose:
            print(f"[?] {target_url}", file=sys.stderr)
        info = find_feed_for_site(target_url, timeout=args.timeout, verbose=args.verbose)
        if args.sleep > 0:
            time.sleep(args.sleep)
        if not info:
            return target_url, None, None
        feed_url, title = info
        return target_url, feed_url, title

    if args.workers <= 1:
        for idx, url in enumerate(urls, start=1):
            if args.verbose:
                print(f"[{idx}/{len(urls)}] {url}", file=sys.stderr)
            target_url, feed_url, title = process_target(url)
            if feed_url:
                if feed_url not in seen_feeds:
                    parsed = urlparse(target_url)
                    default_title = parsed.netloc or target_url
                    feed_items.append((title or default_title, feed_url, target_url))
                    seen_feeds.add(feed_url)
                    if args.verbose:
                        print(f"[+] feed: {feed_url}", file=sys.stderr)
                else:
                    if args.verbose:
                        print(f"[=] duplicate feed skipped: {feed_url}", file=sys.stderr)
            else:
                if args.verbose:
                    print("[-] no feed found", file=sys.stderr)
    else:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {executor.submit(process_target, url): url for url in urls}
            done = 0
            for future in as_completed(futures):
                done += 1
                target_url, feed_url, title = future.result()
                if feed_url:
                    if feed_url not in seen_feeds:
                        parsed = urlparse(target_url)
                        default_title = parsed.netloc or target_url
                        feed_items.append((title or default_title, feed_url, target_url))
                        seen_feeds.add(feed_url)
                        if args.verbose:
                            print(f"[+] feed: {feed_url}", file=sys.stderr)
                    else:
                        if args.verbose:
                            print(f"[=] duplicate feed skipped: {feed_url}", file=sys.stderr)
                else:
                    if args.verbose:
                        print("[-] no feed found", file=sys.stderr)
                print(f"Processed {done}/{len(urls)}", file=sys.stderr)

    opml = build_opml(feed_items)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(opml)

    print(f"Found feeds: {len(feed_items)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
