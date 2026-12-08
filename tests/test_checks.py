from __future__ import annotations

import textwrap

import pytest

from testpulse.generate.checks import check_test
from testpulse.generate.writer import assemble_module, parse_module, rename
from testpulse.models import Target

UNIT = Target(node_id="app/pricing.py::tax_cents", scope="unit", score=1, ast_hash="h",
              file="app/pricing.py", start_line=1, end_line=2)
ROUTE = Target(node_id="app/routers/cart.py::change", scope="integration", score=1, ast_hash="h",
               file="app/routers/cart.py", start_line=1, end_line=2,
               route="PATCH /cart/items/{product_id}")
HEADER = "from app.pricing import tax_cents\nfrom app import pricing\nimport time, random, httpx\n"


def _reason(body: str, target: Target = UNIT, header: str = HEADER) -> str | None:
    source = f"{header}\n\ndef test_x(db_session, client, monkeypatch):\n" + textwrap.indent(
        textwrap.dedent(body), "    ")
    _, tests = parse_module(source, target.node_id)
    return check_test(tests[0], target, {"app"})


@pytest.mark.parametrize(("body", "expected"), [
    ("tax_cents(1)", "no assertion, observe() or pytest.raises"),
    ("tax_cents(1)\nassert True", "assertion cannot fail"),
    ("x = tax_cents(1)\nassert x == x", "assertion cannot fail"),
    ("x = tax_cents(1)\nassert x is not None\nassert isinstance(x, int)", "assertion cannot fail"),
    ("observe(tax_cents(1) is not None)", "assertion cannot fail"),
    ("for n in [1]:\n    assert tax_cents(n) == 0", "conditional assertion"),
    ("if tax_cents(1):\n    observe(1 + 1)", "conditional assertion"),
    ("with open('f') as f:\n    observe(tax_cents(1))", "observe() must be a top-level statement"),
    ("x = observe(tax_cents(1))", "observe() must be a top-level statement"),
    ("observe(tax_cents(1), 2)", "observe() takes exactly one argument"),
    ("try:\n    tax_cents(1)\nexcept Exception:\n    pass\nobserve(tax_cents(2))",
     "swallowed exception"),
    ("observe(len('abc'))", "target tax_cents is never called"),
    ("monkeypatch.setattr('app.pricing.RATE', 1)\nobserve(tax_cents(1))", "mocks application code"),
    ("monkeypatch.setattr(pricing, 'RATE', 1)\nobserve(tax_cents(1))", "mocks application code"),
    ("time.sleep(1)\nobserve(tax_cents(1))", "non-deterministic or network call: time.sleep"),
    ("httpx.get('http://x')\nobserve(tax_cents(1))", "non-deterministic or network call: httpx.get"),
    ("observe(tax_cents(random.randint(1, 2)))",
     "non-deterministic or network call: random.randint"),
])
def test_rejects(body: str, expected: str) -> None:
    assert _reason(body) == expected


@pytest.mark.parametrize("body", [
    "observe(tax_cents(1))",
    "assert tax_cents(100) == 8",
    "with pytest.raises(ValueError):\n    tax_cents(-1)",
    "x = tax_cents(1)\nassert x is not None\nassert x > 0",
    "observe(pricing.tax_cents(1))",
    "for n in [1]:\n    tax_cents(n)\nobserve(tax_cents(2))",
    "try:\n    y = tax_cents(1)\nfinally:\n    pass\nobserve(y)",
    "monkeypatch.setenv('A', '1')\nobserve(tax_cents(1))",
    "random.seed(1)\nobserve(tax_cents(random.randint(1, 2)))",
])
def test_accepts(body: str) -> None:
    assert _reason(body) is None


def test_route_must_be_requested_with_its_method() -> None:
    assert _reason("observe(client.patch(f'/cart/items/{1}', json={}).status_code)", ROUTE) is None
    assert _reason("r = client.request('PATCH', '/cart/items/1')\nobserve(r.status_code)",
                   ROUTE) is None
    for body in ("observe(client.get('/cart').status_code)",
                 "observe(client.patch('/orders/1').status_code)"):
        assert _reason(body, ROUTE) == "route PATCH /cart/items/{product_id} is never requested"


def test_helpers_count_for_the_target_and_parametrize_is_refused() -> None:
    helper = HEADER + "\n\ndef _price(n):\n    return tax_cents(n)\n"
    assert _reason("observe(_price(1))", header=helper) is None
    _, tests = parse_module(
        "import pytest\n\n@pytest.mark.parametrize('n', [1])\ndef test_x(n):\n    assert n == 1\n",
        UNIT.node_id)
    assert check_test(tests[0], UNIT, set()).startswith("parametrize")


def test_parse_rename_and_assemble() -> None:
    source = ('from __future__ import annotations\nfrom tp_helpers import observe\n'
              'LIMIT = 5\n\n\n@pytest.mark.obligations("O1", "O2")\ndef test_a():\n'
              '    observe(LIMIT)\n')
    imports, tests = parse_module(source, UNIT.node_id)
    assert imports == ["from tp_helpers import observe"]
    assert tests[0].obligations == ["O1", "O2"] and tests[0].source.startswith("@pytest.mark")
    second = rename(tests[0], {"test_a", "test_a_2"})
    assert second.name == "test_a_3" and "def test_a_3():" in second.source
    module = assemble_module([tests[0], second])
    assert module.startswith("import pytest\nfrom tp_helpers import observe\n")
    assert module.count("from tp_helpers import observe") == 1 and module.count("LIMIT = 5") == 1
