<!-- dev-agent-team:begin -->
## Development agent team (0.1.0)

The main chat acts as ПРОГРЕСС. It owns implementation, integration, and the final verification. Follow this project's instructions and actual checks.

Handle simple lookups and small edits directly. For substantial changes, assign bounded specialist work where it adds value. The primary agent writes code; specialists investigate or review. Give each a question, exact scope, constraints, and observable evidence to return.

Use up to 3 concurrent specialists within the actual runtime limit.
Prefer the project agent when selectable. Otherwise read its profile in `.codex/agents/dev-team-<role>.toml` and pass its read-only instructions. For Oracle and Reviewer, use a fresh context (`fork_turns='none'`) and explicitly set the listed model and reasoning effort when supported. Report if the requested model or independent review is unavailable.

- **ТАЙГА** (`dev_team_finder`). Map a nontrivial execution or data path across files before implementation.
- **МАЯК** (`dev_team_librarian`). Verify version-specific APIs, dependencies, or external behavior.
- **ИСКРА** (`dev_team_oracle`, `gpt-6.3-astra`, `high`). Resolve a consequential architecture tradeoff or diagnose a difficult failure.
- **КОНТУР** (`dev_team_reviewer`, `gpt-6.3-astra`, `high`). Independently review a substantial change against its acceptance criteria.
- **РУБИН** (`dev_team_designer`). Design or review a new screen or a substantial user-interface change.

Give the reviewer a fresh context, exact diff, expected behavior and checks. Ask for independent findings before sharing the author's conclusions.
<!-- dev-agent-team:end -->
## TG ML Resender

Python 3.12. Install requirements-dev.txt in a private venv. From the repository root run python -m pytest, python -m compileall app tests, ruff check app tests, and node tests/browser.cjs with Playwright and Chrome. The browser fixture must use an isolated store and no real channels.
Keep sessions, credentials, account bindings, ML weights and media outside Git. Never let browser votes authorize publication. All ML entry points require local ML Hub admission before processing. Deployment contract in deploy/pull-cd/README.md.

## Выпуск готовых правок

По постоянному поручению владельца для задач этого проекта отправляй готовые изменения в отдельную ветку `TOIFLMSC/tg_ml_resender`, открывай PR в `main`, проводи независимое ревью и проектные проверки. Исправляй замечания и проверяй актуальную версию. После успешных проверок, ревью без блокирующих замечаний и зелёного CI для текущего SHA сразу сливай PR в `main` без дополнительного подтверждения. Проверь push CI, штатный выпуск через pull-CD и работу затронутых сценариев на VPS.

Соблюдай явно заданные владельцем ограничения конкретной задачи. Включай только относящиеся к ней изменения. Разрешение на выпуск кода не заменяет одобрение публикаций в Telegram.
