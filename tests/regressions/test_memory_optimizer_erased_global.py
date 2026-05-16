"""
Regression for stale GlobalVariable wrappers after module optimization.

LLVM module passes can delete unused globals. A Python Value wrapper created
before the pass then holds a dangling LLVMValueRef. On Windows, calling
Value.delete_global() on that wrapper reached LLVMDeleteGlobal with freed
storage and crashed with an access violation.

The binding tracks the parent module for global-variable wrappers. If a module
pass has already removed the global, using the stale wrapper raises
LLVMMemoryError before calling LLVM-C.
"""

import llvm


def expect_memory_error(action, expected: str):
    try:
        action()
    except llvm.LLVMMemoryError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError("expected LLVMMemoryError")


def test_stale_global_after_optimizer_removed_it_raises_memory_error():
    with llvm.create_context() as ctx:
        with ctx.create_module("optimizer_erased_global") as mod:
            i8 = ctx.types.i8
            g = mod.add_global(ctx.types.array(i8, 0), "RAM")

            mod.optimize("default<O3>")

            assert mod.get_global("RAM") is None
            expect_memory_error(lambda: g.users, "erased")
            expect_memory_error(lambda: g.delete_global(), "erased")
            expect_memory_error(lambda: g.name, "erased")


if __name__ == "__main__":
    test_stale_global_after_optimizer_removed_it_raises_memory_error()
    print("test_stale_global_after_optimizer_removed_it_raises_memory_error: PASSED")
