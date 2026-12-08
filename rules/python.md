# Python coding guidelines

* Prioritize code correctness, clarity, and maintainability. Speed and cleverness are secondary unless explicitly required.
* Prefer simple, direct code over clever abstractions.
* Do not write comments that merely summarize what the code does. Comments should explain why something is done when the reason is non-obvious.
* Prefer implementing functionality in existing files unless introducing a genuinely new logical component. Avoid creating many small files.
* Use descriptive names. Avoid abbreviations like `cfg`, `ctx`, `res`, `q`, or `tmp` unless they are conventional in the local context.
* Prefer explicit control flow over overly compact expressions.
* Use type hints for public functions, important internal functions, dataclasses, and complex data structures.
* Prefer `dataclass`, `TypedDict`, `Protocol`, `Enum`, and `StrEnum` when they make the domain model clearer.
* Prefer `pathlib.Path` over stringly-typed filesystem paths.
* Prefer `subprocess.run(..., check=True)` over ignoring return codes.
* Do not silently discard errors. Avoid broad `except Exception: pass`.
* When catching exceptions:
  - Catch the narrowest exception type possible.
  - Add context when re-raising.
  - Log the error if it is intentionally non-fatal.
  - Do not hide failures that the caller or user needs to know about.
* Prefer raising clear domain-specific exceptions over returning ambiguous `None` or `False` for failure.
* Avoid mutable default arguments. Use `None` and initialize inside the function.
* Avoid global mutable state unless there is a clear reason.
* Keep functions small enough to understand, but do not split code into tiny functions just for the sake of splitting.
* Prefer early returns over deeply nested conditionals.
* Prefer dependency injection for things that touch the filesystem, network, clock, randomness, or external services.
* Avoid side effects in constructors. Keep object initialization cheap and predictable.
* For async code:
  - Do not block the event loop with synchronous I/O or CPU-heavy work.
  - Propagate errors to the caller/UI layer when the user needs meaningful feedback.
  - Prefer `asyncio.TaskGroup` for structured concurrency when available.
  - Avoid fire-and-forget tasks unless their lifecycle and error handling are explicit.
* Never use bare `assert` for runtime validation of user input or external data. Use explicit checks and raise appropriate exceptions.
* Validate external inputs at boundaries: CLI args, API responses, files, environment variables, model outputs, and user-provided data.
* Prefer `match` only when it improves readability over `if`/`elif`.
* Prefer f-strings for formatting.
* Prefer `enumerate`, `zip`, comprehensions, and generator expressions when they improve clarity.
* Avoid premature optimization. If performance matters, measure first.
* Avoid creative additions unless explicitly requested.
* Tests should cover behavior, edge cases, and failure paths. Do not only test the happy path.
* Keep public APIs boring, predictable, and hard to misuse.

## Code Standards

- Python ≥ 3.14 with full type annotations
- Use `from __future__ import annotations` only where needed: files with forward references, TYPE_CHECKING blocks, or complex type annotations
- 2-space indentation, never tabs
- Imports at module level — never inside functions or test bodies
- Never use bare `except` — always specify the exception type
- Minimize `# type: ignore` — fix types properly instead
- No abbreviations in variable names (`queue` not `q`)
- No comments that summarize what code does — only explain non-obvious *why*
- Prioritize clarity over cleverness
- Follow existing patterns; maintain consistency across the codebase

## Docstring Standards

Follow lightweight Google style — type annotations already document types, so docstrings should only add what the signature cannot express.

- **Module**: one or two sentences max; purpose only, no RST/NumPy section headers.
- **Class**: one-line summary. Add a short paragraph only when behavior is non-obvious from the name and type annotations.
- **Dataclass `Attributes:`**: never — field names and type annotations are self-documenting.
- **Method `Args:`**: omit when parameters are obvious from names and types. Add only when behavior differs from what the signature implies (e.g., a flag that is silently ignored, a surprising default).
- **Method `Returns:`**: include only for non-obvious return shapes (tuples, composite objects). Skip when the return type annotation is sufficient.
- **`Raises:`**: always include — callers need it.

## Module & Package Standards

- Prefer implementing functionality in existing files unless it is a genuinely new logical component
- Avoid creating many small files
- `__init__.py` exports (`__all__`) are a DX surface for framework *users*, not internal convenience — curate ruthlessly; the framework itself imports directly from modules

## Testing Standards

- Each test: atomic, self-contained, covers a single piece of functionality
- Use parameterization for multiple examples of the same behavior
- Use separate tests for distinct functionality
- `asyncio_mode = "auto"` is set globally — never add `@pytest.mark.asyncio` to individual tests
- Run pytest after any significant change
- Every new feature needs corresponding tests


## Required Development Workflow

**CRITICAL**: Always run these commands before committing:

```bash
uv sync                       # Install dependencies
uv run prek run --all-files   # Lint (ruff) + type check (ty)
uv run pytest                 # Run tests
```

All must pass — enforced by CI.

### Build Guidelines

- Use `uv run prek run --all-files` for the full lint/type check path.
- Use `uv run pytest` for the full test suite.
- Prefer `uv run ...` over directly invoking project Python tools.
