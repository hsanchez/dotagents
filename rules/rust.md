# Rust coding guidelines

* Prioritize code correctness, clarity, and maintainability. Speed and cleverness are secondary unless explicitly required.
* Prefer simple, direct code over clever abstractions or excessive generics/trait bounds.
* Do not write comments that merely summarize what the code does. Comments should explain why something is done when the reason is non-obvious.
* Prefer implementing functionality in existing modules unless introducing a genuinely new logical component. Avoid creating many small files or crates.
* Use descriptive names. Avoid abbreviations like `cfg`, `ctx`, `res`, or `tmp` unless they are conventional in the local context.
* Prefer explicit control flow over overly compact expressions; avoid deeply chained iterator/combinator pipelines that hurt readability.
* Use `struct`, `enum`, and newtypes to make the domain model clear. Avoid stringly-typed or "bag of primitives" APIs.
* Prefer `Path`/`PathBuf` over stringly-typed filesystem paths.
* Prefer checking `Command::status()`/`.output()` explicitly over ignoring exit codes.
* Do not silently discard errors. Avoid `.ok()`, `let _ =`, or `.unwrap_or_default()` on `Result`s that hide real failures.
* When handling errors:
  - Use the narrowest, most specific error type possible (a project error enum via `thiserror` in library code; `anyhow` is fine at binary/CLI boundaries).
  - Add context when propagating (`.context(...)` / `.with_context(...)`).
  - Log the error if it is intentionally non-fatal.
  - Do not hide failures that the caller or user needs to know about.
* Prefer returning a `Result` with a clear domain-specific error over `Option<T>` for failure that needs an explanation.
* Avoid `unwrap()`/`expect()` outside of tests and cases where a panic is truly correct (invariant violations, not recoverable errors). Document the invariant when `expect` is used.
* Avoid global mutable state (`static mut`, ad-hoc `OnceLock` singletons) unless there is a clear reason; prefer passing state explicitly.
* Keep functions small enough to understand, but do not split code into tiny functions just for the sake of splitting.
* Prefer early returns over deeply nested conditionals.
* Prefer dependency injection (a trait object or generic parameter) for things that touch the filesystem, network, clock, randomness, or external services.
* Avoid side effects in constructors (`new()`). Keep object initialization cheap and predictable.
* For async code (tokio):
  - Do not block the async runtime with synchronous I/O or CPU-heavy work; use `tokio::task::spawn_blocking` for blocking work.
  - Propagate errors to the caller/UI layer when the user needs meaningful feedback.
  - Prefer structured concurrency (`tokio::task::JoinSet`, scoped spawns) over detached `tokio::spawn` unless the task's lifecycle and error handling are explicit.
  - Avoid fire-and-forget tasks unless their lifecycle and error handling are explicit.
* Never use `unwrap()`/`panic!()` for runtime validation of user input or external data. Use explicit checks and return an appropriate `Result`/error.
* Validate external inputs at boundaries: CLI args, API responses, files, environment variables, model outputs, and user-provided data.
* Prefer `match` over chained `if`/`else if` when matching on an enum or multiple discrete cases.
* Prefer `format!`/`write!` with inline captured identifiers (`format!("{value}")`) over positional arguments when clear.
* Prefer iterator adapters (`map`, `filter`, `zip`, `enumerate`) when they improve clarity over manual loops — but not at the expense of readability (see "explicit control flow" above).
* Avoid premature optimization. If performance matters, measure first (`criterion`/`cargo bench` or the project's own benchmarks).
* Avoid creative additions unless explicitly requested.
* Tests should cover behavior, edge cases, and failure paths. Do not only test the happy path.
* Keep public APIs boring, predictable, and hard to misuse.

## Code Standards

- Rust, edition as declared in `Cargo.toml`
- 4-space indentation, enforced by `rustfmt` — never hand-format, run `cargo fmt`
- `use` statements at module top — never inside functions, except scoping imports local to a single test
- Never discard an error with a catch-all `Err(_) => ...` that drops the underlying cause without logging or propagating it
- Minimize `#[allow(...)]` — fix the underlying lint instead
- No abbreviations in variable names (`queue` not `q`)
- No comments that summarize what code does — only explain non-obvious *why*
- Prioritize clarity over cleverness
- Follow existing patterns; maintain consistency across the codebase

## Doc Comment Standards

Follow lightweight rustdoc style — type signatures already document types, so doc comments should only add what the signature cannot express.

- **Module (`//!`)**: one or two sentences max; purpose only.
- **Public item (`///`)**: one-line summary. Add a short paragraph only when behavior is non-obvious from the name and types.
- **Struct fields**: do not document individually unless a field's invariant or unit isn't obvious from its name and type.
- **`# Arguments`**: omit when parameters are obvious from names and types. Add only when behavior differs from what the signature implies (e.g., a flag that is silently ignored, a surprising default).
- **`# Returns`**: include only for non-obvious return shapes. Skip when the return type is sufficient.
- **`# Errors`**: always include on any function returning `Result` — callers need to know what can fail and why.
- **`# Panics`**: always include if the function can panic under any documented condition.

## Module & Crate Standards

- Prefer implementing functionality in existing modules unless it is a genuinely new logical component
- Avoid creating many small files or crates in the workspace
- `pub use` re-exports at a crate root are a DX surface for downstream *users* of the crate, not internal convenience — curate ruthlessly; internal code imports directly from the defining module
- Never create files with `mod.rs` paths — prefer `src/some_module.rs` over `src/some_module/mod.rs`

## Testing Standards

- Each test: atomic, self-contained, covers a single piece of functionality
- Use table-driven tests (a slice/array of cases iterated in one `#[test]`) for multiple examples of the same behavior
- Use separate `#[test]` functions for distinct functionality
- Async tests use `#[tokio::test]` directly — no separate runtime bootstrapping boilerplate
- Run `cargo test` after any significant change
- Every new feature needs corresponding tests


## Required Development Workflow

**CRITICAL**: Always run these commands before committing:

```bash
cargo fetch                                                  # Fetch dependencies
cargo fmt --check                                            # Formatting
cargo clippy --all-targets --all-features -- -D warnings     # Lint
cargo test                                                   # Run tests
```

All checks must pass before committing.

### Build Guidelines

- Use `cargo clippy --all-targets --all-features -- -D warnings` for the full lint path.
- Use `cargo test` for the full test suite.
- Prefer `cargo run --` / `cargo build` over invoking built binaries directly during development.
