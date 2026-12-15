"""Opt-in Playwright tests using only synthetic pages and a temporary profile."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import scrape_twinmind_memories as scraper


APP = """
<button aria-label="Expand sidebar" onclick="notes.hidden=false">Menu</button>
<button hidden id="notes" onclick="listing.hidden=false">Notes</button>
<div hidden id="listing">
  <ul>
    <li><button aria-selected="true">Today</button></li>
    <li><button onclick="setTimeout(older, 250)">Yesterday</button></li>
  </ul>
  <div class="size-full"><div><ul id="rows">
    <li class="mb-4"><a href="/m/first">Standup</a></li>
  </ul></div></div>
</div>
<main hidden id="details">
  <button id="tab-summary" aria-controls="panel" onclick="showTab(this)">Summary</button>
  <button role="tab" aria-controls="panel" onclick="showTab(this)">Transcript</button>
  <button id="tab-notes" aria-controls="panel" onclick="showTab(this)">Notes</button>
  <div id="panel"></div>
</main>
<script>
// Keep test data off the operating system clipboard.
let copied = "";
Object.defineProperty(navigator, "clipboard", {value: {
  writeText: async value => { copied = value; },
  readText: async () => copied,
}});
function older() {
  rows.innerHTML = '<li data-memory-id="second"><a href="/m/second">Planning</a></li>';
}
rows.onclick = event => {
  event.preventDefault();
  history.pushState({}, "", event.target.href);
  listing.hidden = true;
  details.hidden = false;
};
onpopstate = () => { listing.hidden = false; details.hidden = true; };
function showTab(tab) {
  panel.textContent = tab.innerText === "Notes" ? "" : tab.innerText + location.pathname;
  if (tab.innerText === "Summary") {
    const button = document.createElement("button");
    button.textContent = "Copy Summary";
    button.onclick = () => navigator.clipboard.writeText("Copied Summary" + location.pathname);
    panel.append(button);
  } else if (tab.innerText === "Transcript") {
    panel.insertAdjacentHTML("beforeend", "<button>Settings</button><div hidden>Hidden</div>");
  }
}
</script>
"""


@unittest.skipUnless(os.environ.get("TWINMIND_BROWSER_TESTS") == "1", "opt-in Chrome test")
class BrowserTests(unittest.TestCase):
    def test_crawl_collapsed_dates_and_late_rows_until_exhausted(self):
        _, timeout, sync_playwright = scraper.import_playwright()
        html = """
        <div class="size-full" style="height:65px; overflow:auto"><div><ul id="dates">
          <li class="mb-4"><button class="w-full text-left">Today</button></li>
          <li class="mb-4"><button class="w-full text-left">Yesterday</button></li>
        </ul></div></div>
        <script>
        const slugs = [["one", "two"], ["one", "three"], ["four"]];
        const list = document.querySelector(".size-full");
        const dates = document.getElementById("dates");
        list.onscroll = () => {
          if (dates.children.length === 2) {
            dates.insertAdjacentHTML("beforeend",
              '<li class="mb-4"><button class="w-full text-left">Yesterday</button></li>');
            dates.querySelector("ul").insertAdjacentHTML("beforeend",
              '<li data-slug="later">Standup</li>');
          }
        };
        dates.onclick = e => {
          if (e.target.tagName === "BUTTON") {
            const group = e.target.parentElement;
            const index = Array.from(dates.children).indexOf(group);
            const children = slugs[index].map(s =>
                '<li data-slug="' + s + '" style="height:60px">Standup</li>').join("");
            setTimeout(() => group.insertAdjacentHTML("beforeend",
              "<div><ul>" + children + "</ul></div>"), 100);
          } else {
            history.pushState({}, "", "/m/" + e.target.dataset.slug);
            list.hidden = true;
          }
        };
        onpopstate = () => { list.hidden = false; };
        </script>
        """
        with sync_playwright() as playwright, tempfile.TemporaryDirectory() as tmp:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
            scraper.open_memories(page, timeout)
            root = Path(tmp)
            with (
                scraper.open_memory_database(root / "queue.db") as db,
                redirect_stdout(io.StringIO()),
                patch.object(scraper, "copy_section_text", side_effect=lambda page, *args: page.url),
            ):
                written = []
                scraper.scrape_date_groups(page, db, set(), root, False, None, False, written)
                self.assertEqual(len(written), 5)
                self.assertEqual(
                    {path.read_text(encoding="utf-8").split("/m/")[1].splitlines()[0]
                     for path in written},
                    {"one", "two", "three", "four", "later"},
                )
                self.assertEqual(scraper.pending_memories(db), [])
            browser.close()

    def test_limit_leaves_discovered_links_for_a_fresh_browser_page(self):
        _, _, sync_playwright = scraper.import_playwright()
        html = """
          <ul>
            <li><a href="/m/one">One</a></li>
            <li><a href="/m/two?from=list">Two</a></li>
            <li><a href="/m/two#summary">Duplicate</a></li>
          </ul>
        """
        with sync_playwright() as playwright, tempfile.TemporaryDirectory() as tmp:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            browser_context = browser.new_context()
            detail = APP.replace('<main hidden id="details">', '<main id="details">')
            browser_context.route("**/*", lambda route: route.fulfill(
                content_type="text/html", body=html if route.request.url.endswith("/") else detail
            ))
            page = browser_context.new_page()
            page.goto(scraper.APP_ORIGIN)
            root = Path(tmp)
            with scraper.open_memory_database(root / "queue.db") as db, redirect_stdout(io.StringIO()):
                written = []
                scraper.scrape_visible_items(page, db, set(), root, False, 1, False, written)
                self.assertEqual(written, [root / "One.md"])
                self.assertEqual(scraper.pending_memories(db), [(scraper.APP_ORIGIN + "/m/two", "Two")])
            page.close()
            with scraper.open_memory_database(root / "queue.db") as db, redirect_stdout(io.StringIO()):
                crawler = scraper.MemoryCrawler(db, root, limit=1)
                crawler.resume(browser_context.new_page())
                self.assertEqual(crawler.written, [root / "Two.md"])
                self.assertIn("Transcript/m/two", crawler.written[0].read_text(encoding="utf-8"))
                self.assertEqual(scraper.pending_memories(db), [])
            browser.close()

    def test_grouped_memories_and_empty_notes(self):
        _, _, sync_playwright = scraper.import_playwright()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.set_content("""
                <div class="size-full"><div><ul>
                  <li class="mb-4"><button class="w-full text-left">Today</button>
                    <div><ul>
                      <li><div><h3>One</h3></div></li>
                      <li><div><h3>Two</h3></div></li>
                    </ul></div>
                  </li>
                  <li class="mb-4"><button class="w-full text-left">Earlier</button></li>
                </ul></div></div>
                <button id="tab-notes" aria-controls="notes">Notes</button>
                <div id="notes" role="tabpanel">
                  <p class="select-none pointer-events-none">Click Edit to start your notes</p>
                </div>
            """)
            rows = page.locator(scraper.MEMORY_ITEM_SELECTOR)
            self.assertEqual(rows.all_inner_texts(), ["One", "Two"])
            self.assertEqual(scraper.copy_section_text(page, scraper.SECTIONS[2]), "")
            page.locator("#notes").evaluate("el => el.innerHTML = '<p>Real note</p>'")
            self.assertEqual(scraper.copy_section_text(page, scraper.SECTIONS[2]), "Real note")
            browser.close()

    def test_navigation_export_and_resume(self):
        _, timeout, sync_playwright = scraper.import_playwright()
        with sync_playwright() as playwright, tempfile.TemporaryDirectory() as tmp:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(
                content_type="text/html", body="<button>Sign in</button>"
            ))
            with self.assertRaisesRegex(RuntimeError, "--login"):
                scraper.ensure_app_session(page, timeout)
            page.unroute("**/*")
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=APP))
            scraper.open_memories(page, timeout)
            root = Path(tmp)
            with scraper.open_memory_database(root / "ledger.db") as db, redirect_stdout(io.StringIO()):
                written = []
                scraper.scrape_date_groups(page, db, set(), root, False, 2, False, written)
                self.assertEqual([p.stem for p in written], ["Standup", "Planning"])
                for path, slug in zip(written, ["first", "second"]):
                    content = path.read_text(encoding="utf-8")
                    self.assertIn(f"## Summary\n\nCopied Summary/m/{slug}", content)
                    self.assertIn(f"## Transcript\n\nTranscript/m/{slug}", content)
                    self.assertIn("## Notes\n\n_No content copied._", content)
                    self.assertNotIn("Settings", content)
                    self.assertNotIn("Hidden", content)
                    self.assertTrue(scraper.was_successfully_downloaded(
                        db, f"{scraper.APP_ORIGIN}/m/{slug}"
                    ))
                again = []
                scraper.scrape_visible_items(page, db, set(), root, False, 1, False, again)
                self.assertEqual(again, [])
                self.assertEqual(len(list(root.glob("*.md"))), 2)
            page.set_content("""
                <div style="overflow:auto; height:100px">
                  <ul style="height:400px"><li><a href="/m/test">One</a></li></ul>
                </div>
            """)
            self.assertTrue(scraper.scroll_memory_list(page))
            scraper.reset_memory_list_scroll(page)
            self.assertEqual(page.locator("div").evaluate("el => el.scrollTop"), 0)
            browser.close()
