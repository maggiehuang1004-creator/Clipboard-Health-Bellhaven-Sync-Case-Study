import unittest

from bellhaven_sync import scraper

BASE = "https://site.test"


def detail(name, street, city_line, offerings=("Assisted Living",), admin="Pat Doe", phone="(555) 010-0000"):
    badges = "".join(f'<span class="badge">{o}</span>' for o in offerings)
    return f"""<!doctype html><html><head><title>{name}</title><style>h1 {{ color: red }}</style></head><body>
    <header><a class="logo" href="/">Home</a><nav><a href="/communities">Our Communities</a></nav></header>
    <div class="wrap"><h1>{name}</h1><dl class="detail">
      <dt>Address</dt><dd>{street}<br>{city_line}</dd>
      <dt>Care Offerings</dt><dd>{badges}</dd>
      <dt>Administrator</dt><dd>{admin}</dd>
      <dt>Phone</dt><dd>{phone}</dd>
    </dl><p><a href="/communities">&larr; Back</a></p></div></body></html>"""


def directory(cards, total, page, pages):
    items = "".join(f'<div class="card"><h3><a href="/communities/{slug}">{slug}</a></h3></div>' for slug in cards)
    nxt = f'<a href="/communities?page={page + 1}">Next</a>' if page < pages else ""
    return (f"<html><body><h1>Our Communities</h1><p>Page {page} of {pages} &middot; {total} communities listed</p>"
            f"{items}<div class='pager'>{nxt}</div></body></html>")


def site():
    return {
        "/": '<html><body><p>Today we proudly serve 3 communities.</p><a href="/communities">dir</a>'
             '<a href="/communities/hidden-gem">new</a><a href="https://elsewhere.test/x">off-site</a>'
             '<a href="/api/docs">api</a><a href="/style.css">css</a></body></html>',
        "/communities": directory(["alpha"], 2, 1, 2),
        "/communities?page=2": directory(["beta"], 2, 2, 2),
        "/communities/alpha": detail("Alpha House", "1 First St", "Akron, OH 44313"),
        "/communities/beta": detail("Beta Rehabilitation &amp; Nursing", "2 Second Ave", "New Carlisle, OH 45344",
                                    offerings=("Short-Term Rehabilitation &amp; Nursing",)),
        "/communities/hidden-gem": detail("Hidden Gem", "3 Third Rd", "Findlay, OH 45840",
                                          offerings=("Assisted Living", "Memory Support")),
    }


def fetcher(pages, log=None):
    def fetch(url):
        path = url[len(BASE):] or "/"
        if log is not None:
            log.append(path)
        return pages.get(path)
    return fetch


class ParseTests(unittest.TestCase):
    def test_parses_every_field(self):
        html = detail("Bellhaven Rehabilitation &amp; Nursing of Grove City", "3985 Broadway", "Grove City, OH 43123",
                      offerings=("Assisted Living", "Memory Support"), admin="Marie Vogel", phone="(614) 555-7729")
        loc = scraper.parse_community(html, BASE + "/communities/x", "x")
        self.assertEqual(loc.name, "Bellhaven Rehabilitation & Nursing of Grove City")
        self.assertEqual((loc.street, loc.city, loc.state, loc.zip), ("3985 Broadway", "Grove City", "OH", "43123"))
        self.assertEqual(loc.care_offerings, ["Assisted Living", "Memory Support"])
        self.assertEqual((loc.administrator, loc.phone), ("Marie Vogel", "(614) 555-7729"))

    def test_page_without_an_address_is_an_error_not_a_skip(self):
        broken = "<html><body><h1>Somewhere</h1><p>Coming soon</p></body></html>"
        with self.assertRaises(scraper.ScrapeError):
            scraper.parse_community(broken, BASE + "/communities/x", "x")

    def test_unreadable_city_line_is_an_error(self):
        with self.assertRaises(scraper.ScrapeError):
            scraper.parse_community(detail("X", "1 A St", "Somewhere in Ohio"), BASE + "/communities/x", "x")


class CrawlTests(unittest.TestCase):
    def test_follows_pagination_and_finds_pages_outside_the_directory(self):
        log = []
        snap = scraper.crawl(BASE, fetcher=fetcher(site(), log), delay=0)
        self.assertEqual([loc.slug for loc in snap.locations], ["alpha", "beta", "hidden-gem"])
        self.assertEqual(snap.directory_claimed, 2)
        self.assertEqual(snap.homepage_claimed, 3)
        hidden = next(loc for loc in snap.locations if loc.slug == "hidden-gem")
        self.assertEqual(hidden.found_via, ["/"])
        self.assertTrue(any("Hidden Gem" in w for w in snap.warnings))
        # stays on the site and away from the API and assets
        self.assertFalse([p for p in log if p.startswith(("/api", "/style")) or "elsewhere" in p])

    def test_missing_directory_page_aborts(self):
        pages = site()
        del pages["/communities?page=2"]   # directory claims 2 but only 1 can be found
        with self.assertRaises(scraper.ScrapeError):
            scraper.crawl(BASE, fetcher=fetcher(pages), delay=0)

    def test_linked_community_that_fails_to_load_aborts(self):
        pages = site()
        del pages["/communities/beta"]
        with self.assertRaises(scraper.ScrapeError):
            scraper.crawl(BASE, fetcher=fetcher(pages), delay=0)

    def test_link_loop_is_capped(self):
        class Endless(dict):
            def get(self, path, default=None):
                number = int(path.split("=")[1]) if "=" in path else 0
                return f'<html><body><a href="/communities?page={number + 1}">next</a></body></html>'
        with self.assertRaises(scraper.ScrapeError):
            scraper.crawl(BASE, fetcher=fetcher(Endless()), delay=0, max_pages=25)


if __name__ == "__main__":
    unittest.main()
