"""Thin wrapper around the ``agent-browser`` CLI.

Why shell out rather than depend on the ``agent_browser`` plugin: plugins must not import
each other (the event bus is the only inter-plugin channel), and this keeps the test suite
host-free — every call goes through :func:`_run`, which tests replace wholesale.

**Launch options are daemon-level, and how they are sent matters.** ``--profile``,
``--headed`` and ``--args`` describe the Chrome the daemon runs. Given on an ``open <url>``,
the CLI sends one full-options *launch* ahead of the navigation and the daemon reconciles it
against the running browser: same options → reused; different → Chrome is relaunched with the
new ones (on the same profile, so a sign-in survives); no daemon → one is started with them.
So this wrapper rides the flags on EVERY ``open <url>``. A fresh agent process, a subagent's
own tool set, a config change, a daemon that died — all converge on a browser with our
options and no bookkeeping.

What it must never do is a URL-less ``open`` with flags. That parses to an explicit launch
carrying only ``headless``, sent right after the full-options one, and the daemon dutifully
relaunches Chrome a second time — on a throwaway temp profile. That was this plugin's launch
step through 0.2.0: every "signed-in" window it ever opened was abandoned within seconds for
one on a profile nobody was signed in to, which is why the profile dir never held a cookie.
(The CLI's ``⚠ … ignored: daemon already running`` warning is printed client-side whenever a
daemon exists and flags were given; it is noise, not a signal — the daemon applied them.)
Verified live against agent-browser 0.27.1 by watching Chrome's ``--user-data-dir``.

**The plugin owns one labelled tab.** The window is shared with the operator (they sign in
and browse there) and Chrome opens its own targets into it — the Gemini side panel, as a
``webview``. agent-browser 0.27.1 makes any newly discovered target the ACTIVE tab and runs
every command on the active tab, so navigating "the current tab" could mean navigating the
panel (Chrome refuses: ``net::ERR_BLOCKED_BY_CLIENT``) or one of the operator's tabs. So the
launch step is ``tab <label>`` / ``tab new --label <label>`` carrying the launch flags — the
flags make the CLI send its full-options launch first, exactly as on ``open`` — and every
navigation switches to that tab first. The one residual gap is a sub-second race: 0.27.1's
``open`` cannot name a tab, so a target that appears between the switch and the navigation
is what gets navigated (the read-side check in tools catches the result). The only targets
ever closed are Chrome's own panels, and the plugin's own tab when it is wedged — never an
operator's page. Verified live on a
throwaway session: the labelled-tab command launched on the requested profile with the
stealth argument, was reused on repeat, and ``open`` then landed in the labelled tab.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass

log = logging.getLogger("protoagent.plugins.ebay")

#: Chrome's refusal when a navigation is issued to a target that is not an ordinary web page.
_BLOCKED_MARKER = "ERR_BLOCKED_BY_CLIENT"
#: The one tab this plugin navigates (module docstring).
_TAB_LABEL = "ebaytab"
#: Chrome 149's built-in Gemini side panel. It can open on its own in a headed window, as a
#: ``webview`` target; the pinned agent-browser makes any newly discovered target the ACTIVE
#: tab, so every later navigation goes into the panel and fails with ERR_BLOCKED_BY_CLIENT.
_GEMINI_PANEL = "gemini.google.com/glic"

#: Chrome flag that clears ``navigator.webdriver``, which Chrome sets under CDP control and
#: which Google's sign-in refuses ("this browser or app may not be secure"). The same flag
#: protoAgent's core browser plugin uses for its ``stealth`` option — and nothing more.
_STEALTH_ARGS = "--disable-blink-features=AutomationControlled"


class BrowserError(RuntimeError):
    """A browser command failed, or the CLI isn't usable. Message is operator-facing.

    ``kind`` says which failure it is, so a tool can tell the model what to do next instead of
    handing it one undifferentiated string: ``"timeout"`` (the browser didn't answer — a stuck
    tab or a site not responding, NOT a wall), ``"wall"`` (a bot check / sign-in wall answered),
    ``"unavailable"`` (no usable CLI), or ``"browser"`` (anything else the CLI reported)."""

    kind = "browser"


class BrowserTimeout(BrowserError):
    kind = "timeout"

    def __init__(self, message, *, step=None, diagnosis=None, tab_url=None, tab_title=None):
        super().__init__(message)
        self.step, self.diagnosis = step, diagnosis
        self.tab_url, self.tab_title = tab_url, tab_title


class BrowserWall(BrowserError):
    kind = "wall"

    def __init__(self, message: str, wall_kind: str = ""):
        super().__init__(message)
        self.wall_kind = wall_kind


class BrowserUnavailable(BrowserError):
    kind = "unavailable"


@dataclass
class Result:
    ok: bool
    stdout: str
    stderr: str


#: The CLI gives up reading a reply after 30 s and RE-SENDS the command, up to five times
#: (agent-browser 0.27.1 ``connection.rs``). The daemon's default wait is also 30 s, so a wait
#: that never succeeds (a gate page with no results) cost ~150 s — measured: 152 s for one
#: un-timed ``wait``. Every wait here carries its own timeout, well under that.
_WAIT_TIMEOUT_S = 10.0
_TIMED_OUT = "timed out after"


def _run(args: list[str], *, timeout: float, env: dict | None = None) -> Result:
    """Run the CLI once. The single seam every test stubs. ``env`` is merged over this
    process's environment for this one call (a wait's ``AGENT_BROWSER_DEFAULT_TIMEOUT``)."""
    try:
        p = subprocess.run(  # noqa: S603
            args, capture_output=True, text=True, timeout=timeout, env={**os.environ, **env} if env else None
        )
    except subprocess.TimeoutExpired:
        return Result(False, "", f"{_TIMED_OUT} {timeout:.0f}s")
    except FileNotFoundError:
        return Result(False, "", f"{args[0]!r} not found on PATH")
    return Result(p.returncode == 0, p.stdout or "", p.stderr or "")


def _timed_out(res: Result) -> bool:
    text = (res.stderr or "") + (res.stdout or "")
    return _TIMED_OUT in text or "daemon may be busy or unresponsive" in text


class Browser:
    """Drives one named ``agent-browser`` session.

    ``min_interval_s`` paces navigations. This is politeness, not evasion — it keeps a
    research loop from hammering a site faster than a person would. ``stealth`` drops the
    one automation flag that blocks Google's sign-in page; the browser still identifies
    itself as Chrome and nothing here tries to look like something it isn't.
    """

    def __init__(
        self,
        *,
        binary: str = "agent-browser",
        session: str = "ebay",
        profile: str = "",
        headed: bool = True,
        stealth: bool = False,
        timeout_s: float = 60.0,
        min_interval_s: float = 1.5,
        nav_timeout_s: float = 35.0,
    ):
        self.binary = binary
        self.session = session
        self.profile = profile
        self.headed = headed
        self.stealth = stealth
        self.timeout_s = timeout_s
        self.min_interval_s = min_interval_s
        # Shorter than the per-command timeout, and just past the CLI's 30 s read timeout: a
        # navigation the daemon never answers (a wedged tab) is re-sent by the CLI up to five
        # times, so waiting the full per-command timeout only buys more re-sends.
        self.nav_timeout_s = min(nav_timeout_s, timeout_s)
        self._last_nav = 0.0
        self._session_ready = False
        self.tab_label = _TAB_LABEL

    # ── plumbing ────────────────────────────────────────────────────────────────
    def _cmd(self, *args: str) -> list[str]:
        return [self.binary, *args, "--session", self.session]

    def available(self) -> str:
        """``""`` when the CLI is usable, else an operator-facing reason."""
        if shutil.which(self.binary) is None:
            return (
                f"the {self.binary!r} CLI isn't on PATH — install it with "
                "`npm i -g agent-browser && agent-browser install`"
            )
        return ""

    def _pace(self) -> None:
        gap = time.monotonic() - self._last_nav
        if gap < self.min_interval_s:
            time.sleep(self.min_interval_s - gap)
        self._last_nav = time.monotonic()

    def _launch_flags(self) -> list[str]:
        """The daemon-level options, sent with every ``open <url>`` (module docstring)."""
        flags: list[str] = []
        if self.profile:
            flags += ["--profile", self.profile]
        if self.headed:
            flags += ["--headed"]
        if self.stealth:
            flags += ["--args", _STEALTH_ARGS]
        return flags

    def _open_cmd(self, url: str) -> list[str]:
        return [self.binary, "open", url, *self._launch_flags(), "--session", self.session]

    # ── session ─────────────────────────────────────────────────────────────────
    def ensure_session(self) -> None:
        """Bring the browser up with our options, once per instance.

        The launch is taking the plugin's own labelled tab with the flags attached: the daemon
        starts, reuses, or relaunches as needed (module docstring), and no other tab is
        navigated — the old ``open about:blank`` launch blanked whatever tab was active, which
        could be the operator's. Never a URL-less ``open`` — that is the double launch.
        """
        if self._session_ready:
            return
        if reason := self.available():
            raise BrowserUnavailable(reason)
        try:
            self.focus_own_tab()
        except BrowserError as exc:
            exc.args = (f"could not start the browser: {exc}",)
            raise
        self._session_ready = True

    def close(self) -> None:
        _run(self._cmd("close"), timeout=self.timeout_s)
        self._session_ready = False

    # ── tab ownership (module docstring) ────────────────────────────────────────
    def _tab_cmd(self, *args: str) -> list[str]:
        # Launch flags ride along: a daemon that died comes back with our profile instead of a
        # default headless browser that the next navigation would then have to replace.
        return [self.binary, "tab", *args, *self._launch_flags(), "--session", self.session]

    @staticmethod
    def _last_line(res: Result) -> str:
        lines = [ln for ln in (res.stderr or res.stdout or "").strip().splitlines() if ln.strip()]
        return lines[-1].lstrip("✗ ").strip() if lines else "no output from the browser CLI"

    def _tabs(self, timeout=None) -> list[dict]:
        res = _run(self._tab_cmd("list", "--json"), timeout=self.timeout_s if timeout is None else timeout)
        if not res.ok:
            return []
        try:
            payload = json.loads((res.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return []
        tabs = (payload.get("data") or {}).get("tabs") if isinstance(payload, dict) else None
        return tabs if isinstance(tabs, list) else []

    def _timeout(self, step, message):
        diagnosis, url, title = None, None, None
        if step in {"open", "eval"}:
            diagnosis = "browser_stuck"
            try:
                tab = next(t for t in self._tabs(3.0) if t.get("label") == self.tab_label)
                url, title = tab.get("url"), tab.get("title")
                from urllib.parse import urlparse

                host = urlparse(url or "").hostname or ""
                if host.startswith("ebay.") or ".ebay." in host:
                    diagnosis = "site_slow"
                    if any(x in url.lower() for x in ("signin", "captcha", "challenge", "splashui")):
                        diagnosis = "gate"
            except Exception:
                pass
        hints = {
            "browser_stuck": "browser not responding — the tab will be recreated",
            "site_slow": "eBay is slow or throttling — back off before retrying",
            "gate": "Complete sign-in or verification in the browser before retrying",
        }
        if diagnosis == "browser_stuck":
            self._recreate_tab = True
        return BrowserTimeout(
            f"{step}: {message}" + (f"; {hints[diagnosis]}" if diagnosis else ""),
            step=step,
            diagnosis=diagnosis,
            tab_url=url,
            tab_title=title,
        )

    @staticmethod
    def is_panel(tab: dict) -> bool:
        """Chrome's own target that takes the active slot — the Gemini side panel (a ``webview``,
        or its URL in any target). An ordinary ``page`` is never a panel, whatever its URL:
        file://, view-source: and the operator's own tabs are left alone."""
        return str(tab.get("type") or "page") == "webview" or _GEMINI_PANEL in str(tab.get("url") or "")

    def close_panels(self) -> list[str]:
        """Close Chrome's panels (see :meth:`is_panel`) in this session. Returns the ids closed."""
        closed = []
        for t in self._tabs():
            if (
                self.is_panel(t)
                and t.get("tabId")
                and _run(self._tab_cmd("close", str(t["tabId"])), timeout=self.timeout_s).ok
            ):
                closed.append(str(t["tabId"]))
        if closed:
            log.warning("[ebay] closed Chrome panel target(s) %s that had taken the browser tab", closed)
        return closed

    def focus_own_tab(self) -> str:
        """Make the plugin's labelled tab the active one: ``"switched"`` when it existed,
        ``"created"`` when it had to be opened (first use, a relaunched browser, or the
        operator closed it). Raises with the CLI's own reason when neither works."""
        if getattr(self, "_recreate_tab", False):
            self._recreate_tab = False
            self.reset_tab()
        if _run(self._tab_cmd(self.tab_label), timeout=self.timeout_s).ok:
            return "switched"
        res = _run(self._tab_cmd("new", "--label", self.tab_label), timeout=self.timeout_s)
        if not res.ok and "already used" in (res.stderr + res.stdout):
            # Our tab exists but would not take focus (a hung or crashed tab). Left alone, every
            # navigation after this fails until someone closes it by hand — so close OUR tab,
            # the only one carrying this label, and start a fresh one.
            _run(self._tab_cmd("close", self.tab_label), timeout=self.timeout_s)
            res = _run(self._tab_cmd("new", "--label", self.tab_label), timeout=self.timeout_s)
            if res.ok:
                log.warning("[ebay] the plugin's browser tab would not take focus — replaced it")
                return "recreated"
        if not res.ok:
            raise self._timeout("tab", self._last_line(res)) if _timed_out(res) else BrowserError(self._last_line(res))
        return "created"

    def reset_tab(self) -> None:
        """After a navigation that timed out: close Chrome's panels and replace OUR tab (the
        only one carrying our label) with a fresh one. Never touches another tab."""
        self.close_panels()
        _run(self._tab_cmd("close", self.tab_label), timeout=self.timeout_s)
        _run(self._tab_cmd("new", "--label", self.tab_label), timeout=self.timeout_s)

    def refocus(self) -> str:
        """Another target answered instead of our tab: close Chrome's panels, take our tab back."""
        self.close_panels()
        return self.focus_own_tab()

    # ── actions ─────────────────────────────────────────────────────────────────
    def open(self, url: str) -> None:
        self.ensure_session()
        self._pace()
        try:
            self.focus_own_tab()
        except BrowserError as exc:
            exc.args = (f"could not switch to the plugin's browser tab: {exc}",)
            raise
        # Flags on every navigation: a daemon that died (an operator's `close`, a newer
        # CLI's idle timeout) respawns with our profile instead of a blank one.
        res = _run(self._open_cmd(url), timeout=self.nav_timeout_s)
        if not res.ok and _BLOCKED_MARKER in (res.stderr + res.stdout):
            # A target took the active slot between our switch and the navigation (the Gemini
            # panel reopening). Take the tab back and try exactly once more.
            self.refocus()
            res = _run(self._open_cmd(url), timeout=self.nav_timeout_s)
        if not res.ok and _timed_out(res):
            # The one automatic recovery: a hung navigation usually means a wedged tab, so
            # replace our tab and try once more before reporting a typed timeout.
            log.warning("[ebay] opening %s timed out — replacing the plugin's tab and retrying once", url)
            self.reset_tab()
            with contextlib.suppress(BrowserError):
                self.focus_own_tab()
            res = _run(self._open_cmd(url), timeout=self.nav_timeout_s)
            if not res.ok and _timed_out(res):
                raise self._timeout(
                    "open",
                    f"{url} did not load within {self.nav_timeout_s:.0f}s, twice (the second time in a fresh tab)",
                )
        if not res.ok:
            message = f"could not open {url}: {(res.stderr or res.stdout).strip()}"
            raise self._timeout("open", message) if _timed_out(res) else BrowserError(message)

    def wait_for(self, selector: str, *, timeout_s: float | None = None) -> bool:
        """Block until ``selector`` appears. ``True`` if it did.

        Beats sleeping a guessed interval: eBay bounces a search through a redirect chain
        (search → verification → sign-in → back), and a fixed pause either gives up while the
        page is still resolving — reporting a working search as broken markup — or taxes every
        fast page to cover the slowest. Best-effort by design: a timeout is a legitimate
        answer (the gate pages never show results), so the caller reads the page either way
        and decides what it's looking at.
        """
        self.ensure_session()
        secs = min(timeout_s or _WAIT_TIMEOUT_S, 25.0)
        # The CLI takes a selector wait's timeout from AGENT_BROWSER_DEFAULT_TIMEOUT (it injects it
        # into the command). Without it the daemon waits 30 s — exactly the CLI's read timeout — and
        # the CLI re-sends the wait up to five times (see _WAIT_TIMEOUT_S).
        res = _run(
            self._cmd("wait", selector),
            timeout=secs + 10.0,
            env={"AGENT_BROWSER_DEFAULT_TIMEOUT": str(int(secs * 1000))},
        )
        return res.ok

    def eval_json(self, script: str):
        """Run ``script`` in the page and parse its JSON result.

        The script is passed on **stdin** — eBay selectors are full of quotes and brackets,
        and shell-escaping them is a bug farm. Returns whatever the script produced; a
        script that can't find what it expects returns its own ``{"error": ...}`` rather
        than a half-filled object, so a layout change reads as a failure and never as
        "no results found".
        """
        self.ensure_session()
        args = self._cmd("eval", "--stdin", "--json")
        try:
            p = subprocess.run(  # noqa: S603
                args, input=script, capture_output=True, text=True, timeout=self.timeout_s
            )
        except subprocess.TimeoutExpired:
            raise self._timeout("eval", f"page script timed out after {self.timeout_s:.0f}s") from None
        except FileNotFoundError:
            raise BrowserUnavailable(f"{self.binary!r} not found on PATH") from None
        if p.returncode != 0:
            if _timed_out(Result(False, p.stdout or "", p.stderr or "")):
                raise self._timeout("eval", (p.stderr or p.stdout).strip())
            raise BrowserError(f"page script failed: {(p.stderr or p.stdout).strip()}")
        return _parse_cli_json(p.stdout)


