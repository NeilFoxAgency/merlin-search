"""Regression tests for worker/fetch_contacts.py pure functions.

Run:  pip install -r worker/requirements.txt pytest
      python -m pytest worker/ -q

No network or browser is required: only the pure extraction, parsing,
and classification helpers are exercised. The 2026-12-17 cases cover two
confirmed defects:

- deobfuscate_emails fabricated addresses from ordinary prose
  ("email at all dot com" -> email@all.com) and mangled real obfuscated
  addresses ("john dot smith at example dot com" -> smith@example.com,
  "reach me at john dot smith at example dot com" -> me@john.smith).
- is_challenge_page flagged any page containing Cloudflare artifact
  strings ("cf-challenge", "cdn-cgi/challenge-platform") or the common
  phrase "just a moment" as an access-control interstitial, recording
  false "website_unavailable" failures for legitimate pages.
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import fetch_contacts as fc


# ---------------------------------------------------------------------------
# deobfuscate_emails / extract_deobfuscated_emails
# ---------------------------------------------------------------------------

class TestDeobfuscate:
    def test_bracket_form(self):
        assert "info@example.com" in fc.deobfuscate_emails(
            "write to info [at] example [dot] com")

    def test_paren_form(self):
        assert "john@acme.io" in fc.deobfuscate_emails("john(at)acme(dot)io")

    def test_simple_word_form(self):
        assert "jane@example.com" in fc.deobfuscate_emails(
            "jane at example dot com")

    def test_dotted_local_part(self):
        # Regression: the old regex produced smith@example.com, losing the
        # dotted local part.
        assert "john.smith@example.com" in fc.deobfuscate_emails(
            "john dot smith at example dot com")

    def test_multi_at_recovers_real_address(self):
        # Regression: the old regex produced me@john.smith, fabricating an
        # address and consuming the real one.
        out = fc.deobfuscate_emails(
            "reach me at john dot smith at example dot com")
        assert "john.smith@example.com" in out
        assert "me@john.smith" not in out

    def test_prose_not_rewritten(self):
        # Regression: fabricated email@all.com from ordinary prose.
        text = "send us an email at all dot com today"
        assert fc.deobfuscate_emails(text) == text

    def test_plain_prose_untouched(self):
        for text in (
            "look at this photo",
            "meet at noon",
            "we are good at chess",
            "arrive at 5pm sharp",
        ):
            assert fc.deobfuscate_emails(text) == text

    def test_prose_local_stopword_not_rewritten(self):
        text = "contact us at our office"
        assert fc.deobfuscate_emails(text) == text

    def test_multi_level_tld(self):
        assert "info@acme.co.uk" in fc.deobfuscate_emails(
            "info at acme dot co dot uk")

    def test_unknown_tld_fails_safe(self):
        text = "jane at example dot zzz"
        assert fc.deobfuscate_emails(text) == text

    def test_html_entities(self):
        assert "info@example.com" in fc.deobfuscate_emails(
            "info &#91;at&#93; example &#91;dot&#93; com")

    def test_real_local_parts_not_blocked(self):
        # Role inboxes are flagged downstream, but they are real published
        # addresses and must still be recovered here.
        assert "sales@acme.com" in fc.deobfuscate_emails(
            "sales at acme dot com")
        assert "hello@acme.dev" in fc.deobfuscate_emails(
            "hello at acme dot dev")

    def test_wrapper_only_returns_new_addresses(self):
        text = "see jane@example.com or john dot doe at example dot com"
        exact = set(fc.extract_exact_emails(text))
        assert exact == {"jane@example.com"}
        assert fc.extract_deobfuscated_emails(text, exact) == [
            "john.doe@example.com"]


# ---------------------------------------------------------------------------
# extract_exact_emails
# ---------------------------------------------------------------------------

class TestExtractExact:
    def test_lowercase_and_dedupe(self):
        assert fc.extract_exact_emails("Info@Example.com, info@example.com") == [
            "info@example.com"]

    def test_strips_trailing_punctuation(self):
        assert fc.extract_exact_emails("mail x@y.io.") == ["x@y.io"]

    def test_unquotes_url_encoding(self):
        assert fc.extract_exact_emails("mailto:%20jane@acme.io?s=x") == [
            "jane@acme.io"]

    def test_rejects_invalid(self):
        assert fc.extract_exact_emails("a@@b.com") == []


# ---------------------------------------------------------------------------
# is_challenge_page
# ---------------------------------------------------------------------------

def _page(body: str, title: str = "", pad: int = 0) -> str:
    return (f"<html><head><title>{title}</title></head>"
            f"<body>{body}{'x' * pad}</body></html>")


class TestChallengePage:
    def test_title_marker(self):
        assert fc.is_challenge_page(_page("...", title="Just a moment..."))

    def test_checking_browser_sentence(self):
        assert fc.is_challenge_page(_page(
            "Checking your browser before accessing example.com", pad=20000))

    def test_small_bare_interstitial(self):
        assert fc.is_challenge_page(_page("<div class='cf-challenge'></div>"))

    def test_empty(self):
        assert not fc.is_challenge_page("")

    def test_cf_artifact_on_normal_page_not_challenge(self):
        # Regression: Cloudflare injects /cdn-cgi/challenge-platform scripts
        # into ordinary pages; a content-rich page must not be misread as
        # an interstitial.
        body = ("<p>Welcome to our store, we sell ergonomic chairs and "
                "standing desks across the country.</p>" * 30
                + "<script src='/cdn-cgi/challenge-platform/h/g/scripts.js'>"
                "</script>")
        assert not fc.is_challenge_page(_page(body, title="Acme Chairs"))

    def test_cf_challenge_token_on_normal_page_not_challenge(self):
        body = ("<p>Our team is here to help you pick the right plan for "
                "your business needs.</p>" * 30
                + "<script>window.tok = 'cf-challenge-widget-abc';</script>")
        assert not fc.is_challenge_page(_page(body, title="Plans"))

    def test_just_a_moment_prose_not_challenge(self):
        # Regression: common English phrase in a long article.
        body = ("<p>Hang on just a moment while we walk through the setup "
                "steps for your new account.</p>" * 40)
        assert not fc.is_challenge_page(_page(body, title="Getting started"))

    def test_small_contact_page_with_recaptcha_not_challenge(self):
        body = ("<p>Contact our support team for help with your order, "
                "returns, warranty claims, or account questions and we "
                "will get back to you within one business day.</p>" * 8
                + "<div class='g-recaptcha' data-sitekey='abc'></div>")
        assert not fc.is_challenge_page(_page(body, title="Contact us"))


# ---------------------------------------------------------------------------
# cfemail_decode
# ---------------------------------------------------------------------------

class TestCfemail:
    def test_round_trip(self):
        key = 0x5F
        addr = "jane@example.com"
        enc = bytes([key]) + bytes([b ^ key for b in addr.encode()])
        assert fc.cfemail_decode(enc.hex()) == addr

    def test_invalid_hex(self):
        assert fc.cfemail_decode("zzzz") is None

    def test_garbage_payload(self):
        key = 0xFF
        enc = bytes([key]) + bytes([b ^ key for b in b"not-an-email"])
        assert fc.cfemail_decode(enc.hex()) is None


# ---------------------------------------------------------------------------
# Small classifiers
# ---------------------------------------------------------------------------

class TestClassifiers:
    def test_looks_valid(self):
        assert fc._looks_valid("a@b.co")
        assert not fc._looks_valid("a@@b.co")
        assert not fc._looks_valid("@b.co")
        assert not fc._looks_valid("a@bco")

    def test_is_role_inbox(self):
        assert fc.is_role_inbox("info@acme.com")
        assert fc.is_role_inbox("Support@acme.com")
        assert not fc.is_role_inbox("jane@acme.com")

    def test_classify_page_type(self):
        assert fc.classify_page_type("https://a.com/") == "home"
        assert fc.classify_page_type("https://a.com/contact-us") == "contact"
        assert fc.classify_page_type("https://a.com/our-team") == "team"
        assert fc.classify_page_type("https://a.com/blog/post-1") == "other"

    def test_looks_like_person_name(self):
        assert fc.looks_like_person_name("Jane Smith")
        assert not fc.looks_like_person_name("Art Director")
        assert not fc.looks_like_person_name("Presbyterian University")

    def test_company_name_matches_domain(self):
        assert fc.company_name_matches_domain("Acme Tools", "https://acmetools.com/")
        assert not fc.company_name_matches_domain("Acme Tools", "https://other.io/")

    def test_short_brand_name_matches(self):
        # Iteration-2 fix: short names have no >=4-char tokens.
        assert fc.company_name_matches_domain("AWE", "https://awe.design/")

    def test_website_variants(self):
        assert fc.website_variants("example.com") == [
            "https://example.com", "https://www.example.com"]
        assert fc.website_variants("https://www.example.com") == [
            "https://www.example.com", "https://example.com"]

    def test_context_snippet(self):
        snip = fc.context_snippet(
            "please write to jane@acme.com for details", "jane@acme.com")
        assert "jane@acme.com" in snip


# ---------------------------------------------------------------------------
# Name and form extraction on synthetic HTML
# ---------------------------------------------------------------------------

class TestHtmlExtraction:
    def test_mailto_name_label(self):
        html = "<a href='mailto:jane@acme.com'>Jane Smith</a>"
        assert fc.mailto_hits(html) == [{"email": "jane@acme.com",
                                         "name": "Jane Smith"}]

    def test_mailto_junk_label_not_a_name(self):
        html = "<a href='mailto:info@acme.com'>Email Us</a>"
        assert fc.mailto_hits(html) == [{"email": "info@acme.com",
                                         "name": None}]

    def test_detect_contact_form(self):
        html = ("<form action='/contact' method='post'>"
                "<input name='email' type='email'>"
                "<textarea name='message'></textarea>"
                "<div class='g-recaptcha' data-sitekey='x'></div></form>")
        forms = fc.detect_contact_forms("https://a.com/contact", html)
        assert len(forms) == 1
        assert forms[0]["captcha_protected"] is True
        assert forms[0]["method"] == "POST"

    def test_search_form_not_contact(self):
        html = ("<form action='/search'><input name='q' type='search'>"
                "</form>")
        assert fc.detect_contact_forms("https://a.com/", html) == []

    def test_hidden_fields_ignored(self):
        html = ("<form action='/x'><input name='email' type='hidden'>"
                "<input name='q'></form>")
        assert fc.detect_contact_forms("https://a.com/", html) == []


# ---------------------------------------------------------------------------
# associate_contacts: the pattern-guess hard line
# ---------------------------------------------------------------------------

class TestAssociateContacts:
    HOME = "https://acme.com/"

    def test_named_person_with_published_email(self):
        html = ("<html><body><p>Jane Smith</p><p>Founder</p>"
                "<a href='mailto:jane@acme.com'>Jane Smith</a></body></html>")
        people, emails, roles, candidates = fc.associate_contacts(
            self.HOME, html, self.HOME)
        assert any(p["name"] == "Jane Smith" and p["email"] == "jane@acme.com"
                   for p in people)
        assert candidates == []

    def test_pattern_guesses_quarantined(self):
        # Named person with NO published email: guesses go to
        # email_candidates only, never to people[] or emails[].
        html = ("<html><body><p>Jane Smith</p><p>Founder</p>"
                "</body></html>")
        people, emails, roles, candidates = fc.associate_contacts(
            self.HOME, html, self.HOME)
        assert people == []
        assert all(c["pattern_guessed"] for c in candidates)
        assert all(c["confidence"] == "candidate" for c in candidates)
        addresses = {c["address"] for c in candidates}
        assert "jane.smith@acme.com" in addresses
        # Hard line: guessed addresses never leak into the findings.
        assert all(not e["address"].endswith("smith@acme.com")
                   for e in emails)

    def test_role_inbox_not_a_person(self):
        html = ("<html><body><a href='mailto:info@acme.com'>Email Us</a>"
                "</body></html>")
        people, emails, roles, candidates = fc.associate_contacts(
            self.HOME, html, self.HOME)
        assert people == []
        assert "info@acme.com" in roles

    def test_third_party_emails_excluded(self):
        html = ("<html><body><p>reach jane@acme.com or bob@other.io</p>"
                "</body></html>")
        _, emails, _, _ = fc.associate_contacts(self.HOME, html, self.HOME)
        assert {e["address"] for e in emails} == {"jane@acme.com"}

    def test_guess_email_candidates_patterns(self):
        guesses = fc.guess_email_candidates("Jane Smith", "acme.com")
        assert guesses == [
            "jane@acme.com", "jane.smith@acme.com", "j.smith@acme.com",
            "janes@acme.com", "smith@acme.com", "jane_smith@acme.com",
        ]

    def test_guess_email_candidates_rejects_non_people(self):
        assert fc.guess_email_candidates("Art Director", "acme.com") == []
        assert fc.guess_email_candidates("Madonna", "acme.com") == []


# ---------------------------------------------------------------------------
# robots.txt enforcement (pre-fetch, every live URL)
# ---------------------------------------------------------------------------
#
# These tests pin the worker's documented hard line: "robots.txt is honored
# for every live URL fetched." A real local HTTP server is spun up and its
# request log is the ground truth for what the worker actually fetched.
#
# Covered behavior:
# 1. When robots.txt disallows the homepage, the homepage is never fetched
#    and the result is status="error" / reason="robots_disallowed".
# 2. Directly probed contact endpoints (/contact, ...) are checked against
#    robots.txt before fetching; disallowed endpoints are skipped.
# 3. robots.txt is fetched once per origin no matter how many page URLs are
#    checked (the checks are cheap; the fetch is not repeated).
# 4. A normal allowed site still extracts a named contact end-to-end
#    (guards against the pre-fetch checks breaking the happy path).
#
# No network beyond 127.0.0.1 is required: the Wayback fallback is stubbed
# out (it would otherwise reach archive.org) and the identity gates are
# neutralized (a 127.0.0.1 host can never contain company-name tokens);
# neither is under test here.

_ROBOTS_FILLER = ("lorem ipsum dolor sit amet consectetur adipiscing elit "
                  "sed do eiusmod tempor ") * 12

_WAYBACK_FAILURE = {
    "ok": False,
    "html": None,
    "reason": "no_archive_copy",
    "status": None,
    "source_type": "archived",
    "snapshot_date": None,
}


class _RobotsSite:
    """A local website with a configurable robots.txt and page map.

    `requests` records the path of every HTTP request the worker makes; it
    is the ground truth for fetch-ordering assertions.
    """

    def __init__(self, robots: str, pages: dict | None = None,
                 default_html: str | None = None):
        self.robots = robots
        self.pages = dict(pages or {})
        self.default_html = default_html or self.page_html()
        self.requests: list = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - stdlib hook name
                site.requests.append(self.path)
                if self.path == "/robots.txt":
                    body, ctype = site.robots, "text/plain"
                else:
                    body = site.pages.get(self.path, site.default_html)
                    ctype = "text/html"
                payload = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):  # keep test output quiet
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True)

    @staticmethod
    def page_html(extra_body: str = "") -> str:
        return ("<html><head><title>Acme Widgets</title></head><body>"
                f"<p>{_ROBOTS_FILLER}</p>{extra_body}</body></html>")

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _run_discovery(site: _RobotsSite) -> dict:
    session = fc.Session(impersonate="chrome")
    try:
        with mock.patch.object(fc, "wayback_fetch",
                               return_value=_WAYBACK_FAILURE), \
                mock.patch.object(fc, "company_name_matches_domain",
                                  return_value=True), \
                mock.patch.object(fc, "identity_matches_content",
                                  return_value=True):
            return fc.discover_one(
                company_domain="acme-widgets.test",
                company_name="Acme Widgets",
                website=site.url,
                session=session,
                user_agent=fc.UA_PROFILES[0]["headers"]["User-Agent"],
            )
    finally:
        session.close()


class TestRobotsEnforcement:
    def test_homepage_never_fetched_when_robots_disallows_all(self):
        """robots.txt must be consulted BEFORE the first page fetch."""
        with _RobotsSite(robots="User-agent: *\nDisallow: /\n") as site:
            result = _run_discovery(site)
            assert result["status"] == "error"
            assert result["reason"] == "robots_disallowed"
            assert result["pages_fetched"] == 0
            # Only robots.txt may be requested; the homepage must not be.
            assert "/robots.txt" in site.requests
            assert "/" not in site.requests

    def test_probed_endpoints_respect_robots(self):
        """Directly probed endpoints (/contact, ...) honor robots.txt."""
        with _RobotsSite(
                robots="User-agent: *\nDisallow: /contact\n") as site:
            result = _run_discovery(site)
            assert result["status"] in ("found", "not_found", "error")
            # The disallowed endpoint family must never be fetched...
            assert "/contact" not in site.requests
            assert "/contact-us" not in site.requests
            assert "/contactus" not in site.requests
            # ...while allowed probes and the homepage still are.
            assert "/" in site.requests
            assert "/about" in site.requests

    def test_robots_txt_fetched_once_per_origin(self):
        """Many URL checks cost exactly one robots.txt fetch."""
        home = _RobotsSite.page_html('<a href="/contact">Contact us</a>')
        with _RobotsSite(robots="User-agent: *\nAllow: /\n",
                         pages={"/": home}) as site:
            _run_discovery(site)
            # Homepage + probed endpoints + the discovered /contact link all
            # trigger robots checks; the file itself must be fetched once.
            assert len(site.requests) > 2
            assert site.requests.count("/robots.txt") == 1

    def test_named_contact_still_extracted_when_allowed(self):
        """Happy path: an allowed site with a titled person + mailto works."""
        home = _RobotsSite.page_html(
            "<p>Jane Smith</p><p>Founder</p>"
            '<a href="mailto:jane@127.0.0.1">Jane Smith</a>')
        with _RobotsSite(robots="User-agent: *\nAllow: /\n",
                         pages={"/": home}) as site:
            result = _run_discovery(site)
            assert result["status"] == "found"
            jane = next(
                p for p in result["people"] if p["name"] == "Jane Smith")
            assert jane["email"] == "jane@127.0.0.1"
