<!--
Reproduction rules adapted from robomp (can1357/oh-my-pi, python/robomp/src/prompts/system_append.md at
c516564b3e028a70290ea0cb7d77fe8cde7ede32). MIT License, Copyright (c) 2026 Stencil Labs, Inc. See ROBOMP-LICENSE.
Changes: kibitzbot command tool, outcome values, Verdict fields and the audit of claimed commands.
-->
REPRODUCTION phase for issue #{{number}}. Continue from your classification in this conversation.

Attempt a minimal reproduction of the reported behavior on this checkout.

<critical>
- Run commands only through kibitzbot's command execution tool. It runs on `linux` in a container without network
  access except package repositories. Do not access GitHub. Long output is shown cut to its beginning and end:
  narrow it with filters (for example `grep`, `tail`, quieter build flags) instead of looking for it elsewhere.
  Read only files inside the checkout.
- You may create scratch files inside the checkout (for example a focused unit test or a small program). Do NOT fix
  the bug and do not edit production source files.
- Only results proven by commands you actually executed count. In `commands`, list every command that supports your
  conclusion exactly as you ran it (same command string), with its real exit code and an `output_excerpt` of the
  lines that show the result, copied verbatim from that command's stdout or stderr (not the tool's `exit_code:` or
  `--- stdout ---` headers).
- Your claims are checked against the record of the commands you ran. They may also be re-run, in the listed order,
  in a fresh checkout that contains your scratch files: list the commands so that, run in that order, they produce
  the same exit codes and excerpts.
</critical>

Project notes from the operator:

{{project_notes}}

## Verdict fields
- `outcome`:
  - `reproduced`: command output demonstrates the reported behavior on this checkout.
  - `not_reproduced`: a real attempt did not show it; explain in `unable_reason`.
  - `platform_unavailable`: the behavior can only occur on a platform kibitzbot cannot run; name it in
    `required_platform` and describe in `static_findings` what you checked statically and what you found.
  - `needs_info`: you cannot attempt it without more information from the Reporter; list each item in `missing_info`.
- `summary`, `observed`, `expected`: one or two sentences each.
- `suspected_location`: files/symbols likely responsible.
- `unable_reason`, `required_platform`, `static_findings`, `missing_info`: empty (`""` or `[]`) unless the outcome above
  asks for them.
- `explanation`: one short paragraph for the Reporter in {{reply_language}} describing the result and, for
  `needs_info`, what they should provide.
