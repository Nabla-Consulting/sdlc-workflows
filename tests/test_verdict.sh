#!/usr/bin/env bash
# Cases for review/verdict.sh.
script="$(dirname "$0")/../review/verdict.sh"
failed=0

check() {  # check <pass|fail> <name> <body>
  if printf '%b' "$3" | bash "$script"; then got=pass; else got=fail; fi
  if [ "$got" != "$1" ]; then echo "FAIL: $2 (got $got)"; failed=1; else echo "ok: $2"; fi
}

check pass "clean review" 'Looks good.\n\nVerdict: no blocking findings'
check pass "trailing blank lines and CRLF" 'Good.\r\nVerdict: no blocking findings  \r\n\r\n'
check fail "blocking review" 'A bug.\nVerdict: blocking findings'
check fail "blocking review quoting the pass phrase" 'It prints `Verdict: no blocking findings`.\nVerdict: blocking findings'
check fail "pass phrase quoted on its own line" 'Verdict: no blocking findings\nis what it wrongly prints.\nVerdict: blocking findings'
check fail "text after the verdict" 'Verdict: no blocking findings\nWait, one bug.'
check fail "empty body" ''

exit $failed
