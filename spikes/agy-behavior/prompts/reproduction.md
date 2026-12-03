<!--
PROTOTYPE prompt. Reproduction rules adapted from robomp (can1357/oh-my-pi, python/robomp/src/prompts/system_append.md
at c516564b3e028a70290ea0cb7d77fe8cde7ede32). MIT License, Copyright (c) 2026 Stencil Labs, Inc. See ROBOMP-LICENSE.
-->
REPRODUCTION phase for issue #{{number}}. Continue from your classification in this conversation.

Attempt a minimal reproduction of the reported behavior on this checkout.

<critical>
- You may create scratch files (for example a focused unit test or a small main class) and run commands. Java 21 and
  Maven 3.9 are installed; prefer the narrowest command (`mvn -q -Dtest=... test`, or compile and run one class).
  Network access only for Maven dependency downloads. Do not access GitHub.
- Do NOT fix the bug and do not edit production source files.
- Only results proven by commands you actually executed count. In `commands`, list every command that supports your
  conclusion exactly as you ran it, with its real exit code and an output excerpt copied verbatim from that run.
- `reproduced` is true only if command output demonstrates the reported behavior on this checkout. If a real attempt
  fails, set it false and explain in `unable_reason` what blocked you and what the reporter would need to provide.
</critical>
