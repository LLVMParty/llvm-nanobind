# Stale instruction wrapper after `Module.optimize()` crash

**Status:** fixed with pass epochs (fix direction 2 below). See "Pass Epochs" in
`memory-model.md` for the resulting contract.

## Source

Observed while implementing BinaryShield devirtualization in `binaryshield-lifter/devirt.py`.

The devirtualizer kept a Python `Value` wrapper for an `alloca`, ran `Module.optimize()`, then reused that wrapper when rewriting memory references. LLVM had erased the alloca during optimization. The wrapper stayed live and could still be passed to builder APIs.

## Symptom

With `python -X faulthandler`, the failing run produced:

```text
Windows fatal exception: access violation

Current thread ... (most recent call first):
  File "C:\CodeBlocks\binaryshield-lifter\devirt.py", line 997 in recover_ir
  File "C:\CodeBlocks\binaryshield-lifter\devirt.py", line 1099 in main
  File "C:\CodeBlocks\binaryshield-lifter\devirt.py", line 1105 in <module>
```

A smaller local reproducer showed the stale wrapper printing as `<badref>` and the builder emitting invalid IR:

```llvm
store i64 7, ptr <badref>, align 4
```

Calling `Module.verify_or_raise()` on that IR can dereference freed LLVM storage and crash the process.

## Regression test

```bash
uv run tests/regressions/test_memory_stale_instruction_after_optimize.py
```

The original crash is `test_stale_operand_raises_instead_of_crashing`. The test
is pure Python and uses only the `llvm` module.

## Root cause

`Module.optimize()` can erase instructions while Python wrappers for those instructions remain alive. The binding did not invalidate the instruction wrappers owned by the optimized module. A stale wrapper could then be used as an operand in later builder calls.

This is a memory-safety footgun: Python code can accidentally pass a dangling `LLVMValueRef` back into LLVM-C.

## Expected behavior

Any use of a wrapper for an instruction erased by optimization should raise `llvm.LLVMMemoryError` before calling LLVM-C.

Fix directions considered:

1. Invalidate all instruction wrappers associated with a module when `Module.optimize()` or `Function.optimize()` runs.
2. Track an optimization epoch on the module/function and make instruction wrappers from older epochs require relookup or raise.
3. Add explicit validation in builder APIs to reject operands whose wrappers are known erased or stale.

The safe contract matters more than preserving stale wrapper usability. Users can re-discover instructions from the optimized module after a pass if needed.
