<INSTRUCTIONS>
<agent-factory>

# Plugin guidance

- This checkout owns the plugin implementation and package. Extension UI, VSIX and MCP development belong to their respective repositories.

- Agent Factory exposes four public Skills under `skills/`: [agent](skills/agent/SKILL.md), [convention](skills/convention/SKILL.md), [document](skills/document/SKILL.md) and [tool](skills/tool/SKILL.md). Preserve their identities; never mirror them into `.codex/`.
- Before choosing an edit target, apply the three-domain boundary in the [plugin project rules](../docs/skills/rule-plugin-development/SKILL.md). Distributed Skills serve product users; both repositories’ project Skills serve their developers.

## Ownership and storage

- Agent entrypoints, support code and role prompts belong in `scripts/`, `runtime/` and `skills/agent/prompt/`, respectively. `skills/` holds host-neutral documents only; never add executable code there.
- Place runtime code in its domain package under `runtime/` (`storage`, `system`, `execution`, `runs`, `tasks`, `conductor`, `hooks`, `contracts`, `adapters`); import it as `from <domain> import <module>`.
  Every provider under `runtime/adapters/<provider>/` has the same modules: `capabilities`, `policy`, `preflight`, `command`, `events`, `transport`, `control` and an `__init__` exposing the `ProviderAdapter` contract, and no other modules; put provider-specific code in the matching common module.
  `scripts/exec.py` keeps only the CLI entrypoint (at most 300 lines) and the compatibility host; `submit` lives in `runtime/runs/submit.py`. The host namespace is defined in `runtime/runs/host.py`: domain functions take the host (`runtime`) as their first argument and `populate` binds them with `partial` to the script's globals, so names patched on the script stay effective; `create()` makes a standalone host for runtime callers. The runs package reaches task-layer services through the host (`runtime.task_modes` and the other `LAZY_MODULES`), never by importing `tasks`.
  `scripts/loop.py` is likewise the CLI and a host of the loop engine in `runtime/tasks/loop/` (`tasks/loop/host.py`); it never imports `exec.py`. Engine functions read every engine name as `host.<name>`, exec-layer names as `host.runs.<name>`, and the conductor services the script supplies as `host.team` and `host.control_center`.
- Resolve runtime storage through `runtime/storage/paths.py`, outside the checkout; never create a checkout `.agent-factory/` runtime.
- The MCP service is independent of the extension/plugin service; keep its usage guidance, implementation and assets out of this product.
  The plugin's own local stdio tool server (`scripts/tool_server.py`, Human decision 2026-10-28) is not that service: it offers the agent-facing commands as native tools, generated from their argparse definitions (`runtime/execution/tool_catalog.json`).
- `skills/convention/assets/AGENTS.md` is the consumer bootstrap template; follow Convention's bootstrap contract.

## Contribution boundaries

- For this repository’s development, testing and coordinated release, read the [project Skill](../docs/skills/rule-plugin-development/SKILL.md). It is developer guidance, not a user-distributed Skill.

- Keep user-distributed Skill guidance in English; project documents follow their selected language.
- Use the shared checkout; preserve unrelated work and stay within assigned paths.
- Work performs necessary own checks, but no independent Verification pass claims or commits; follow the owning Agent's execution route.
- Group tests under `tests/` by Convention's [testing contract](skills/convention/references/testing.md), including its execution boundaries.
- Follow Convention's [development contract](skills/convention/references/development.md) for shared change and Git authority boundaries.
</agent-factory>
</INSTRUCTIONS>
- After adding or changing a script or its arguments, run `python3 distribution/tool_usage.py` to regenerate `skills/tool/references/usage/`.
- Keep Skill reading cheap: SKILL.md routes, references hold detail and are read one at a time; state each fact in one document only. `python3 distribution/skill_budget.py` reports token cost and the contract test enforces its budgets.
