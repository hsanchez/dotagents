# Runtime architecture

dotagents separates reusable package assets from generated output in a
consuming repository.

```text
dotagents package       source assets and provider adapters
.agents/                managed runtime
.agents/skills/         selected shared skills
.agents/scripts/        selected shared scripts
.agents/providers/      provider adapters and configuration
.agents/dotagents.lock  ownership and drift record
.rules                  generated shared rules
.rules.local            repository-specific extension
provider files          generated provider-facing links and files
```

The renderer combines `rules/rules.md`, the selected `rules/<language>.md` files
in selection order, and `.rules.local` when present. Provider links resolve
to the generated `.rules`. The lockfile stores the ordered language selection
alongside providers. The `Skillfile` selects skills.

```mermaid
flowchart TD
    common["rules/rules.md"] -->|1. Common rules| renderer["dotagents rules renderer"]
    languages["Selected language packs"] -->|2. In selection order| renderer
    local[".rules.local (optional)"] -->|3. Local rules| renderer
    renderer --> generated[".rules in target repository"]
    generated ---|symlink target for| agents["AGENTS.md"]
    generated ---|with Claude selected| claude["CLAUDE.md"]
    generated ---|with Codex selected| codex["CODEX.md"]
    generated ---|with Gemini selected| gemini["GEMINI.md"]
```

The consuming repository does not receive the full package source tree. It
receives only the runtime required by its selected providers and skills.

Do not edit managed `.agents/*` files directly. Change package sources or the
`Skillfile`, then run `sync` or `update`. Use `dotagents rules set` to change
the language selection. The lockfile records ownership for cleanup and drift
detection.
