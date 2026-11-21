"""Evaluate frozen browser requirements using the platform's existing comparator."""


def evaluate_browser_task_checks(definition, observations):
    from src.application.testing.verification_service import VerificationService

    if len(observations) != len(definition.assertions):
        raise ValueError("Browser observations do not cover the frozen assertion sequence")
    checks = []
    for index, (criterion, observation) in enumerate(zip(definition.assertions, observations, strict=True)):
        if observation["index"] != index or "actual" not in observation:
            raise ValueError("Browser observation position differs from its frozen assertion")
        checks.append({"name": criterion.description, "operator": criterion.operator,
            "expected": criterion.expected, "actual": observation["actual"],
            "passed": VerificationService._matches_assertion(observation["actual"], criterion.expected, criterion.operator)})
    passed = sum(check["passed"] is True for check in checks)
    return {"status": "passed" if passed == len(checks) else "failed", "checks": checks,
        "assertion_count": len(checks), "passed_count": passed, "failed_count": len(checks) - passed}