def _parse_cli_json(stdout: str):
    """Pull the payload out of the CLI's ``--json`` envelope.

    The CLI wraps results as ``{"result": <value>}`` (and may print progress lines first),
    so scan for the last JSON object rather than assuming the whole of stdout is our value.
    A double-encoded string result is decoded once more — ``eval`` returns whatever the page
    returned, and returning a JSON string from page code is the natural way to write these
    extractors.
    """
    text = (stdout or "").strip()
    if not text:
        raise BrowserError("the page script returned nothing")
    payload = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith(("{", "[")):
            continue
        try:
            payload = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    if payload is None:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            raise BrowserError(f"could not parse the page script's output: {text[:200]}") from None
    # The CLI's --json envelope is {"success": true, "data": {"origin": ..., "result": <value>},
    # "error": null} — the payload is nested under `data`, NOT at the top level. Unwrapping only
    # a top-level "result" handed callers the whole envelope, whose .get("found_container") is
    # None, so EVERY live search reported "couldn't find the results list" while the page had
    # loaded perfectly. It looked like rate limiting for a while; it was this.
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict) and "result" in payload["data"]:
        payload = payload["data"]["result"]
    elif isinstance(payload, dict) and "result" in payload:
        payload = payload["result"]
    if isinstance(payload, str):
        # A page script that returned a plain string (not JSON) is legitimate — hand it back
        # as-is rather than treating "not JSON" as an error.
        with contextlib.suppress(json.JSONDecodeError):
            payload = json.loads(payload)
    return payload
