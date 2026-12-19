"""Offline unit tests for scripts/check_site.py security checks."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_check_site():
    spec = importlib.util.spec_from_file_location("check_site_mod", ROOT / "scripts" / "check_site.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_site_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


cs = load_check_site()


def test_repo_config_and_pages_pass():
    assert cs.failures == []


def test_parse_security_config_rejects_missing_headers_empty_or_duplicate_csp(tmp_path):
    cfg = tmp_path / "staticwebapp.config.json"
    cfg.write_text("{bad-json", encoding="utf-8")
    _, problems = cs.parse_security_config(cfg)
    assert any("invalid JSON" in p for p in problems)

    cfg.write_text(
        json.dumps(
            {
                "globalHeaders": {
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "strict-origin-when-cross-origin",
                    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
                    "Content-Security-Policy": "default-src 'none';; default-src 'none'; script-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'none'",
                }
            }
        ),
        encoding="utf-8",
    )
    _, problems = cs.parse_security_config(cfg)
    joined = " | ".join(problems)
    assert "empty CSP directive" in joined
    assert "duplicate CSP directive" in joined
    assert "x-frame-options" in joined
    assert "object-src" in joined


def test_csp_allows_port_normalization_and_scheme_enforcement():
    policy = {"script-src": ["https://cdn.example.com:443/assets/"], "img-src": ["https://cdn.example.com:8443/"]}
    assert cs.csp_allows("script-src", "https://cdn.example.com/assets/app.js", csp=policy)
    assert not cs.csp_allows("script-src", "http://cdn.example.com/assets/app.js", csp=policy)
    assert not cs.csp_allows("script-src", "https://cdn.example.com:8443/assets/app.js", csp=policy)
    assert cs.csp_allows("img-src", "https://cdn.example.com:8443/logo.svg", csp=policy)
    assert not cs.csp_allows("img-src", "https://cdn.example.com/logo.svg", csp=policy)


def test_page_flags_inline_handlers_and_javascript_urls():
    p = cs.Page()
    p.feed('<html lang="en-GB"><body><main><a href="javascript:alert(1)" onclick="x()">hi</a></main></body></html>')
    p.close()
    assert p.event_handlers == ["<a onclick>"]
    assert p.unsafe_urls == ["javascript:alert(1)"]


def test_resolve_blocks_path_traversal_outside_root(tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("x", encoding="utf-8")
    site_root = tmp_path / "site"
    site_root.mkdir()
    page = site_root / "index.html"
    page.write_text("ok", encoding="utf-8")
    assert cs.resolve(page, "../secret.txt", root=site_root.resolve()) is None
    assert cs.resolve(page, "index.html", root=site_root.resolve()) == page.resolve()
