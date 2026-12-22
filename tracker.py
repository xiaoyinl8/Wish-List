"""Reads product pages and keeps their price history in data/products.json."""
import hashlib, ipaddress, json, os, re, socket, sys, time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

# ---- Settings you can change ----
ONLY_ME = False        # True = only you, the repo owner, can add products
MAX_PRODUCTS = 200
# ---------------------------------

DATA = Path("data/products.json")
REPLIES = Path("/tmp/replies.json")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
OWNER = os.environ.get("GITHUB_REPOSITORY_OWNER", "").lower()
API = f"https://api.github.com/repos/{REPO}/issues"
AUTH = {"Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}",
        "Accept": "application/vnd.github+json"}
HEADERS = {"User-Agent": f"Mozilla/5.0 (compatible; WishlistPriceTracker/1.0; +https://github.com/{REPO})",
           "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.9"}
SYMBOLS = {"US$": "USD", "CA$": "CAD", "A$": "AUD", "HK$": "HKD", "£": "GBP", "€": "EUR",
           "₹": "INR", "₩": "KRW", "¥": "JPY", "$": "USD"}
JUNK = re.compile(r"^(utm_.*|gclid|fbclid|msclkid|ref|ref_|tag|srsltid|mc_.id|_pos|_sid|_ss)$")


class BadLink(Exception):
    """The link itself is wrong, so the product can't be added."""


class Unreadable(Exception):
    """The link may be fine, but the shop didn't give us a price."""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def clean_url(url):
    parts = urlsplit(str(url).strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise BadLink("That isn't a web link. It should start with https://")
    asin = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", parts.path)
    if asin and re.search(r"(^|\.)amazon\.", parts.hostname):
        return f"https://{parts.hostname}/dp/{asin[1]}"
    query = [(k, v) for k, v in parse_qsl(parts.query) if not JUNK.match(k)]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, urlencode(query), ""))


