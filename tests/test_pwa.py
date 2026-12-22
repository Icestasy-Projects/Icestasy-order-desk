import json
import pathlib

STATIC = pathlib.Path(__file__).resolve().parent.parent / "static"
TEMPLATES = pathlib.Path(__file__).resolve().parent.parent / "templates"


def test_manifest_is_installable_and_icons_exist():
    m = json.loads((STATIC / "manifest.webmanifest").read_text())
    assert m["display"] == "standalone"
    assert m["start_url"].startswith("/")
    sizes = {i["sizes"] for i in m["icons"]}
    assert {"192x192", "512x512"} <= sizes
    for icon in m["icons"]:
        assert (STATIC / pathlib.Path(icon["src"]).name).exists()


def test_pages_link_the_manifest():
    for page in ("index.html", "dashboard.html", "login.html"):
        assert "/static/manifest.webmanifest" in (TEMPLATES / page).read_text()
