"""Checks a lab front-door static site against its design spec and the CSP.

Run from the repository root:  python scripts/check_site.py
Exits non-zero on any failure. No third-party packages.

Per-site values live in site.json: cname, wordBudget, maxBytes, mustInclude,
allowButton, specId.

Limits, stated so a pass is not over-read:
- Tag balance only; full HTML validity is the CI tidy step.
- Contrast is checked on the palette tokens, not on every rendered element.
- CSP is checked for what pages load against the policy in
  staticwebapp.config.json, not by a browser.
"""
import json
import pathlib, re, sys
from html.parser import HTMLParser
from urllib.parse import urlsplit

ROOT = pathlib.Path(__file__).resolve().parent.parent
ROOT_RESOLVED = ROOT.resolve()
SITE = json.loads((ROOT / "site.json").read_text(encoding="utf-8-sig"))
EXCLUDE = set(SITE.get("exclude", []))
SITE_FILES = [p for p in ROOT.rglob("*") if p.is_file()
              and not {".git", ".github", "scripts", ".pytest_cache"} & set(p.relative_to(ROOT).parts)
              and not EXCLUDE & set(p.relative_to(ROOT).parts)
              and p.name not in {"README.md", "site.json"}]
PAGES = [p for p in SITE_FILES if p.suffix == ".html"]
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
UNSAFE_SCHEMES = {"javascript", "vbscript"}
DEFAULT_PORTS = {"http": 80, "https": 443}
BANNED = ["leverage", "synergy", "cutting-edge", "world-class", "best-in-class", "passionate"]
MAX_BYTES = SITE["maxBytes"]
WORD_BUDGET = SITE["wordBudget"]
failures = []


def parse_security_config(config_path):
    """Parse staticwebapp.config.json and validate required security headers and CSP."""
    csp = {}
    problems = []
    try:
        config_data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return csp, [f"staticwebapp.config.json: invalid JSON ({exc})"]
    if not isinstance(config_data, dict):
        return csp, ["staticwebapp.config.json: expected JSON object"]
    raw_headers = config_data.get("globalHeaders")
    if not isinstance(raw_headers, dict):
        return csp, ["staticwebapp.config.json: missing globalHeaders object"]
    headers = {str(k).lower(): v for k, v in raw_headers.items()}
    csp_raw = headers.get("content-security-policy")
    if not isinstance(csp_raw, str) or not csp_raw.strip():
        problems.append("staticwebapp.config.json: missing Content-Security-Policy header")
    else:
        for part in csp_raw.split(";"):
            bits = part.split()
            if not bits:
                problems.append("staticwebapp.config.json: empty CSP directive (check for ';;' or trailing ';')")
                continue
            name = bits[0].lower()
            if name in csp:
                problems.append(f"staticwebapp.config.json: duplicate CSP directive {name!r}")
            csp[name] = bits[1:]
    for hdr, expected in (
        ("x-content-type-options", "nosniff"),
        ("x-frame-options", "DENY"),
        ("referrer-policy", "strict-origin-when-cross-origin"),
        ("permissions-policy", "camera=(), microphone=(), geolocation=()"),
    ):
        actual = headers.get(hdr)
        if not isinstance(actual, str) or actual.strip().lower() != expected.lower():
            problems.append(f"staticwebapp.config.json: {hdr} must be {expected!r}")
    for directive, expected in (
        ("default-src", ["'none'"]),
        ("script-src", ["'none'"]),
        ("object-src", ["'none'"]),
        ("frame-ancestors", ["'none'"]),
        ("base-uri", ["'self'"]),
        ("form-action", ["'none'"]),
    ):
        if [token.lower() for token in csp.get(directive, [])] != expected:
            problems.append(f"staticwebapp.config.json: CSP {directive} must be {' '.join(expected)}")
    return csp, problems


CSP, _header_failures = parse_security_config(ROOT / "staticwebapp.config.json")
failures.extend(_header_failures)


