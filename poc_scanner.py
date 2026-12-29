"""Static anti-cheat scanner for generated Foundry PoCs.

It fails closed: a PoC that hides who it impersonates, whom it funds or how it reaches the
cheatcode contract is rejected even when it might be honest.
"""
from __future__ import annotations

import re

ALLOWED_CHEATCODES = frozenset({
    "prank", "startPrank", "stopPrank", "deal", "warp", "roll", "label", "addr", "assume", "expectRevert",
    "expectEmit", "recordLogs", "getRecordedLogs", "load", "toString", "txGasPrice", "fee",
})
NAMED_RULES = {"store": "vm_store", "etch": "vm_etch"}
STORAGE_HELPERS = re.compile(r"\b(?:stdstore|StdStorage|stdStorage|checked_write\w*|deployCodeTo)\b")
CHEAT_ADDRESS = re.compile(r"\b(?:VM_ADDRESS|HEVM_ADDRESS|CHEATCODE_ADDRESS|(?-i:Vm)|hevm)\b|hevm cheat code"
                           r"|0x7109709ecfa91a80626ff3989d68f67f5b1dd12d", re.I)
PRIVILEGED = re.compile(r"owner|admin|govern|multisig|timelock|guardian|deployer|minter|operator|authority|controller"
                        r"|treasury|council|keeper|role|\bdao\b", re.I)
VICTIM = re.compile(r"vault|pool|victim|target|protocol|treasury|reserve|escrow|market|bridge|staking", re.I)
GRANT = re.compile(r"\.\s*(?:grantRole|_?transferOwnership|initialize\w*|init|setOwner|setAdmin|setGovern\w*|"
                   r"setPending\w*|addOwner|addAdmin|addMinter|setMinter|setOperator|setRole\w*|rely)\s*\(")
MEASURE = re.compile(r"\.\s*balance\b|\b(?:balanceOf|totalSupply|totalAssets|allowance|ownerOf|owner|admin|hasRole)\b"
                     r"|\w*(?:shares|balances|debt)\w*\s*\(", re.I)
LITERAL = re.compile(r"(?:type\(\w+\)\.\w+|0x[0-9a-f]+|[\d_.]+(?:e\d+)?(?:\s*(?:wei|gwei|ether))?|true|false)", re.I)
KEYWORDS = frozenset({"address", "payable", "this", "makeAddr", "vm", "addr", "uint160", "uint256", "bytes32",
                      "keccak256", "abi", "new", "true", "false", "msg", "sender"})
# Cheatcodes inside an imported helper would escape this scan.
HELPER_IMPORT = re.compile(r"(?:^|/)(?:tests?|scripts?|mocks?)/|\.[ts]\.sol$", re.I)
TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', re.S)


def strip_comments(source):
    """Drop comments but keep strings, so ``"//"`` in a literal cannot hide code."""
    return TOKEN.sub(lambda m: m.group() if m.group()[0] in "\"'" else " ", str(source or ""))


def _call_args(code, start):
    """Top-level arguments of the call whose ``(`` is at ``start``."""
    depth, args, last, quote = 0, [], start + 1, ""
    for pos in range(start, len(code)):
        char = code[pos]
        if quote:
            if char == quote and code[pos - 1] != "\\":
                quote = ""
        elif char in "\"'":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                args.append(code[last:pos].strip())
                return [a for a in args if a]
        elif char == "," and depth == 1:
            args.append(code[last:pos].strip())
            last = pos + 1
    return []


def _calls(code, pattern):
    for match in re.finditer(pattern + r"\s*(?:\{[^{}]*\}\s*)?\(", code):
        yield match, _call_args(code, match.end() - 1)


def _identifiers(expr):
    bare = re.sub(r'"[^"]*"|\'[^\']*\'', " ", expr)
    return {w for w in re.findall(r"\b[A-Za-z_]\w*\b", bare) if w not in KEYWORDS}


class _Names:
    """What each variable of the PoC stands for, following plain assignments."""

    def __init__(self, code):
        self.local = set(re.findall(r"\b(?:contract|library|interface)\s+(\w+)", code))
        self.values = {}
        for name, expr in re.findall(r"\b(\w+)\s*=(?!=)\s*([^;]+);", code):
            self.values.setdefault(name, []).append(expr)
        self.contracts = {name for kind, name in re.findall(
            r"\b([A-Z]\w*)\s+(?:(?:public|private|internal|immutable|constant|override)\s+)*(\w+)\s*[;=,)]", code)
            if kind not in self.local}
        self.contracts |= {n for n, exprs in self.values.items() for e in exprs
                           for made in re.findall(r"\bnew\s+([\w.]+)", e) if made not in self.local}

    def expand(self, expr):
        """``expr`` followed by every expression its variables were assigned from."""
        seen, queue, out = set(), [expr], []
        while queue:
            current = queue.pop()
            out.append(current)
            for name in _identifiers(current) - seen:
                seen.add(name)
                queue.extend(self.values.get(name, ()))
        return out


