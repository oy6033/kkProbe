from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


def require(fragment: str, source: str, description: str) -> None:
    if fragment not in source:
        raise AssertionError(f"missing {description}: {fragment}")


def test_dashboard_visual_layers_are_present() -> None:
    require('html[data-theme="dark"]', HTML, "dark theme token block")
    require('html[data-theme="light"]', HTML, "light theme token block")
    require('id="themeToggleBtn"', HTML, "theme toggle button")
    require("function toggleTheme()", HTML, "theme switcher function")
    require(".sidebar", HTML, "left sidebar navigation rail")
    require(".stat-strip", HTML, "borderless KPI stat strip")
    require(".node-table", HTML, "unified node comparison table")
    require(".chart-legend", HTML, "interactive chart legend")
    require(".chart-tooltip", HTML, "chart hover crosshair tooltip")
    require("function niceYAxis", HTML, "rounded Y-axis tick generator")
    require('baseCanvas: document.createElement("canvas")', HTML, "offscreen base canvas cache")


def test_readme_includes_dashboard_screenshots() -> None:
    require("![kkProbe dashboard](docs/dashboard.png)", README, "dark dashboard screenshot markdown")
    require("![kkProbe dashboard light](docs/dashboard-light.png)", README, "light dashboard screenshot markdown")
    for name in ("dashboard.png", "dashboard-light.png"):
        screenshot = ROOT / "docs" / name
        if not screenshot.exists():
            raise AssertionError(f"missing docs/{name}")
        if screenshot.stat().st_size < 50_000:
            raise AssertionError(f"{name} is unexpectedly small")


if __name__ == "__main__":
    test_dashboard_visual_layers_are_present()
    test_readme_includes_dashboard_screenshots()
