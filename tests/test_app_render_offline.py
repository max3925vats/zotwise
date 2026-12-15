"""The rendered-app harness reaches no network: the page it hands Chrome links no web font, and Chrome is started
with every host name unresolvable, so nothing the page might load leaves the machine. These need no Chrome."""

from pathlib import Path

from app_render import APP, chrome_command, page_for_chrome


def test_the_page_handed_to_chrome_links_no_web_font() -> None:
    html = APP.read_text(encoding="utf-8")
    # The app itself asks for no font host either: it uses the system font stack.
    assert "fonts.googleapis.com" not in html and "fonts.gstatic.com" not in html
    page = page_for_chrome(html, "<script></script>")
    assert "fonts.googleapis.com" not in page and "fonts.gstatic.com" not in page
    assert "<script></script>" in page


def test_chrome_resolves_no_host_name(tmp_path: Path) -> None:
    args = chrome_command("chrome", tmp_path, tmp_path / "index.html")
    assert "--host-resolver-rules=MAP * ~NOTFOUND" in args
    assert args[-1] == (tmp_path / "index.html").as_uri()
