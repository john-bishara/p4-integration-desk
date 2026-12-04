# Learn by building: rewrite the webhook receiver and signature check yourself

The original plan was for me (John) to write this part by hand. In this version Claude Code wrote it, and that is what the README says. This page turns it into an exercise I can do later, so that I can explain every line in an interview from my own experience.

## What to rewrite

| File | What it does | Tests |
|---|---|---|
| `desk/signatures.py` | `verify_github`, `verify_stripe`, `sign_github`, `sign_stripe` | `tests/test_signatures.py` |
| `desk/receiver.py` | `receive()`: size limit, signature, JSON, required fields, store every delivery, enqueue (idempotency) and answer 200; the handler runs later in `desk/worker.py` | `tests/test_receiver.py` |

Both test files are marked `@pytest.mark.handwritten`.

## How to do the exercise

1. Make a branch: `git switch -c learn/receiver`.
2. In `desk/signatures.py`, keep the function names, `SigResult` and the docstring, and delete the function bodies (put `raise NotImplementedError`).
3. Run only these tests: `python start.py pytest -q -m handwritten`. They fail.
4. Write the code until they pass. Rules for myself:
   - Read GitHub's "Validating webhook deliveries" page and Stripe's "Verify webhook signatures" page first.
   - Use `hmac.new(secret, message, hashlib.sha256).hexdigest()` and `hmac.compare_digest`.
   - Stripe signs `f"{t}." + body` (bytes), may send several `v1=` values, and the timestamp must be at most 300 s old.
5. Do the same for `receive()` in `desk/receiver.py`. Hint: claim the event id *before* running the handler, and release the claim if the handler fails.
6. Compare my version with the original (`git diff main -- desk/signatures.py`) and write down what I did differently and why.

## Why the Stop hook excludes these tests

The project's local check list (kept out of the repo) runs `pytest -m "not handwritten"`. While I am rewriting the code, the tests are supposed to fail, and the hook must not make Claude "fix" them by writing the code for me. CI on GitHub still runs **all** tests, so `main` stays correct.

When my version passes, remove `-m \"not handwritten\"` from the local check list (kept out of the repo).

## Questions I should be able to answer afterwards

- Why must the HMAC be computed on the raw bytes, not on parsed JSON?
- What does `compare_digest` protect against?
- Why do we check every `v1=` value instead of stopping at the first match?
- What happens when a handler times out halfway? Will the provider's retry be processed?
- Why is a duplicate answered with 200?
