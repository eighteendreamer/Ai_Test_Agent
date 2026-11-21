"""Match declared requirements to native SDK facts, without granting a verdict."""
import re

from src.modes.compatibility_testing_mode.mode_invoker import CompatibilityModeInvocationPlanner


def evaluate_browser_environment(environment, observed):
    """Counterparts: EnvironmentSpec, native observation v1 and the original launch planner.

    A channel launch parameter does not attest a branded product, and a
    concrete version cannot prove the moving requirement 'latest'.
    """
    checks = []
    def check(name, expected, actual, *, known=True):
        matches = actual == expected
        checks.append({"name": name, "expected": expected, "actual": actual,
            "status": ("passed" if matches else "failed") if known else "not_run"})
    check("provider", environment.provider, "local_browser")
    if environment.browser is not None:
        expected = environment.browser.strip().lower()
        check("browser", expected, observed.browser_type,
            known=expected in {"chromium", "firefox", "webkit"})
    if environment.browser_version is not None:
        expected = environment.browser_version.strip()
        check("browser_version", expected, observed.browser_version,
            known=observed.browser_version is not None and re.fullmatch(r"\d+(?:\.\d+)*", expected) is not None)
    for field, actual in (("os", observed.os_system), ("os_version", observed.os_release)):
        expected = getattr(environment, field)
        if expected is not None:
            check(field, expected.strip().casefold(), actual.strip().casefold())
    if environment.viewport is not None:
        expected = CompatibilityModeInvocationPlanner._browser_launch(environment)["viewport"]
        check("viewport", expected, observed.viewport.model_dump() if observed.viewport else None,
            known=observed.viewport is not None)
    if environment.device is not None:
        check("device", environment.device, None, known=False)
    if environment.automation_driver is not None:
        check("automation_driver", environment.automation_driver, "playwright",
            known=environment.automation_driver in {"playwright", "selenium", "appium"})
    status = ("mismatched" if any(row["status"] == "failed" for row in checks) else
        "unverifiable" if any(row["status"] == "not_run" for row in checks) else "matched")
    return {"environment_verified": status == "matched", "environment_status": status, "environment_checks": checks}