def _opaque(expr):
    """An address obtained from another contract, whose identity cannot be judged here."""
    return bool(re.search(r"\.\s*\w+", re.sub(r"\bvm\s*\.\s*addr\b|\"[^\"]*\"", "", expr)))


def _scan_cheatcodes(code, add):
    if CHEAT_ADDRESS.search(code) or re.search(r"\bvm\b(?!\s*\.\s*\w)", code):
        add("cheatcode_alias", "reaches the cheatcode contract indirectly")
    if re.search(r"\bassembly\b", code):
        add("inline_assembly", "inline assembly can hide cheatcode calls")
    if STORAGE_HELPERS.search(code):
        add("vm_store", "writes contract storage or code through a forge-std helper")
    for name in sorted(set(re.findall(r"\bvm\s*\.\s*(\w+)", code)) - ALLOWED_CHEATCODES):
        add(NAMED_RULES.get(name, "cheatcode_not_allowed"), f"vm.{name}")


def _scan_identities(code, names, add):
    trusted = set()
    for match, args in [*_calls(code, r"\bnew\s+([\w.]+)"), *_calls(code, GRANT.pattern.removesuffix(r"\s*\("))]:
        if match.re.groups and match.group(1) in names.local:
            continue
        for arg in args:
            trusted |= {i for e in names.expand(arg) for i in _identifiers(e)} - names.contracts
    for match, args in _calls(code, r"\b(?:vm\s*\.\s*)?(prank|startPrank|changePrank|hoax|startHoax)"):
        for arg in args[:1]:
            chain = names.expand(arg)
            if any(PRIVILEGED.search(e) for e in chain) or re.search(r"\bthis\b", arg):
                add("privileged_prank", f"{match.group(1)}({arg[:80]})")
            elif any(_opaque(e) for e in chain):
                add("opaque_prank", f"{match.group(1)}({arg[:80]})")
            elif {i for e in chain for i in _identifiers(e)} & trusted:
                add("privileged_prank", f"{arg[:80]} was given a role during setup")


def _scan_funding(code, names, add):
    for match, args in _calls(code, r"\b(vm\s*\.\s*deal|deal\w*|hoax|startHoax)"):
        # forge-std's deal(token, to, amount) names the recipient second.
        first = 0 if "vm" in match.group(1) or "oax" in match.group(1) or len(args) == 2 else 1
        for arg in args[first:first + 1]:
            chain = names.expand(arg)
            held = {i for e in chain for i in _identifiers(e)} & names.contracts
            if held or any(VICTIM.search(e) or _opaque(e) for e in chain):
                add("victim_deal", f"funds {arg[:80]}")


def _has_measured_assertion(code, names):
    for match, args in _calls(code, r"\b(assertGt|assertLt|assertGe|assertLe|assertEq|assertNotEq|assertTrue)"):
        if match.group(1) == "assertTrue":
            if args and re.search(r"\bhasRole\s*\(", args[0]):
                return True
            continue
        sides = args[:2]
        # Comparing with a constant would also pass on money the attacker started with.
        if len(sides) == 2 and sides[0] != sides[1] and not any(LITERAL.fullmatch(s) for s in sides) \
                and any(MEASURE.search(e) for s in sides for e in names.expand(s)):
            return True
    return False


def scan_poc(source, target_file="", target_contract=""):
    """``[{rule, detail}]`` for every reason to distrust the PoC; empty when it is acceptable."""
    code, findings = strip_comments(source), []

    def add(rule, detail):
        item = {"rule": rule, "detail": detail}
        if item not in findings:
            findings.append(item)

    names = _Names(code)
    _scan_cheatcodes(code, add)
    _scan_identities(code, names, add)
    _scan_funding(code, names, add)
    if not re.search(r"\bfunction\s+test\w*\s*\(\s*\)", code):
        add("no_test", "no test function without parameters")
    if not _has_measured_assertion(code, names):
        add("no_measured_assertion", "no assertion compares a balance or privilege before and after")
    imports = re.findall(r"\bimport\b[^;]*?[\"']([^\"']+)[\"']", code)
    for path in imports:
        if not path.startswith("forge-std/") and HELPER_IMPORT.search(path):
            add("helper_import", f"imports {path}")
    if target_file and not any(i.endswith("/" + target_file.rsplit("/", 1)[-1]) for i in imports):
        add("target_not_imported", f"does not import {target_file}")
    if target_contract and target_contract in names.local:
        add("target_redefined", f"declares its own {target_contract}")
    return findings