def check_public(url):
    """Refuse links that point at private or internal machines."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BadLink("That link leads somewhere that isn't a web page.")
    try:
        found = socket.getaddrinfo(parts.hostname, None)
    except (OSError, UnicodeError):
        raise BadLink("That website doesn't exist. Check the link for typos.")
    if not all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found):
        raise BadLink("That link points to a private address.")


def download(url):
    for _ in range(6):
        check_public(url)
        try:
            with requests.get(url, headers=HEADERS, timeout=20, stream=True, allow_redirects=False) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers["Location"])
                    continue
                if r.status_code in (404, 410):
                    raise BadLink("The shop says that page doesn't exist.")
                if r.status_code != 200:
                    raise Unreadable(f"The shop refused the automatic check (code {r.status_code}).")
                body = b""
                for chunk in r.iter_content(65536):
                    body += chunk
                    if len(body) > 6_000_000:
                        break
                return url, body
        except requests.RequestException:
            raise Unreadable("The shop didn't respond.")
    raise Unreadable("The link redirected too many times.")


def to_price(value):
    """'1299.00', '$1,299.00' and '1.299,00 €' all become 1299.0"""
    text = str(value if value is not None else "").strip()
    try:
        number = float(text)
    except ValueError:
        m = re.search(r"\d[\d.,\s']*", text)
        if not m:
            return None
        raw = re.sub(r"[\s']", "", m[0]).strip(".,")
        cut = max(raw.rfind("."), raw.rfind(","))
        if cut >= 0 and len(raw) - cut - 1 != 3:
            raw = re.sub(r"[.,]", "", raw[:cut]) + "." + raw[cut + 1:]
        else:
            raw = re.sub(r"[.,]", "", raw)
        number = float(raw)
    return round(number, 2) if 0 < number < 10_000_000 else None


def to_currency(code, text=""):
    if re.fullmatch(r"[A-Za-z]{3}", str(code or "").strip()):
        return str(code).strip().upper()
    return next((c for s, c in SYMBOLS.items() if s in str(text)), "USD")


def as_list(x):
    return x if isinstance(x, list) else [] if x is None else [x]


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def is_type(node, *names):
    return any(str(t).split("/")[-1] in names for t in as_list(node.get("@type")))


def structured_product(soup, url):
    """Most shops describe the product in a JSON-LD block made for search engines."""
    nodes = []
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            nodes += walk(json.loads(tag.string or "", strict=False))
        except ValueError:
            pass
    product = next((n for n in nodes if is_type(n, "ProductGroup")), None) or \
        next((n for n in nodes if is_type(n, "Product")), None)
    if not product:
        return {}
    offers = []
    for item in [product, *as_list(product.get("hasVariant"))]:
        for offer in as_list(item.get("offers")) if isinstance(item, dict) else []:
            if not isinstance(offer, dict):
                continue
            spec = next((s for s in as_list(offer.get("priceSpecification")) if isinstance(s, dict)), {})
            price = to_price(offer.get("price") or offer.get("lowPrice") or spec.get("price"))
            if price:
                offers.append({"price": price, "link": str(offer.get("url") or item.get("url") or ""),
                               "currency": offer.get("priceCurrency") or spec.get("priceCurrency"),
                               "stock": str(offer.get("availability") or "")})
    # If the link names a variant (size, colour), use that variant's price.
    wanted = dict(parse_qsl(urlsplit(url).query)).get("variant")
    offer = next((o for o in offers if wanted and wanted in o["link"]), offers[0] if offers else {})
    image = next(iter(as_list(product.get("image"))), None)
    if isinstance(image, dict):
        image = image.get("url") or image.get("contentUrl")
    return {"name": product.get("name"), "image": image, "price": offer.get("price"),
            "currency": offer.get("currency"),
            "inStock": not re.search(r"OutOfStock|SoldOut|Discontinued", offer.get("stock", ""))}


def read_product(url):
    final, body = download(url)
    soup = BeautifulSoup(body, "html.parser")

    def meta(*names):
        for n in names:
            tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
            if tag and tag.get("content"):
                return tag["content"]

    def text(selector):
        tag = soup.select_one(selector)
        return (tag.get("content") or tag.get_text(" ", strip=True)) if tag else None

    data = structured_product(soup, url)
    shown = text('[itemprop="price"]') or text("#corePrice_feature_div .a-price .a-offscreen")
    price = data.get("price") or to_price(meta("product:price:amount", "og:price:amount")) or to_price(shown)
    photo = soup.select_one("#landingImage")
    image = data.get("image") or meta("og:image:secure_url", "og:image", "twitter:image") or \
        (photo and (photo.get("data-old-hires") or photo.get("src")))
    name = data.get("name") or text("#productTitle") or meta("og:title") or text("h1")
    out = {"name": short(name), "image": web_image(urljoin(final, str(image))) if image else None, "price": price,
           "currency": to_currency(data.get("currency") or meta("product:price:currency", "og:price:currency")
                                   or text('[itemprop="priceCurrency"]'), shown),
           "inStock": data.get("inStock", True)}
    if not price:
        raise Unreadable("The page loaded, but no price could be found on it.", out)
    return out


def short(text):
    return re.sub(r"\s+", " ", BeautifulSoup(str(text or ""), "html.parser").get_text()).strip()[:160]


def web_image(url):
    url = re.sub(r"^http:", "https:", str(url or "").strip())
    return url if url.startswith("https://") and len(url) < 1500 else None


def record(p, price, currency):
    if p["history"] and currency != p["currency"]:
        raise Unreadable(f"The shop showed {currency} instead of {p['currency']}, so this price was skipped.")
    p["currency"] = currency
    last = p["history"][-1] if p["history"] else None
    if not last or last[1] != price or last[0][:10] != now()[:10]:
        p["history"].append([now(), price])


def refresh(p):
    """Check one product. Returns True if the shop gave us a price."""
    p["checked"] = now()
    try:
        found = read_product(p["url"])
        record(p, found["price"], found["currency"])
        p.update(problem=None, inStock=found["inStock"], image=found["image"] or p["image"])
        if p.pop("guessed", None) and found["name"]:
            p["name"] = found["name"]
        return True
    except (BadLink, Unreadable) as e:
        p["problem"] = e.args[0]
        partial = e.args[1] if len(e.args) > 1 else {}
        p["image"] = p["image"] or partial.get("image")
        if p.get("guessed") and partial.get("name"):
            p["name"] = partial["name"]
            del p["guessed"]
        if isinstance(e, BadLink) and not p["history"]:
            raise
        return False


def add(products, ask, user):
    url = clean_url(ask.get("url"))
    given = to_price(ask.get("price"))
    pid = hashlib.sha1(url.encode()).hexdigest()[:10]
    p = next((x for x in products if x["id"] == pid), None)
    is_new = p is None
    if is_new:
        if len(products) >= MAX_PRODUCTS:
            raise BadLink(f"The list is full ({MAX_PRODUCTS} products).")
        parts = urlsplit(url)
        slug = max(parts.path.split("/"), key=len).rsplit(".", 1)[0]
        guess = re.sub(r"[-_+]+", " ", slug).strip().capitalize() or parts.hostname
        name = short(ask.get("name"))
        p = {"id": pid, "url": url, "asked": [], "name": name or guess, "image": web_image(ask.get("image")),
             "currency": to_currency(ask.get("currency")), "inStock": True, "addedBy": user,
             "added": now(), "checked": None, "problem": None, "history": []}
        if not name:
            p["guessed"] = True
    live = refresh(p)
    # A price sent by a person is only used when the shop can't be read.
    if not live and given and (is_new or user.lower() in (OWNER, p["addedBy"].lower())):
        record(p, given, to_currency(ask.get("currency") or p["currency"]))
        live = True
    asked = str(ask.get("url")).strip()
    if asked not in p["asked"]:
        p["asked"] = (p["asked"] + [asked])[-5:]
    if is_new:
        products.append(p)
    label = p["name"].replace("`", "'")
    if live:
        return f"Tracking `{label}` at {p['history'][-1][1]:,.2f} {p['currency']}."
    return (f"Added `{label}`, but without a price. {p['problem']} "
            "Open the product page in your browser and use the site's “Track this price” bookmark to record it.")


def remove(products, ask, user):
    p = next((x for x in products if x["id"] == ask.get("id")), None)
    if not p:
        return "That product is no longer on the list."
    if user.lower() not in (OWNER, p["addedBy"].lower()):
        return "Only the person who added this product, or the site owner, can remove it."
    products.remove(p)
    return "Removed. Its price history is gone from the site."


def handle_requests(products):
    replies = []
    r = requests.get(API, headers=AUTH, params={"state": "open", "sort": "created", "direction": "asc",
                                                "per_page": 100}, timeout=30)
    r.raise_for_status()
    for issue in r.json():
        kind = re.match(r"\[(track|remove)\]", issue["title"])
        if not kind or "pull_request" in issue:
            continue
        user, visitor, ok = issue["user"]["login"], False, False
        try:
            block = re.search(r"\{.*\}", issue["body"] or "", re.S)
            ask = json.loads(block[0]) if block else {}
            # Requests from the relay arrive under the owner's name, but belong to the visitor.
            if user.lower() == OWNER and ask.get("visitor"):
                user, visitor = str(ask["visitor"]), True
            if ONLY_ME and user.lower() != OWNER:
                raise BadLink("Only the site owner can change this list.")
            message = (add if kind[1] == "track" else remove)(products, ask, user)
            ok = True
        except BadLink as e:
            message = f"This wasn't added. {e.args[0]}"
        except Exception as e:  # one bad request must not block the others
            print("Request failed:", issue["number"], repr(e))
            message = "This request couldn't be understood. Please add the product again from the site."
        replies.append({"number": issue["number"], "message": message, "ok": ok, "visitor": visitor})
    return replies


def main():
    if sys.argv[1] == "reply":
        for r in json.loads(REPLIES.read_text()):
            if not r["visitor"]:  # visitors read the answer on the website instead
                requests.post(f"{API}/{r['number']}/comments", headers=AUTH, json={"body": r["message"]}, timeout=30)
            requests.patch(f"{API}/{r['number']}", headers=AUTH, json={"state": "closed"}, timeout=30)
        return
    saved = json.loads(DATA.read_text()) if DATA.exists() else {}
    products = saved.get("products", [])
    if os.environ.get("CHECK_ALL") == "true":
        for p in products:
            try:
                refresh(p)
            except Exception as e:
                p["problem"] = "The page couldn't be read this time."
                print(p["url"], repr(e))
            print(p["name"], p["history"][-1:] or "no price", p["problem"] or "")
            time.sleep(2)
    replies = handle_requests(products)
    REPLIES.write_text(json.dumps(replies))
    results = (saved.get("results", []) + [{k: r[k] for k in ("number", "ok", "message")} for r in replies])[-100:]
    DATA.parent.mkdir(exist_ok=True)
    DATA.write_text(json.dumps({"updated": now(), "results": results, "products": products}, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
