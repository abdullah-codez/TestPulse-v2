## Task
Write ONE test for the business rule below. The test must:
- set up data and call the target exactly as the rule describes, preferring the rule's
  worked-example inputs when it has any (use them exactly);
- keep every input the rule does not talk about neutral (no other discount, fee, special tier or
  option), so that only this rule decides the observed value. But when the rule says which of
  two values counts (before or after a discount, the old or the new value, one field rather
  than another), choose inputs where the two differ and give the result opposite outcomes;
- end with exactly one observe(<the value the rule is about>) as its last statement;
- observe the narrowest value that shows whether the rule holds (one number or field, a status
  code, a count, a list of names), never a whole record or response body that also holds
  values the rule says nothing about. Someone who sees only the rule and this test must be able
  to work the value out, so leave database ids and exception class names out of it;
- when the rule is about what the system holds afterwards (something is removed, created,
  changed or left unchanged), read that state after the call (a database query on db_session, or
  a read endpoint) and observe only it, not the call's response, status or exception. If the call
  should be rejected, make it through _outcome (below) as a plain statement, then observe the state;
- never call refresh(), expire_all() or rollback() after calling the target: they throw away
  changes it has not committed;
- contain no other observe() and no assert at all (not even on a status code);
- be tagged @pytest.mark.obligations("<obligation id>").
Do not try to make the test pass or fail; TestPulse decides the expected value separately.

If the rule is about an input being rejected, raising or returning an error: in a route test
observe resp.status_code; in a unit test define this helper inside the test and observe it:

    def _outcome(fn):
        try:
            fn()
            return "accepted"
        except Exception:
            return "rejected"
    observe(_outcome(lambda: target(args)))

