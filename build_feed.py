#!/usr/bin/env python3
"""抓取杭州本地媒体新闻，合并生成 RSS 2.0。

可抓：杭州网（hznews 杭州新闻 + ori 原创频道）、杭州日报数字报。
抓不到（2026-12-31 实测）：潮新闻、杭州在线（浙江在线）被阿里云 WAF
返回 405 拦截（海外机房 IP）；钱江晚报站点连接失败。脚本每轮仍会
各试一次首页，通了就走通用链接解析，失败只记录不中断。
"""
import html
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
CST = timezone(timedelta(hours=8))
OUT = Path(__file__).resolve().parent / "hangzhou-news.xml"
MAX_ITEMS = 120


def fetch(url, timeout=20):
    """返回 (http_code, text)；失败 code=0。"""
    try:
        r = subprocess.run(
            ["curl", "-sL", "--max-time", str(timeout), "-A", UA,
             "-w", "\n%{http_code}", url],
            capture_output=True, timeout=timeout + 10)
        out = r.stdout.decode("utf-8", "ignore")
        body, _, code = out.rpartition("\n")
        return int(code or 0), body
    except Exception:
        return 0, ""


def clean_title(raw):
    t = html.unescape(re.sub(r"<[^>]+>", "", raw or ""))
    return re.sub(r"\s+", " ", t).strip()


# ---------- 杭州网 ----------
def scrape_hangzhouwang():
    items = {}
    pages = ["https://hznews.hangzhou.com.cn/",
             "https://ori.hangzhou.com.cn/"]
    pat = re.compile(
        r'<a[^>]+href="(https?://[^"]*?/content/(\d{4}-\d{2})/(\d{2})'
        r'/content_(\d+)\.s?html?)"[^>]*>(.*?)</a>', re.S)
    for page in pages:
        code, body = fetch(page)
        if code != 200:
            print(f"[杭州网] {page} -> {code}", file=sys.stderr)
            continue
        for m in pat.finditer(body):
            url, ym, day, cid, inner = m.groups()
            title = clean_title(inner)
            if len(title) < 6 or url in items:
                continue
            date = datetime.strptime(f"{ym}-{day}", "%Y-%m-%d").replace(
                tzinfo=CST)
            items[url] = {"title": title, "link": url, "source": "杭州网",
                          "date": date, "cid": int(cid)}
    # 只保留最近 3 天，按 content id 取最新 60 条，再逐篇补精确发布时间
    cutoff = datetime.now(CST) - timedelta(days=3)
    items = [i for i in items.values() if i["date"] >= cutoff]
    items.sort(key=lambda i: i["cid"], reverse=True)
    items = items[:60]

    def fill_time(item):
        code, body = fetch(item["link"], timeout=15)
        if code == 200:
            m = re.search(r"发布时间[:：]\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})",
                          body)
            if m:
                item["date"] = datetime.strptime(
                    m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=CST)
            # 封面图：正文第一张图（/content/ 路径下，排除模板图/logo）
            for im in re.finditer(
                    r'<img[^>]+src="(https?://[^"]+?\.(?:jpe?g|png|gif|webp)'
                    r'(?:\?[^"]*)?)"', body, re.I):
                u = im.group(1)
                # 只认与文章同域名的正文图，排除 pic.* 侧栏推荐图
                host = item["link"].split("/")[2]
                if ("/content/" in u and "templateRes" not in u
                        and u.split("/")[2] == host):
                    item["image"] = u
                    break
        return item

    with ThreadPoolExecutor(max_workers=8) as ex:
        items = list(ex.map(fill_time, items))
    print(f"[杭州网] {len(items)} 条", file=sys.stderr)
    return items


# ---------- 杭州日报数字报 ----------
def scrape_hangzhou_daily():
    items = []
    for delta in (0, 1):  # 今天没有就退昨天（凌晨出报前）
        day = datetime.now(CST) - timedelta(days=delta)
        base = (f"https://hzdaily.hangzhou.com.cn/hzrb/"
                f"{day:%Y/%m/%d}")
        code, body = fetch(f"{base}/page_list_{day:%Y%m%d}.html")
        if code != 200:
            continue
        pages = sorted(set(re.findall(
            r'href="page_detail_\d+_\d{8}(A\d+)\.html"', body)))
        if not pages:
            continue
        issue_date = day.replace(hour=6, minute=0, second=0, microsecond=0)
        for idx, page_no in enumerate(pages, 1):
            list_url = (f"{base}/article_list_1_"
                        f"{day:%Y%m%d}{page_no}.html")
            code, body = fetch(list_url)
            if code != 200:
                continue
            for m in re.finditer(
                    r'href="(article_detail_[^"]+\.html)"[^>]*>(.*?)</a>',
                    body, re.S):
                title = clean_title(m.group(2))
                if len(title) < 4:
                    continue
                items.append({
                    "title": title,
                    "link": f"{base}/{m.group(1)}",
                    "source": f"杭州日报·{page_no}版",
                    # 同日多版按版面顺序微调时间，保证排序稳定
                    "date": issue_date - timedelta(minutes=idx),
                    "cid": 0,
                })
        if items:
            break
    print(f"[杭州日报] {len(items)} 条", file=sys.stderr)
    return items


