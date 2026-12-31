#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
수족관 쇼핑몰 특가·가격 인하·신상품 모니터 수집기 (GitHub Actions용)

- stores.json 의 enabled=true 스토어를 수집한다.
- prices.json 에 가격, 이전 가격(prev_price), 변동 이력을 기록한다.
- crawl_status.json 에 스토어별 상태를 기록한다.
- 변동(가격 인하/신상품)이 있거나 SEND_ERROR_EMAIL=true 이고 오류가 있을 때만 Gmail 로 보고한다.

환경 변수
  GMAIL_USER, GMAIL_APP_PASSWORD, MAIL_TO   Gmail SMTP 설정 (없으면 메일 생략)
  SEND_ERROR_EMAIL=true                     변동이 없어도 오류/차단이 있으면 메일 발송
  DRY_RUN_EMAIL=true                        메일을 보내지 않고 email_preview.html 로 저장
  EMAIL_PREVIEW_PATH                        미리보기 저장 경로 (기본 email_preview.html)
  DATA_DIR                                  데이터 폴더 (기본: 이 파일의 폴더)
  NEW_BADGE_DAYS                            신상품 표시 유지 일수 (기본 7)
"""
import json
import os
import re
import smtplib
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from html import escape
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))
BASE_DIR = os.environ.get("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
STORES_PATH = os.path.join(BASE_DIR, "stores.json")
PRICES_PATH = os.path.join(BASE_DIR, "prices.json")
STATUS_PATH = os.path.join(BASE_DIR, "crawl_status.json")

TIMEOUT = (25, 30)
RETRIES = 3
BACKOFF_BASE = 2.0
PAGE_DELAY = 1.0
HISTORY_CAP = 30
NEW_BADGE_DAYS = int(os.environ.get("NEW_BADGE_DAYS", "7") or 7)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

BLOCK_MARKERS = [
    "captcha",
    "자동입력 방지",
    "접근이 차단",
    "비정상적인 접근",
    "Access Denied",
    "access denied",
    "cf-browser-verification",
    "Just a moment...",
]


def now_kst():
    return datetime.now(KST)


def iso(dt):
    return dt.replace(microsecond=0).isoformat()


def log(msg):
    print("[%s] %s" % (now_kst().strftime("%H:%M:%S"), msg), flush=True)


# ---------------------------------------------------------------- 파일 입출력
def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read().strip()
        if not text:
            return default
        return json.loads(text)
    except Exception as e:
        log("경고: %s 읽기 실패 (%s). 기본값 사용" % (os.path.basename(path), e))
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- HTTP
class FetchError(Exception):
    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind = kind  # "blocked" 또는 "error"
        self.detail = detail


def swap_scheme(url):
    p = urlparse(url)
    if p.scheme == "http":
        return urlunparse(p._replace(scheme="https"))
    if p.scheme == "https":
        return urlunparse(p._replace(scheme="http"))
    return url


def detect_encoding(resp):
    ctype = resp.headers.get("Content-Type", "")
    m = re.search(r"charset\s*=\s*([\w\-]+)", ctype, re.I)
    if m:
        return m.group(1)
    head = resp.content[:4096].decode("ascii", "ignore")
    m = re.search(r"<meta[^>]+charset\s*=\s*[\"']?\s*([\w\-]+)", head, re.I)
    if m:
        return m.group(1)
    return None


def decode_body(resp, hint=None):
    raw = resp.content
    candidates = []
    enc = detect_encoding(resp)
    if enc:
        candidates.append(enc)
    if hint:
        candidates.append(hint)
    candidates += ["utf-8", "cp949"]
    for c in candidates:
        c2 = "cp949" if c.lower().replace("_", "-") in ("euc-kr", "ks-c-5601-1987", "ksc5601") else c
        try:
            return raw.decode(c2)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def fetch(session, url, encoding_hint=None):
    """재시도 + 지수 백오프 + HTTP/HTTPS 상호 폴백. (html, final_url) 반환."""
    errors = []
    blocked = False
    for attempt in range(RETRIES):
        for candidate in (url, swap_scheme(url)):
            try:
                resp = session.get(candidate, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
            except requests.exceptions.SSLError as e:
                errors.append("%s SSL 오류: %s" % (candidate, str(e)[:120]))
                continue
            except requests.exceptions.RequestException as e:
                errors.append("%s 연결 오류: %s" % (candidate, str(e)[:120]))
                continue
            code = resp.status_code
            if code in (401, 403, 429) or code == 503:
                blocked = blocked or code in (401, 403, 429)
                errors.append("%s HTTP %d" % (candidate, code))
                continue
            if code >= 400:
                errors.append("%s HTTP %d" % (candidate, code))
                continue
            html = decode_body(resp, encoding_hint)
            if len(html) < 500:
                errors.append("%s 응답이 너무 짧음(%d자)" % (candidate, len(html)))
                continue
            marker = next((m for m in BLOCK_MARKERS if m in html[:20000]), None)
            if marker and "shopdetail" not in html and "goods" not in html:
                blocked = True
                errors.append("%s 차단 페이지 감지(%s)" % (candidate, marker))
                continue
            return html, resp.url
        if attempt < RETRIES - 1:
            wait = BACKOFF_BASE * (2 ** attempt)
            log("  재시도 대기 %.0f초 (%d/%d)" % (wait, attempt + 1, RETRIES))
            time.sleep(wait)
    detail = " | ".join(errors[-4:]) if errors else "알 수 없는 오류"
    raise FetchError("blocked" if blocked else "error", detail)


# ---------------------------------------------------------------- 문자열 정리
def norm_space(s):
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def parse_price(text):
    """텍스트에서 첫 번째 금액(원)을 정수로. 없으면 None."""
    if text is None:
        return None
    t = norm_space(str(text))
    m = re.search(r"(\d[\d,]*)\s*원", t)
    if not m:
        m = re.fullmatch(r"\s*(\d[\d,]*)\s*", t)
    if not m:
        return None
    try:
        v = int(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return v if v > 0 else None


def all_prices(text):
    return [int(x.replace(",", "")) for x in re.findall(r"(\d[\d,]*)\s*원", norm_space(text or ""))]


_NUM = r"\d[\d,]*"


def clean_name(name):
    """상품명 앞뒤의 중복 가격·할인율 노이즈 제거.
    예) '6200 5900 5 % 수경식물 키우기' -> '수경식물 키우기', '구피 990원' -> '구피'
    '100% 순혈 ...' 처럼 이름 일부인 숫자는 건드리지 않는다."""
    s = norm_space(name)
    if not s:
        return s
    original = s
    # 앞쪽: (가격 2개 이상) + (할인율)?  /  (가격 1개 + 원) + (할인율)?  /  (가격 + 할인율)
    # 가격 숫자: 바로 뒤에 '%'가 오지 않는 숫자 (할인율 숫자와 구분)
    price_tok = r"%s(?!\s*%%)" % _NUM
    pct_tok = r"\d{1,3}\s*%"
    lead_patterns = [
        r"^(?:%s\s*원?\s+){2,}(?:%s\s*)?" % (price_tok, pct_tok),
        r"^(?:%s\s*원\s+)+(?:%s\s*)?" % (_NUM, pct_tok),
        r"^%s\s*원?\s+%s\s+" % (_NUM, pct_tok),
    ]
    for _ in range(3):
        before = s
        for p in lead_patterns:
            s2 = re.sub(p, "", s)
            if s2 != s and s2.strip():
                s = s2.strip()
        if s == before:
            break
    # 뒤쪽: 가격(원) / 할인율 / 남은 가격 숫자 묶음
    tail_patterns = [
        r"(?:\s+%s\s*원?\s*)*\s+%s\s*원$" % (_NUM, _NUM),
        r"\s+\d{1,3}\s*%$",
        r"(?:\s+%s){2,}(?:\s+\d{1,3}\s*%%)?$" % price_tok,
    ]
    for _ in range(3):
        before = s
        for p in tail_patterns:
            s2 = re.sub(p, "", s)
            if s2 != s and s2.strip():
                s = s2.strip()
        if s == before:
            break
    s = s.strip(" -|/")
    return s or original


def canonical_url(store_url, href, key_params):
    """상품 URL 을 절대경로로 만들고, 상품 식별 파라미터만 남긴다."""
    full = urljoin(store_url, href or "")
    p = urlparse(full)
    scheme = p.scheme
    base_scheme = urlparse(store_url).scheme
    if base_scheme == "https" and scheme == "http":
        scheme = "https"
    query = ""
    if key_params:
        qs = parse_qs(p.query)
        parts = []
        for k in key_params:
            if k in qs and qs[k]:
                parts.append("%s=%s" % (k, qs[k][0]))
        query = "&".join(parts)
    else:
        query = p.query
    return urlunparse((scheme, p.netloc, p.path, "", query, ""))


def abs_img(base, src):
    if not src:
        return ""
    src = src.strip()
    if src.startswith("//"):
        return "https:" + src
    return urljoin(base, src)


def make_item(store, name, price, url, image="", original_price=None, soldout=False):
    return {
        "store": store,
        "name": clean_name(name),
        "price": price,
        "original_price": original_price if (original_price and price and original_price > price) else None,
        "url": url,
        "image": image or "",
        "soldout": bool(soldout),
    }


# ---------------------------------------------------------------- 파서
def parse_godomall(html, store, base_url):
    soup = BeautifulSoup(html, "lxml")
    items = []
    for cont in soup.select("div.item_cont"):
        name_el = cont.select_one("strong.item_name")
        a = cont.select_one("a[href*='goods_view']") or cont.select_one("a[href]")
        if not name_el or not a:
            continue
        href = a.get("href", "")
        if "goodsNo=" not in href:
            a2 = cont.select_one("a[href*='goodsNo=']")
            if not a2:
                continue
            href = a2.get("href", "")
        price_el = cont.select_one("strong.item_price")
        price = parse_price(price_el.get_text(" ", strip=True)) if price_el else None
        original = None
        money = cont.select_one("div.item_money_box")
        if money:
            for sp in money.find_all("span"):
                style = (sp.get("style") or "").replace(" ", "")
                if "line-through" in style:
                    original = parse_price(sp.get_text(" ", strip=True))
                    break
        if price is None and money:
            ps = all_prices(money.get_text(" ", strip=True))
            if ps:
                price = ps[-1]
                if len(ps) > 1 and ps[0] > price:
                    original = ps[0]
        img = cont.select_one("img")
        image = abs_img(base_url, (img.get("src") or img.get("data-src")) if img else "")
        li = cont.find_parent("li")
        soldout = bool((li and "item_soldout" in (li.get("class") or [])) or cont.select_one(".item_soldout_bg"))
        url = canonical_url(base_url, href, ["goodsNo"])
        items.append(make_item(store, name_el.get_text(" ", strip=True), price, url, image, original, soldout))
    return items


def _makeshop_link_info(a_tags):
    for a in a_tags:
        href = a.get("href", "")
        if "branduid=" in href:
            return href
    return None


def parse_makeshop_list(html, store, base_url):
    """메이크샵 분류/신상품 목록 (표 형태: 이미지, 상품명, td.orange12 가격)."""
    soup = BeautifulSoup(html, "lxml")
    items = []
    seen_blocks = set()
    for img in soup.select("img.MS_prod_img_s, img.MS_prod_img_m, img.MS_prod_img_l"):
        block = img
        for _ in range(8):
            if block.parent is None:
                break
            block = block.parent
            links = [a.get("href", "") for a in block.find_all("a", href=True)]
            ids = set(re.findall(r"branduid=(\d+)", " ".join(links)))
            if len(ids) > 1:
                block = None
                break
            if block.name in ("table", "li", "dl", "div") and block.find("a", href=re.compile("shopdetail")):
                text = block.get_text(" ", strip=True)
                if "원" in text or block.select_one("td.orange12"):
                    break
        if block is None or id(block) in seen_blocks:
            continue
        seen_blocks.add(id(block))
        href = _makeshop_link_info(block.find_all("a", href=True))
        if not href:
            continue
        name = ""
        for a in block.find_all("a", href=re.compile("shopdetail")):
            t = norm_space(a.get_text(" ", strip=True))
            if t and not a.find("img"):
                name = t
                break
        if not name:
            t_img = img.get("alt", "")
            name = "" if t_img in ("상품 섬네일", "") else t_img
        price = None
        original = None
        price_cell = block.select_one("td.orange12, li.price, .price")
        price_text = price_cell.get_text(" ", strip=True) if price_cell else block.get_text(" ", strip=True)
        strike = block.find(["strike", "del", "s"])
        if strike:
            original = parse_price(strike.get_text(" ", strip=True)) or parse_price(strike.get_text(" ", strip=True) + "원")
        ps = all_prices(price_text)
        if ps:
            price = ps[-1]
            if original is None and len(ps) > 1 and ps[0] > price:
                original = ps[0]
        soldout = "품절" in block.get_text(" ", strip=True) or bool(block.select_one("img[src*='soldout'], img[src*='sold_out']"))
        image = abs_img(base_url, img.get("src") or img.get("data-src"))
        url = canonical_url(base_url, href, ["branduid"])
        items.append(make_item(store, name, price, url, image, original, soldout))
    return items


def parse_makeshop_main(html, store, base_url):
    """메이크샵 메인 진열 (dl.item-list)."""
    soup = BeautifulSoup(html, "lxml")
    items = []
    blocks = soup.select("dl.item-list")
    if not blocks:
        return parse_makeshop_list(html, store, base_url)
    for dl in blocks:
        href = _makeshop_link_info(dl.find_all("a", href=True))
        if not href:
            continue
        name_el = dl.select_one("li.prd-name, .prd-name, .name")
        name = name_el.get_text(" ", strip=True) if name_el else ""
        price_el = dl.select_one("li.prd-price, .prd-price")
        price = parse_price(price_el.get_text(" ", strip=True)) if price_el else None
        original = None
        cons = dl.select_one("li.prd-consumer, .prd-consumer")
        if cons:
            ct = norm_space(cons.get_text(" ", strip=True))
            original = parse_price(ct) or (int(re.sub(r"[^\d]", "", ct)) if re.search(r"\d", ct) else None)
        if price is None:
            sp = dl.select_one("#s_dc")
            if sp:
                price = parse_price(sp.get_text(strip=True) + "원")
        if original is None:
            sp = dl.select_one("#s_price")
            if sp:
                original = parse_price(sp.get_text(strip=True) + "원")
        img = dl.select_one("img")
        image = abs_img(base_url, (img.get("src") or img.get("data-src")) if img else "")
        soldout = "품절" in dl.get_text(" ", strip=True)
        url = canonical_url(base_url, href, ["branduid"])
        items.append(make_item(store, name, price, url, image, original, soldout))
    return items


def parse_gnuboard(html, store, base_url):
    """그누보드5 영카트 계열 (div.item_box, product_detail.php?it_id=...)."""
    soup = BeautifulSoup(html, "lxml")
    items = []
    for box in soup.select("div.item_box"):
        a = box.select_one("a[href*='it_id=']")
        if not a:
            continue
        tit = box.select_one("div.tit")
        name = tit.get_text(" ", strip=True) if tit else ""
        if not name:
            img0 = box.select_one("img")
            name = img0.get("alt", "") if img0 else ""
        price = None
        pv = box.select_one("div.price_view_div")
        if pv:
            first = None
            for d in pv.find_all("div", class_="price"):
                if "price_per" in (d.get("class") or []):
                    continue
                first = d
                break
            price = parse_price(first.get_text(" ", strip=True)) if first else parse_price(pv.get_text(" ", strip=True))
        original = None
        strike = box.find(["strike", "del", "s"])
        if strike:
            original = parse_price(strike.get_text(" ", strip=True))
        img = box.select_one("img")
        image = abs_img(base_url, (img.get("src") or img.get("data-src")) if img else "")
        soldout = bool(box.select_one(".shop_icon_soldout")) or "품절" in box.get_text(" ", strip=True)
        url = canonical_url(base_url, a.get("href", ""), ["it_id"])
        items.append(make_item(store, name, price, url, image, original, soldout))
    return items


def parse_woodongsu(html, store, base_url):
    soup = BeautifulSoup(html, "lxml")
    items = []
    for a in soup.select("a.seo-product-card[href*='/ecommerce/product/']"):
        href = a.get("href", "")
        if not re.search(r"/ecommerce/product/\d+", href):
            continue
        spans = a.find_all("span")
        name = ""
        price = None
        for sp in spans:
            t = norm_space(sp.get_text(" ", strip=True))
            if re.fullmatch(r"[\d,]+\s*원", t):
                price = parse_price(t)
        name_el = a.select_one("span.fs12")
        if name_el:
            name = name_el.get_text(" ", strip=True)
        elif len(spans) >= 2:
            name = spans[-2].get_text(" ", strip=True)
        img = a.select_one("img")
        if not name and img:
            name = img.get("alt", "")
        image = abs_img(base_url, (img.get("src") or img.get("data-src")) if img else "")
        soldout = "품절" in a.get_text(" ", strip=True)
        url = canonical_url(base_url, href, [])
        items.append(make_item(store, name, price, url, image, None, soldout))
    return items


def parse_generic(html, store, base_url):
    """알 수 없는 엔진용 보조 파서: 상품 링크로 보이는 a 태그 주변에서 이름·가격 추출."""
    soup = BeautifulSoup(html, "lxml")
    items = []
    pat = re.compile(r"(goods_view|goodsNo=|shopdetail|branduid=|product_detail|it_id=|/product/detail|/product/\d+|product_no=)")
    seen = set()
    for a in soup.find_all("a", href=pat):
        href = a.get("href", "")
        block = a
        for _ in range(4):
            if block.parent is None:
                break
            block = block.parent
            if "원" in block.get_text(" ", strip=True):
                break
        text = block.get_text(" ", strip=True)
        ps = all_prices(text)
        if not ps:
            continue
        name = norm_space(a.get_text(" ", strip=True))
        img = block.select_one("img")
        if not name and img:
            name = img.get("alt", "") or img.get("title", "")
        if not name:
            continue
        key_params = [k for k in ("goodsNo", "branduid", "it_id", "product_no") if k + "=" in href]
        url = canonical_url(base_url, href, key_params)
        if url in seen:
            continue
        seen.add(url)
        image = abs_img(base_url, (img.get("src") or img.get("data-src")) if img else "")
        items.append(make_item(store, name, ps[-1], url, image, ps[0] if len(ps) > 1 else None))
    return items


PARSERS = {
    "godomall": parse_godomall,
    "makeshop_list": parse_makeshop_list,
    "makeshop_main": parse_makeshop_main,
    "gnuboard": parse_gnuboard,
    "woodongsu": parse_woodongsu,
    "generic": parse_generic,
}

ENGINE_DEFAULT_PARSER = {
    "godomall": "godomall",
    "makeshop": "makeshop_list",
    "gnuboard5": "gnuboard",
    "youngcart": "gnuboard",
    "custom": "generic",
}


def page_url(url, page):
    if page <= 1:
        return url
    if re.search(r"[?&]page=\d+", url):
        return re.sub(r"([?&]page=)\d+", r"\g<1>%d" % page, url)
    return url + ("&" if "?" in url else "?") + "page=%d" % page


def dedupe(items):
    out = {}
    for it in items:
        if not it["name"] or not it["url"]:
            continue
        key = it["url"]
        if key not in out:
            out[key] = it
        else:
            old = out[key]
            if old["price"] is None and it["price"] is not None:
                out[key] = it
    return list(out.values())


def crawl_store(session, store):
    name = store["name"]
    url = store.get("url", "")
    parser_name = store.get("parser") or ENGINE_DEFAULT_PARSER.get(store.get("engine", ""), "generic")
    parser = PARSERS.get(parser_name, parse_generic)
    max_pages = int(store.get("max_pages", 1) or 1)
    hint = store.get("encoding")
    collected = []
    seen_urls = set()
    pages_done = 0
    for page in range(1, max_pages + 1):
        purl = page_url(url, page)
        html, final_url = fetch(session, purl, hint)
        items = parser(html, name, final_url or purl)
        if not items and parser is not parse_generic:
            items = parse_generic(html, name, final_url or purl)
        new = [it for it in items if it["url"] not in seen_urls]
        for it in new:
            seen_urls.add(it["url"])
        collected.extend(new)
        pages_done += 1
        if not new:
            break
        if page < max_pages:
            time.sleep(PAGE_DELAY)
    return dedupe(collected), pages_done, parser_name


# ---------------------------------------------------------------- 가격 이력
def update_prices(prices_db, store_name, items, checked_at, today):
    """prices_db 를 갱신하고 (drops, news, baseline) 을 반환."""
    stores_meta = prices_db.setdefault("stores", {})
    products = prices_db.setdefault("products", {})
    meta = stores_meta.get(store_name)
    baseline = not (meta and meta.get("baseline_done"))
    drops = []
    news = []
    for it in items:
        key = "%s|%s" % (store_name, it["url"])
        price = it["price"]
        rec = products.get(key)
        if rec is None:
            rec = {
                "store": store_name,
                "name": it["name"],
                "url": it["url"],
                "image": it["image"],
                "price": price,
                "prev_price": None,
                "original_price": it["original_price"],
                "soldout": it["soldout"],
                "first_seen": checked_at,
                "last_seen": checked_at,
                "history": [{"date": today, "price": price}] if price is not None else [],
                "is_new": not baseline,
                "new_at": None if baseline else checked_at,
                "last_drop": None,
                "drop_count": 0,
                "missing": False,
            }
            products[key] = rec
            if rec["is_new"]:
                news.append(rec)
            continue
        rec["name"] = it["name"] or rec.get("name", "")
        if it["image"]:
            rec["image"] = it["image"]
        rec["original_price"] = it["original_price"]
        rec["soldout"] = it["soldout"]
        rec["last_seen"] = checked_at
        rec["missing"] = False
        old = rec.get("price")
        if price is not None and old is None:
            rec["price"] = price
            rec.setdefault("history", []).append({"date": today, "price": price})
        elif price is not None and old is not None and price != old:
            rec["prev_price"] = old
            rec["price"] = price
            rec.setdefault("history", []).append({"date": today, "price": price})
            if price < old:
                rec["last_drop"] = {
                    "date": checked_at,
                    "from": old,
                    "to": price,
                    "amount": old - price,
                    "percent": round((old - price) * 100.0 / old, 1) if old else 0,
                }
                rec["drop_count"] = int(rec.get("drop_count", 0)) + 1
                drops.append(rec)
        rec["history"] = rec.get("history", [])[-HISTORY_CAP:]
    # 이번에 보이지 않은 기존 상품 표시
    current = {"%s|%s" % (store_name, it["url"]) for it in items}
    for key, rec in products.items():
        if rec.get("store") == store_name and key not in current:
            rec["missing"] = True
    stores_meta[store_name] = {
        "baseline_done": True,
        "baseline_at": (meta or {}).get("baseline_at", checked_at),
        "last_ok": checked_at,
        "last_count": len(items),
    }
    return drops, news, baseline


def refresh_new_flags(prices_db, now):
    for rec in prices_db.get("products", {}).values():
        if rec.get("is_new") and rec.get("new_at"):
            try:
                t = datetime.fromisoformat(rec["new_at"])
                if now - t > timedelta(days=NEW_BADGE_DAYS):
                    rec["is_new"] = False
            except ValueError:
                pass


# ---------------------------------------------------------------- 메일
def fmt_won(v):
    return "-" if v is None else "{:,}원".format(v)


def build_email_html(drops, news, problems, checked_at):
    def rows_drop(lst):
        out = []
        for r in lst:
            ld = r.get("last_drop") or {}
            out.append(
                "<tr><td>%s</td><td><a href=\"%s\">%s</a></td><td style='text-align:right'><s>%s</s></td>"
                "<td style='text-align:right;color:#c0392b'><b>%s</b></td><td style='text-align:right'>-%s%%</td></tr>"
                % (
                    escape(r["store"]),
                    escape(r["url"]),
                    escape(r["name"]),
                    fmt_won(ld.get("from", r.get("prev_price"))),
                    fmt_won(r.get("price")),
                    ld.get("percent", ""),
                )
            )
        return "".join(out)

    def rows_new(lst):
        return "".join(
            "<tr><td>%s</td><td><a href=\"%s\">%s</a></td><td style='text-align:right'><b>%s</b></td></tr>"
            % (escape(r["store"]), escape(r["url"]), escape(r["name"]), fmt_won(r.get("price")))
            for r in lst
        )

    parts = [
        "<html><body style='font-family:Malgun Gothic,Apple SD Gothic Neo,sans-serif;font-size:14px'>",
        "<h2>수족관 쇼핑몰 모니터링 리포트</h2>",
        "<p>확인 시각: %s (KST)</p>" % escape(checked_at),
    ]
    th = "style='background:#eef3f8;text-align:left;padding:6px;border:1px solid #ccd'"
    tbl = "style='border-collapse:collapse;width:100%' border='1' cellpadding='6'"
    if drops:
        parts.append("<h3>가격 인하 %d건</h3><table %s><tr><th %s>스토어</th><th %s>상품</th><th %s>이전</th><th %s>현재</th><th %s>인하율</th></tr>%s</table>"
                     % (len(drops), tbl, th, th, th, th, th, rows_drop(drops)))
    if news:
        parts.append("<h3>신상품 %d건</h3><table %s><tr><th %s>스토어</th><th %s>상품</th><th %s>가격</th></tr>%s</table>"
                     % (len(news), tbl, th, th, th, rows_new(news)))
    if not drops and not news:
        parts.append("<p>가격 인하·신상품 변동은 없습니다.</p>")
    if problems:
        parts.append("<h3>확인이 필요한 스토어 %d곳</h3><ul>%s</ul>" % (
            len(problems),
            "".join("<li><b>%s</b> [%s] %s %s</li>" % (
                escape(p["store"]), escape(p["status"]), escape(p.get("detail", "")),
                ("<a href=\"%s\">바로가기</a>" % escape(p["url"])) if p.get("url") else "")
                    for p in problems),
        ))
    parts.append("</body></html>")
    return "".join(parts)


def send_report(drops, news, problems, checked_at):
    user = os.environ.get("GMAIL_USER", "").strip()
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    mail_to = os.environ.get("MAIL_TO", "").strip() or user
    dry = os.environ.get("DRY_RUN_EMAIL", "").lower() == "true"
    subject = "[수족관 모니터] 가격 인하 %d건, 신상품 %d건" % (len(drops), len(news))
    if problems:
        subject += ", 확인 필요 %d곳" % len(problems)
    html = build_email_html(drops, news, problems, checked_at)
    if dry:
        path = os.environ.get("EMAIL_PREVIEW_PATH") or os.path.join(BASE_DIR, "email_preview.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write("<!-- 제목: %s -->\n" % escape(subject))
            f.write(html)
        log("DRY_RUN_EMAIL: 메일 미리보기 저장 -> %s (제목: %s)" % (path, subject))
        return
    if not (user and pw and mail_to):
        log("메일 설정(GMAIL_USER, GMAIL_APP_PASSWORD, MAIL_TO)이 없어 메일 발송을 건너뜁니다.")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("수족관 모니터", "utf-8")), user))
    recipients = [x.strip() for x in re.split(r"[,;]", mail_to) if x.strip()]
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pw)
            s.sendmail(user, recipients, msg.as_string())
        log("메일 발송 완료: %s" % ", ".join(recipients))
    except Exception as e:
        log("메일 발송 실패: %s" % e)


# ---------------------------------------------------------------- 메인
def main():
    started = now_kst()
    checked_at = iso(started)
    today = started.strftime("%Y-%m-%d")
    stores = load_json(STORES_PATH, None)
    if not isinstance(stores, list):
        log("stores.json 을 읽을 수 없습니다.")
        return 2
    prices_db = load_json(PRICES_PATH, {})
    if not isinstance(prices_db, dict):
        prices_db = {}
    prices_db.setdefault("products", {})
    prices_db.setdefault("stores", {})
    status = {}
    all_drops = []
    all_news = []
    session = requests.Session()

    for store in stores:
        name = store.get("name", "")
        if not store.get("enabled"):
            status[name] = {
                "status": "disabled",
                "detail": "비활성 스토어 (수동 확인)" + ((" - " + store["note"]) if store.get("note") else ""),
                "count": 0,
                "checked_at": checked_at,
                "url": store.get("url", ""),
            }
            continue
        if not store.get("url"):
            status[name] = {"status": "error", "detail": "URL 없음", "count": 0, "checked_at": checked_at, "url": ""}
            continue
        log("수집 시작: %s" % name)
        try:
            items, pages, parser_name = crawl_store(session, store)
        except FetchError as e:
            status[name] = {"status": e.kind, "detail": e.detail, "count": 0, "checked_at": iso(now_kst()), "url": store["url"]}
            log("  %s: %s" % (e.kind, e.detail))
            continue
        except Exception as e:
            status[name] = {"status": "error", "detail": "처리 오류: %s" % str(e)[:200], "count": 0, "checked_at": iso(now_kst()), "url": store["url"]}
            log("  error: %s\n%s" % (e, traceback.format_exc()))
            continue
        priced = [it for it in items if it["price"] is not None]
        if not items:
            status[name] = {"status": "empty", "detail": "상품을 찾지 못함 (페이지 구조 변경 또는 차단 가능성)", "count": 0,
                            "checked_at": iso(now_kst()), "url": store["url"]}
            log("  empty: 상품 없음")
            continue
        drops, news, baseline = update_prices(prices_db, name, items, checked_at, today)
        all_drops.extend(drops)
        all_news.extend(news)
        detail = "%s 파서, %d페이지, 상품 %d개(가격 있음 %d개)" % (parser_name, pages, len(items), len(priced))
        if baseline:
            detail += ", 첫 수집(기준값 저장, 신상품 판정 제외)"
        else:
            detail += ", 가격 인하 %d건, 신상품 %d건" % (len(drops), len(news))
        status[name] = {"status": "ok", "detail": detail, "count": len(items), "checked_at": iso(now_kst()), "url": store["url"]}
        log("  ok: %s" % detail)
        time.sleep(PAGE_DELAY)

    refresh_new_flags(prices_db, started)
    prices_db["updated_at"] = checked_at
    status_doc = {"updated_at": checked_at, "stores": status}
    save_json(PRICES_PATH, prices_db)
    save_json(STATUS_PATH, status_doc)

    problems = [
        {"store": n, "status": s["status"], "detail": s.get("detail", ""), "url": s.get("url", "")}
        for n, s in status.items()
        if s["status"] in ("blocked", "error", "empty")
    ]
    send_err = os.environ.get("SEND_ERROR_EMAIL", "").lower() == "true"
    if all_drops or all_news or (send_err and problems):
        send_report(all_drops, all_news, problems if send_err else [], checked_at)
    else:
        log("변동 없음: 메일 발송 안 함")
    ok = sum(1 for s in status.values() if s["status"] == "ok")
    log("완료: 정상 %d곳, 문제 %d곳, 가격 인하 %d건, 신상품 %d건" % (ok, len(problems), len(all_drops), len(all_news)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
