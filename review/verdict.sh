#!/usr/bin/env bash
# Reads a review comment on stdin; succeeds only if its last non-blank line passes it.
# A blocking review that quotes the pass phrase must not pass.
last=$(tr -d '\r' | sed 's/[[:space:]]*$//' | grep -v '^$' | tail -n 1)
[ "$last" = "Verdict: no blocking findings" ]