# ---------- 被 WAF 拦 / 连不上的三家：每轮试一次，通了走通用解析 ----------
def scrape_blocked(name, url):
    code, body = fetch(url, timeout=15)
    if code != 200:
        print(f"[{name}] 抓不到，HTTP {code}（{url}）", file=sys.stderr)
        return []
    items = {}
    pat = re.compile(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', re.S)
    for m in pat.finditer(body):
        title = clean_title(m.group(2))
        if len(title) >= 10 and m.group(1) not in items:
            items[m.group(1)] = {"title": title, "link": m.group(1),
                                 "source": name,
                                 "date": datetime.now(CST), "cid": 0}
    print(f"[{name}] 通了，通用解析 {len(items)} 条", file=sys.stderr)
    return list(items.values())[:40]


def main():
    all_items = []
    all_items += scrape_hangzhouwang()
    all_items += scrape_hangzhou_daily()
    all_items += scrape_blocked("潮新闻", "https://tidenews.com.cn/")
    all_items += scrape_blocked("杭州在线", "https://hangzhou.zjol.com.cn/")
    all_items += scrape_blocked("钱江晚报", "https://www.qjwb.com.cn/")

    # 去重（同链接 / 同标题），按时间倒序
    seen_links, seen_titles, deduped = set(), set(), []
    for i in sorted(all_items, key=lambda x: x["date"], reverse=True):
        if i["link"] in seen_links or i["title"] in seen_titles:
            continue
        seen_links.add(i["link"])
        seen_titles.add(i["title"])
        deduped.append(i)
    deduped = deduped[:MAX_ITEMS]

    # 杭州网图片有防盗链（无 Referer 403），下载到仓库 images/ 再引用，
    # 否则阅读器里图裂。旧图每轮清理，只留本轮用到的。
    import hashlib
    img_dir = OUT.parent / "images"
    img_dir.mkdir(exist_ok=True)
    keep = set()
    for i in deduped:
        src = i.get("image")
        if not src:
            continue
        ext = src.rsplit(".", 1)[-1].split("?")[0].lower()
        name = hashlib.md5(src.encode()).hexdigest()[:16] + "." + ext
        dest = img_dir / name
        if not dest.exists():
            subprocess.run(
                ["curl", "-sL", "--max-time", "20", "-A", UA,
                 "-e", i["link"], "-o", str(dest), src],
                capture_output=True, timeout=30)
        if dest.exists() and dest.stat().st_size > 2000:
            keep.add(name)
            i["image"] = ("https://raw.githubusercontent.com/"
                          "yongzhai0708-max/hangzhou-rss/main/images/"
                          + name)
        else:
            dest.unlink(missing_ok=True)
            i.pop("image", None)
    for f in img_dir.iterdir():
        if f.name not in keep:
            f.unlink()

    now = datetime.now(CST)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">',
        "<channel>",
        "<title>杭州本地新闻（杭州网+杭州日报）</title>",
        "<link>https://www.hangzhou.com.cn/</link>",
        "<description>杭州网、杭州日报数字报合并订阅；潮新闻、杭州在线、"
        "钱江晚报暂被站点反爬拦截，未能抓取。</description>",
        "<language>zh-cn</language>",
        f"<lastBuildDate>{format_datetime(now)}</lastBuildDate>",
    ]
    for i in deduped:
        lines += [
            "<item>",
            f"<title>[{escape(i['source'])}] {escape(i['title'])}</title>",
            f"<link>{escape(i['link'])}</link>",
            f'<guid isPermaLink="true">{escape(i["link"])}</guid>',
            f"<pubDate>{format_datetime(i['date'])}</pubDate>",
            f"<source>{escape(i['source'])}</source>",
        ]
        img = i.get("image")
        if img:
            ext = img.rsplit(".", 1)[-1].split("?")[0].lower()
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
                    "png": "image/png", "gif": "image/gif",
                    "webp": "image/webp"}.get(ext, "image/jpeg")
            lines += [
                f'<enclosure url="{escape(img)}" type="{mime}"/>',
                f'<media:content url="{escape(img)}" medium="image" '
                f'type="{mime}"/>',
                f"<description>{escape('<img src=\"' + img + '\"/>')}"
                f"</description>",
            ]
        lines.append("</item>")
    lines += ["</channel>", "</rss>", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"共 {len(deduped)} 条 -> {OUT}", file=sys.stderr)
    if deduped:
        print(f"最新: {deduped[0]['date']:%Y-%m-%d %H:%M} "
              f"{deduped[0]['title']}", file=sys.stderr)


if __name__ == "__main__":
    main()
