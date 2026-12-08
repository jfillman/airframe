#!/usr/bin/env python3
"""CON-1: every rule id the validator can emit has an entry in the rule catalog, and the contract publishes it.

The ids come from the validator's own source, not a hand list: every string constant in
tools/airframe-validate and tools/deadend_rules.py that is exactly a rule id (AF-<AREA>-<NNN>) is an id
the validator can emit. A new rule added there without an entry in tools/rule_catalog.py fails here, and
so does a catalog entry no source emits any more.

    python3 tools/test_rule_catalog.py
"""
import ast
import json
import re
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from contract import build_contract
from rule_catalog import RULES

TOOLS = Path(__file__).resolve().parent
ID = re.compile(r"AF-[A-Z]+-[0-9]{3}")
SOURCES = [TOOLS / "airframe-validate", TOOLS / "deadend_rules.py"]


def emitted_ids():
    ids = set()
    for src in SOURCES:
        for node in ast.walk(ast.parse(src.read_text(), filename=str(src))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and ID.fullmatch(node.value):
                ids.add(node.value)
    return ids


def main():
    fails = []
    emitted = emitted_ids()
    if len(emitted) < 10:  # a vacuous scan must not pass
        fails.append(f"only {len(emitted)} rule ids found in the validator sources; the scan is broken")
    for rid in sorted(emitted - set(RULES)):
        fails.append(f"{rid} is emitted by the validator but has no entry in tools/rule_catalog.py")
    for rid in sorted(set(RULES) - emitted):
        fails.append(f"{rid} is in tools/rule_catalog.py but no validator source emits it")
    for rid, r in RULES.items():
        if not ID.fullmatch(rid) or not r.get("title") or not r.get("description") or set(r) != {"title", "description"}:
            fails.append(f"{rid}: entry must be {{title, description}}, both non-empty")
    published = build_contract().get("rules")
    if published != RULES:
        fails.append("the contract's `rules` does not equal tools/rule_catalog.py RULES")
    committed = json.loads((TOOLS.parent / "contract" / "airframe-contract.json").read_text()).get("rules")
    if committed != RULES:
        fails.append("contract/airframe-contract.json `rules` is stale - run tools/gen_contract.py")
    schema = json.loads((TOOLS.parent / "contract" / "airframe-contract.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    contract = json.loads((TOOLS.parent / "contract" / "airframe-contract.json").read_text())
    for e in Draft202012Validator(schema).iter_errors(contract):
        fails.append(f"contract does not validate against its schema: {e.message[:120]}")
    without = {k: v for k, v in contract.items() if k != "rules"}
    if list(Draft202012Validator(schema).iter_errors(without)):
        fails.append("`rules` must stay optional: the contract without it must validate")
    # Self-check: the scan must catch a rule added without an entry.
    probe = ast.parse('x = ("/a", "AF-NEW-999", "m", "h")')
    found = {n.value for n in ast.walk(probe) if isinstance(n, ast.Constant) and isinstance(n.value, str) and ID.fullmatch(n.value)}
    if found != {"AF-NEW-999"}:
        fails.append("the id scan does not see an id in an emit tuple")
    for f in fails:
        print("FAIL:", f)
    if not fails:
        print(f"ok: {len(emitted)} validator rule ids, all in the catalog and the contract")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