def fail(msg):
    failures.append(msg)


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.hrefs, self.srcs, self.ids, self.text = [], [], [], set(), []
        self.loads = []
        self.in_main = 0
        self.has_inline_style = self.has_script = False
        self.event_handlers = []
        self.unsafe_urls = []
        self.lang = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): v for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang")
        if a.get("style"):
            self.has_inline_style = True
        for name in a:
            if name.startswith("on") and len(name) > 2:
                self.event_handlers.append(f"<{tag} {name}>")
        for attr_name in ("href", "src", "action", "formaction"):
            raw_url = a.get(attr_name)
            if isinstance(raw_url, str):
                cleaned = re.sub(r"[\x00-\x20]+", "", raw_url)
                if urlsplit(cleaned).scheme.lower() in UNSAFE_SCHEMES:
                    self.unsafe_urls.append(raw_url.strip())
        if "id" in a:
            self.ids.add(a["id"])
        if tag == "main":
            self.in_main += 1
        if tag == "a" and a.get("href"):
            self.hrefs.append(a["href"])
        if tag == "link" and a.get("href"):
            self.srcs.append(a["href"])
            rel = (a.get("rel") or "").lower()
            if rel in ("stylesheet", "icon", "shortcut icon", "apple-touch-icon"):
                self.loads.append(("style-src" if rel == "stylesheet" else "img-src", a["href"]))
        if tag == "img" and a.get("src"):
            self.srcs.append(a["src"])
            self.loads.append(("img-src", a["src"]))
        if tag == "script":
            self.has_script = True
        if tag in VOID:
            return
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.stack and self.stack[-1] == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        elif tag in self.stack:
            while self.stack and self.stack.pop() != tag:
                pass

    def handle_data(self, data):
        if self.in_main:
            self.text.append(data)


def resolve(page, href, root=ROOT_RESOLVED):
    path = href.split("#")[0].split("?")[0]
    if not path:
        return page.resolve()
    target = (root / path.lstrip("/")) if path.startswith("/") else (page.parent / path)
    try:
        resolved = target.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    if resolved.is_dir():
        resolved = (resolved / "index.html").resolve()
        if not resolved.is_relative_to(root):
            return None
    return resolved if resolved.is_file() else None


def target_of(page, href):
    return resolve(page, href) or page.resolve()


def _source_allows_url(source, url):
    try:
        parsed_url = urlsplit(url)
        url_scheme = parsed_url.scheme.lower()
        url_host = (parsed_url.hostname or "").lower()
        url_port = parsed_url.port if parsed_url.port is not None else DEFAULT_PORTS.get(url_scheme)
    except ValueError:
        return False
    if not url_host or url_scheme not in DEFAULT_PORTS or url_port is None:
        return False
    s = source.strip()
    if not s or s == "'none'":
        return False
    if s.lower() == f"{url_scheme}:":
        return True
    if "://" in s:
        try:
            parsed_src = urlsplit(s)
            src_scheme = parsed_src.scheme.lower()
            src_host = (parsed_src.hostname or "").lower()
            src_port = parsed_src.port if parsed_src.port is not None else DEFAULT_PORTS.get(src_scheme)
        except ValueError:
            return False
        if src_scheme != url_scheme or not src_host or src_port != url_port:
            return False
        if parsed_src.path and parsed_src.path != "/":
            url_path = parsed_url.path or "/"
            if parsed_src.path.endswith("/"):
                if not url_path.startswith(parsed_src.path):
                    return False
            elif url_path != parsed_src.path:
                return False
    else:
        if s.startswith("'") or "/" in s:
            return False
        try:
            parsed_src = urlsplit(f"{url_scheme}://{s}")
            src_host = (parsed_src.hostname or "").lower()
            src_port = parsed_src.port if parsed_src.port is not None else DEFAULT_PORTS[url_scheme]
        except ValueError:
            return False
        if not src_host or src_port != url_port:
            return False
    if src_host.startswith("*."):
        suffix = src_host[1:]
        return url_host.endswith(suffix) and len(url_host) > len(suffix)
    return url_host == src_host


def csp_allows(directive, url, csp=None):
    policy = CSP if csp is None else csp
    sources = policy.get(directive.lower(), policy.get("default-src", []))
    if url.startswith(("http://", "https://", "//")):
        return any(_source_allows_url(src, url) for src in sources)
    if url.lower().startswith("data:"):
        return any(src.lower() == "data:" for src in sources)
    return any(src.lower() == "'self'" for src in sources)


def dependencies(page, loads):
    seen, queue = set(), [target_of(page, u) for _, u in loads if not u.startswith(("http", "//", "data:"))]
    while queue:
        f = queue.pop()
        if f in seen or not f.is_file():
            continue
        seen.add(f)
        if f.suffix == ".css":
            for ref in re.findall(r"url\(['\"]?([^'\")]+)", f.read_text(encoding="utf-8")):
                if not ref.startswith(("http", "//", "data:")):
                    queue.append(target_of(f, ref))
    return seen


