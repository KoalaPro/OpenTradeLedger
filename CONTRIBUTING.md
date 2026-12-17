# Contributing to OpenTradeLedger

Thank you for your interest in contributing to **OpenTradeLedger (交易账本)**!

This project is designed around two core principles:
1. **Strict Read-Only Safety**: Every exchange client must only issue `GET` requests against explicitly allowlisted read-only endpoints.
2. **Zero-Hardcode Extensibility**: Adding a new exchange must not require editing hardcoded counts or UI lists in the frontend.

---

## Adding a New Read-Only Exchange Adapter

You can add support for a new exchange (for example, Kraken) in **4 steps**:

### 1. Create the Independent Exchange Package (`client.py` + `sync.py` + `accounting.py`)
Every exchange owns a self-contained directory under `backend/src/opentradeledger/adapters/<venue_id>/` with zero cross-venue imports:
- `client.py`: Define an explicit `ALLOWED_READONLY_PATHS` allowlist and call:
  ```python
  from opentradeledger.security.readonly_guard import assert_readonly_request

  assert_readonly_request("GET", path, allowed_paths=ALLOWED_READONLY_PATHS)
  ```
- `sync.py`: Pull balances, fills, rebates, deposits/withdrawals, and optional copy/stock streams into `store.venue_scope("<venue_id>")` (`otl_venue_kv` & `otl_venue_records`), returning a `VenueSyncOutcome`.
- `accounting.py`: Build a self-contained `VenueLedgerBundle` (`0.00` closed-loop residual, per-leg entry/exit fees, daily PnL, and fee matrix row).

### 2. Implement `BaseExchangeAdapter`
In `backend/src/opentradeledger/adapters/<venue_id>/adapter.py`, subclass `BaseExchangeAdapter` and declare its `AdapterMeta`:

```python
class ExampleAdapter(BaseExchangeAdapter):
    meta = AdapterMeta(
        venue_id="example",
        display_name="Example Exchange",
        display_name_zh="示例交易所",
        color_token="example",
        requires_passphrase=False,
        capabilities=ExchangeCapabilities(futures=True, rebates=True),
        api_base_url="https://api.example.com",
        docs_url="https://docs.example.com",
    )

    def create_client(self, cred: ExchangeCredentialRecord) -> ExampleReadOnlyClient:
        ...

    async def test_connection(self, cred: ExchangeCredentialRecord) -> dict[str, Any]:
        client = self.create_client(cred)
        try:
            ...
        finally:
            await client.aclose()
```

Import the adapter in `adapters/registry.py` and register it in `build_default_registry()`. Keep the implementation inside its own package.

### 3. Optional: Add Env Var Mapping & Brand Color
- Add `EXAMPLE_API_KEY` / `EXAMPLE_API_SECRET` placeholders to `.env.example` and `vault.py`'s `import_from_dotenv()`.
- Optionally add brand accent CSS variables `--v-example-bg` and `--v-example-fg` in `web/src/styles/theme.css` (unconfigured venues automatically fall back to a clean neutral badge).

### 4. Write Tests & Run the Quality Gate
Add unit tests in `backend/tests/test_adapters_registry.py` covering:
- Registry discovery of the new adapter
- Signature / request formatting (using mocked HTTP transport — no live network calls in tests)
- Strict rejection of `POST` / order / withdrawal paths by `assert_readonly_request`
- Per-leg entry & exit fee normalization

### Keep changes local to the feature

Keep exchange-specific receipts and calculations in their own package. Separate HTTP transport and pagination from offline calculations. Place new UI behavior in a focused component or hook. Keep runtime UI imports out of `web/src/lib`.

After installing dependencies, run `python scripts/check_architecture.py --base HEAD`. Production Python and TypeScript files have a 700-line limit. Functions and components have a 250-line limit. Existing larger units have individual ceilings in `scripts/architecture_limits.json`. When a refactor shrinks one, run `python scripts/check_architecture.py --tighten --base HEAD` and commit the lower ceilings. CI checks the limits against the base revision.

For accounting changes, include a regression case with synthetic data. For structural changes, compare individual fills, fees, rebates, daily amounts and totals on identical inputs.

Before opening a pull request, run the checks below.

```bash
python scripts/check_architecture.py --base HEAD
python scripts/privacy_audit.py
pytest -q backend/tests
cd web && npm run typecheck && npm run test && npm run build
```

---

## Privacy & Security Rules for Contributors

- **Never** commit real API keys, account UIDs, personal balances, database files (`.db`), `.env` files, or local absolute filesystem paths.
- `scripts/privacy_audit.py` must return `OK (0 findings)` on every commit.
- Never relax `assert_readonly_request()` or add write/order/withdrawal endpoints to any exchange client.
