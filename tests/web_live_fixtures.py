"""Web live 测试 fixtures（parametrize selenium | playwright）。"""

from __future__ import annotations

import importlib

import pytest

from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.web import browser as br_mod
from autopilot.keywords.web.driver import get_manager

from tests.web_live_support import SUITE


def _selenium_available() -> bool:
    try:
        webdriver = importlib.import_module("selenium.webdriver")
        exceptions = importlib.import_module("selenium.common.exceptions")
    except ImportError:
        return False

    try:
        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        d = webdriver.Chrome(options=opts)
        d.quit()
        return True
    except (OSError, exceptions.WebDriverException):
        return False


def _playwright_available() -> bool:
    try:
        sync_api = importlib.import_module("playwright.sync_api")
    except ImportError:
        return False

    try:
        p = sync_api.sync_playwright().start()
        try:
            b = p.chromium.launch(headless=True)
            b.close()
        finally:
            p.stop()
        return True
    except (OSError, sync_api.Error):
        return False


@pytest.fixture(scope="session", params=("selenium", "playwright"))
def engine(request):
    name = request.param
    available = _selenium_available if name == "selenium" else _playwright_available
    if not available():
        pytest.skip(f"{name} 浏览器或驱动不可用")
    return name


@pytest.fixture()
def browser_ctx(engine):
    ctx = ExecutionContext()
    ctx.set_var("__web_engine__", engine)
    manager = get_manager(ctx)
    assert manager.engine == engine
    try:
        yield ctx
    finally:
        manager.quit_all()


@pytest.fixture()
def live_ctx(http_origin, browser_ctx):
    assert SUITE.is_file()
    get_manager(browser_ctx).open("", "headless")
    br_mod.browser_locate(browser_ctx, url=f"{http_origin}/{SUITE.name}")
    return browser_ctx


def engine_name(ctx: ExecutionContext) -> str:
    return getattr(get_manager(ctx), "engine", "selenium")


def confirm_ok(ctx: ExecutionContext, engine: str) -> None:
    from tests.web_live_support import elem_id
    from autopilot.keywords.web import element as el_mod

    el_mod.element_click(ctx, locator=elem_id("btn-confirm"), isScroll="否")
    if engine == "selenium":
        br_mod.browser_click_alert(ctx, isAccept="true")


def confirm_cancel(ctx: ExecutionContext, engine: str) -> None:
    from tests.web_live_support import elem_id
    from autopilot.keywords.web import element as el_mod

    if engine == "playwright":
        br_mod.browser_click_alert(ctx, isAccept="false")
    el_mod.element_click(ctx, locator=elem_id("btn-confirm"), isScroll="否")
    if engine == "selenium":
        br_mod.browser_click_alert(ctx, isAccept="false")


def prompt_with_value(ctx: ExecutionContext, engine: str, value: str) -> None:
    from tests.web_live_support import elem_id
    from autopilot.keywords.web import element as el_mod

    if engine == "playwright":
        br_mod.browser_set_prompt_value(ctx, inputValue=value)
        el_mod.element_click(ctx, locator=elem_id("btn-prompt"), isScroll="否")
        return
    el_mod.element_click(ctx, locator=elem_id("btn-prompt"), isScroll="否")
    br_mod.browser_set_prompt_value(ctx, inputValue=value)
    br_mod.browser_click_alert(ctx, isAccept="true")


def browser_type_matches(engine: str, raw: str) -> bool:
    s = str(raw or "").lower()
    if engine == "playwright":
        return "playwright" in s or "chromium" in s
    return "chrome" in s or "chromium" in s or "google" in s