def luminance(h):
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lin = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(a, b):
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


css = (ROOT / "styles.css").read_text(encoding="utf-8")
tokens = dict(re.findall(r"--(bg|ink|muted|accent|line):\s*(#[0-9a-fA-F]{6})", css))
for key in ("ink", "muted", "accent"):
    if key not in tokens:
        fail(f"styles.css: missing --{key} token")
for fg in ("ink", "muted", "accent"):
    if fg in tokens and "bg" in tokens:
        ratio = contrast(tokens[fg], tokens["bg"])
        if ratio < 4.5:
            fail(f"contrast {fg} on bg {ratio:.2f} < 4.5 (AA body text)")

PAGE_IDS, PARSED = {}, []
for page, rel, p in [(pg, pg.relative_to(ROOT).as_posix(), Page()) for pg in PAGES]:
    src = page.read_text(encoding="utf-8")
    p.feed(src); p.close()
    if p.stack:
        fail(f"{rel}: unclosed {p.stack}")
    if p.lang != "en-GB":
        fail(f"{rel}: lang is {p.lang!r}, spec requires en-GB")
    if p.has_script:
        fail(f"{rel}: script present (noJs, CSP script-src 'none')")
    if p.has_inline_style:
        fail(f"{rel}: inline style present (CSP style-src 'self')")
    for handler in p.event_handlers:
        fail(f"{rel}: inline event handler {handler} present")
    for bad_url in p.unsafe_urls:
        fail(f"{rel}: unsafe URL scheme {bad_url!r}")
    PAGE_IDS[page.resolve()] = p.ids
    PARSED.append((page, rel, p))
    for directive, url in p.loads:
        if not csp_allows(directive, url):
            fail(f"{rel}: {url} blocked by CSP {directive}")
    for href in p.hrefs + p.srcs:
        cleaned_href = re.sub(r"[\x00-\x20]+", "", href)
        if urlsplit(cleaned_href).scheme.lower() in UNSAFE_SCHEMES:
            continue
        if href.startswith(("http://", "https://", "mailto:")):
            continue
        if href.startswith("#"):
            if href[1:] and href[1:] not in p.ids:
                fail(f"{rel}: fragment {href} has no target")
            continue
        if not resolve(page, href):
            fail(f"{rel}: broken internal link {href}")
    text = " ".join(" ".join(p.text).split())
    for w in BANNED:
        if re.search(rf"\b{re.escape(w)}\b", text, re.I):
            fail(f"{rel}: banned word {w!r}")
    weight = len(src.encode("utf-8")) + sum(f.stat().st_size for f in dependencies(page, p.loads))
    if weight > MAX_BYTES:
        fail(f"{rel}: {weight} bytes > {MAX_BYTES}")
    if rel == "index.html":
        words = len(re.findall(r"[A-Za-z0-9][\w'’.-]*", text))
        if words > WORD_BUDGET:
            fail(f"index.html: {words} words > budget {WORD_BUDGET}")
        for phrase in SITE.get("mustInclude", []):
            if not re.search(re.escape(phrase), text, re.I):
                fail(f"index.html: mustInclude {phrase!r} missing")
        if not SITE.get("allowButton", True) and "<button" in src.lower():
            fail("index.html: design says no button")
        print(f"index.html: {words} words, {weight} bytes with CSS and assets")

for page, rel, p in PARSED:
    for href in p.hrefs:
        if "#" in href and not href.startswith(("#", "http://", "https://", "mailto:")):
            frag = href.split("#", 1)[1]
            t = target_of(page, href)
            if frag and t in PAGE_IDS and frag not in PAGE_IDS[t]:
                fail(f"{rel}: {href} has no target on that page")

cname = (ROOT / "CNAME").read_text(encoding="utf-8").strip() if (ROOT / "CNAME").is_file() else ""
if cname != SITE["cname"]:
    fail(f"CNAME is {cname!r}, not {SITE['cname']!r}")

def main():
    print(f"checked {len(PAGES)} pages, {len(SITE_FILES)} site files; "
          f"contrast ink {contrast(tokens['ink'], tokens['bg']):.1f}, "
          f"muted {contrast(tokens['muted'], tokens['bg']):.1f}, "
          f"accent {contrast(tokens['accent'], tokens['bg']):.1f}")
    print("\n".join(failures) if failures else "all checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
