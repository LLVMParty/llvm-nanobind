"""
Regression for LLVM fatal errors terminating the Python interpreter
(see DEOBFUSCATION_ISSUES.md, issue 5).

ROOT CAUSE:
Passes and code generation report unrecoverable conditions with
`report_fatal_error()`, which prints `LLVM ERROR: ...` and calls abort(). Python
cannot catch that. Examples:

- `instcombine` in a textual pipeline verifies that it reached a fixpoint and
  aborts with "Instruction Combining on f did not reach a fixpoint after 1
  iterations" (use `instcombine<no-verify-fixpoint>` to disable the check).
- The `verify` pass aborts with "Broken module found, compilation aborted!".
- Code generation aborts for e.g. an unknown GC strategy.

EXPECTED BEHAVIOUR:
The bindings install an LLVM fatal error handler. While passes or code
generation run on behalf of Python, a fatal error is raised as
`llvm.LLVMFatalError` (a subclass of `llvm.LLVMError`) and the process keeps
running. Wrappers for instructions of the module expire as after any other pass
run, because the IR may have been modified before the error.
"""

import llvm


BROKEN = "Broken module found"


def expect_fatal_error(action, expected: str):
    try:
        action()
    except llvm.LLVMFatalError as exc:
        assert isinstance(exc, llvm.LLVMError)
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError("expected LLVMFatalError")


def expect_memory_error(action, expected: str):
    try:
        action()
    except llvm.LLVMMemoryError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError("expected LLVMMemoryError")


def add_broken_function(ctx, mod, name: str = "broken"):
    """`define i32 @broken() { ret void }`, which the verifier rejects."""
    fn = mod.add_function(name, ctx.types.function(ctx.types.i32, []))
    with fn.append_basic_block("entry").create_builder() as b:
        ret = b.ret_void()
    return fn, ret


def add_valid_function(ctx, mod, name: str = "valid"):
    i32 = ctx.types.i32
    fn = mod.add_function(name, ctx.types.function(i32, [i32]))
    with fn.append_basic_block("entry").create_builder() as b:
        b.ret(b.add(fn.get_param(0), i32.constant(1), "sum"))
    return fn


def test_fatal_error_is_a_catchable_llvm_error():
    assert issubclass(llvm.LLVMFatalError, llvm.LLVMError)
    assert issubclass(llvm.LLVMFatalError, Exception)
    assert not issubclass(llvm.LLVMFatalError, llvm.LLVMMemoryError)


def test_module_optimize_fatal_error_raises():
    with llvm.create_context() as ctx, ctx.create_module("fatal_optimize") as mod:
        fn, ret = add_broken_function(ctx, mod)
        assert not mod.verify()

        expect_fatal_error(lambda: mod.optimize("verify"), BROKEN)
        expect_fatal_error(lambda: mod.run_passes("verify"), BROKEN)

        # Passes ran, so instruction wrappers expired; globals are still there.
        expect_memory_error(lambda: ret.name, "passes ran")
        assert fn.name == "broken"
        assert "ret void" in mod.to_string()


def test_function_optimize_fatal_error_raises():
    with llvm.create_context() as ctx, ctx.create_module("fatal_function") as mod:
        fn, ret = add_broken_function(ctx, mod)
        other = add_valid_function(ctx, mod)

        expect_fatal_error(lambda: fn.optimize("verify"), "Broken function found")
        expect_memory_error(lambda: ret.name, "passes ran")

        # The rest of the module is unaffected.
        other.optimize("verify")
        other.optimize("instcombine<no-verify-fixpoint>")


def test_module_can_be_repaired_after_fatal_error():
    with llvm.create_context() as ctx, ctx.create_module("fatal_repair") as mod:
        i32 = ctx.types.i32
        fn, _ = add_broken_function(ctx, mod)
        expect_fatal_error(lambda: mod.optimize("verify"), BROKEN)

        # Nothing from before the error is trusted: look the IR up again.
        ret = fn.entry_block.terminator
        ret.erase_from_parent()
        with fn.entry_block.create_builder() as b:
            b.ret(i32.constant(7))

        assert mod.verify(), mod.verification_error
        mod.optimize("verify")
        mod.optimize("default<O2>")
        assert "ret i32 7" in mod.to_string()


def test_codegen_fatal_error_raises():
    with llvm.create_context() as ctx:
        with ctx.parse_ir(
            'define void @f() gc "nonexistent" {\n  ret void\n}\n'
        ) as mod:
            assert mod.verify(), mod.verification_error
            expect_fatal_error(lambda: mod.emit_object(), "unsupported GC")
            expect_fatal_error(lambda: mod.emit_assembly(), "unsupported GC")


def test_process_keeps_working_after_fatal_errors():
    for round in range(5):
        with llvm.create_context() as ctx:
            with ctx.create_module(f"broken{round}") as broken:
                add_broken_function(ctx, broken)
                expect_fatal_error(lambda: broken.optimize("verify"), BROKEN)
            with ctx.create_module(f"valid{round}") as valid:
                fn = add_valid_function(ctx, valid)
                valid.optimize("default<O2>")
                valid.optimize("verify")
                assert valid.verify(), valid.verification_error
                assert len(valid.emit_object()) > 0
                assert fn.name == "valid"


def test_ordinary_pipeline_errors_are_not_fatal_errors():
    with llvm.create_context() as ctx, ctx.create_module("bad_pipeline") as mod:
        add_valid_function(ctx, mod)
        try:
            mod.optimize("no-such-pass")
        except llvm.LLVMFatalError:
            raise AssertionError("unknown pass must not be reported as fatal")
        except llvm.LLVMError as exc:
            assert "no-such-pass" in str(exc)
        else:
            raise AssertionError("expected LLVMError")


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
