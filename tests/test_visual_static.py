from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


def require(fragment: str, source: str, description: str) -> None:
    if fragment not in source:
        raise AssertionError(f"missing {description}: {fragment}")


def test_dashboard_visual_layers_are_present() -> None:
    require("--bg-card:", HTML, "card surface color token")
    require("--bg-soft:", HTML, "soft surface color token")
    require(".kpi-grid", HTML, "top KPI summary strip")
    require(".target-bar", HTML, "target quick-filter pills bar")
    require(".chart-legend", HTML, "external interactive chart legend")
    require(".chart-tooltip", HTML, "chart hover crosshair tooltip")
    require(".node-card::before", HTML, "node accent layer")
    require(".target-row.selected", HTML, "selected target row state")
    require("baseCanvas: document.createElement(\"canvas\")", HTML, "offscreen base canvas cache")


def test_readme_includes_dashboard_screenshot() -> None:
    require("![kkProbe dashboard](docs/dashboard.png)", README, "dashboard screenshot markdown")
    screenshot = ROOT / "docs" / "dashboard.png"
    if not screenshot.exists():
        raise AssertionError("missing docs/dashboard.png")
    if screenshot.stat().st_size < 50_000:
        raise AssertionError("dashboard screenshot is unexpectedly small")


if __name__ == "__main__":
    test_dashboard_visual_layers_are_present()
    test_readme_includes_dashboard_screenshot()
