"""Workstream D: cookie-bar dismissal + bounded generate-click retry."""

from backend.workers import flow_image_worker as fiw


class FakeLocator:
    def __init__(self, visible=True):
        self._visible = visible
        self.clicks = []
        self.fail_times = 0

    def is_visible(self):
        return self._visible

    def count(self):
        return 1 if self._visible else 0

    def click(self, timeout=None, force=False):
        self.clicks.append((timeout, force))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("locator intercepted by glue-cookie-notification-bar")


class FakePage:
    def __init__(self, bar_visible=True):
        self._locators = {}
        self.evaluates = []
        self.bar_visible = bar_visible

    def _bar_locator(self, sel):
        if sel not in self._locators:
            self._locators[sel] = FakeLocator(visible=self.bar_visible)
        return self._locators[sel]

    def locator(self, sel):
        if "glue-cookie-notification-bar" in sel and "button" not in sel:
            return _FirstWrapper(self._bar_locator(sel))
        if "glue-cookie-notification-bar" in sel and "button" in sel:
            # Accept/close button inside the bar: visible while bar is visible.
            if sel not in self._locators:
                self._locators[sel] = FakeLocator(visible=self.bar_visible)
            return _FirstWrapper(self._locators[sel])
        if sel not in self._locators:
            self._locators[sel] = FakeLocator(visible=False)
        return _FirstWrapper(self._locators[sel])

    def evaluate(self, expr, arg=None):
        self.evaluates.append((expr, arg))
        if "querySelectorAll" in expr:
            # Simulate display:none taking effect.
            for loc in self._locators.values():
                loc._visible = False
            self.bar_visible = False
        return True

    def wait_for_timeout(self, ms):
        return None


class _FirstWrapper:
    """Mimic Playwright Locator.first chaining used by the worker helpers."""

    def __init__(self, loc):
        self._loc = loc

    @property
    def first(self):
        return self._loc

    def is_visible(self):
        return self._loc.is_visible()

    def count(self):
        return self._loc.count()

    def click(self, **kw):
        return self._loc.click(**kw)


def test_dismiss_cookie_bars_clicks_button_and_hides_bar():
    page = FakePage(bar_visible=True)
    present = fiw._dismiss_cookie_bars(page)
    assert present is True
    button_clicks = [
        loc.clicks for sel, loc in page._locators.items() if "button" in sel
    ]
    assert any(button_clicks), "expected an accept/close button click"
    assert page.evaluates, "expected hide fallback evaluate when bar stays visible"


def test_dismiss_cookie_bars_noop_when_absent():
    page = FakePage(bar_visible=False)
    assert fiw._dismiss_cookie_bars(page) is False


def test_click_generate_retries_after_dismissal_without_force():
    page = FakePage(bar_visible=False)
    gen = FakeLocator(visible=True)
    gen.fail_times = 1
    assert fiw._click_generate_button(page, gen, "Card X") is True
    assert len(gen.clicks) == 2
    assert all(force is False for _, force in gen.clicks)


def test_click_generate_falls_back_to_force_after_bounded_retries():
    page = FakePage(bar_visible=False)
    gen = FakeLocator(visible=True)
    gen.fail_times = 2
    assert fiw._click_generate_button(page, gen, "Card X") is True
    assert len(gen.clicks) == 3
    assert gen.clicks[-1][1] is True  # final attempt uses force=True


def test_click_generate_none_locator_returns_false():
    page = FakePage(bar_visible=False)
    assert fiw._click_generate_button(page, None, "Card X") is False


def test_safe_click_retries_after_dismissal_without_force():
    page = FakePage(bar_visible=False)
    loc = FakeLocator(visible=True)
    loc.fail_times = 1
    assert fiw._safe_click(page, loc, "Card X", "Settings/aspect-ratio click") is True
    assert len(loc.clicks) == 2
    assert all(force is False for _, force in loc.clicks)


def test_safe_click_falls_back_to_force_after_bounded_retries():
    page = FakePage(bar_visible=False)
    loc = FakeLocator(visible=True)
    loc.fail_times = 2
    assert fiw._safe_click(page, loc, "Card X", "Settings/aspect-ratio click") is True
    assert len(loc.clicks) == 3
    assert loc.clicks[-1][1] is True


def test_safe_click_none_locator_returns_false():
    page = FakePage(bar_visible=False)
    assert fiw._safe_click(page, None, "Card X", "Settings/aspect-ratio click") is False


def test_safe_click_first_try_success_never_dismisses():
    page = FakePage(bar_visible=True)
    loc = FakeLocator(visible=True)
    assert fiw._safe_click(page, loc, "Card X", "Settings/aspect-ratio click") is True
    assert loc.clicks == [(5000, False)]
