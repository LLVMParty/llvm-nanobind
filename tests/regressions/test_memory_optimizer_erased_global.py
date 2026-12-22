"""
Regression for stale GlobalVariable wrappers after module optimization.

LLVM module passes can delete unused globals. A Python Value wrapper created
before the pass then holds a dangling LLVMValueRef. On Windows, calling
Value.delete_global() on that wrapper reached LLVMDeleteGlobal with freed
storage and crashed with an access violation.

The binding tracks the parent module for global-variable wrappers. If a module
pass has already removed the global, using the stale wrapper raises
LLVMMemoryError before calling LLVM-C. The same applies to globals that were
deleted through another wrapper or replaced while linking.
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


def test_global_deleted_through_another_wrapper_raises_memory_error():
    with llvm.create_context() as ctx:
        i32, ptr = ctx.types.i32, ctx.types.ptr
        with ctx.create_module("deleted_globals") as mod:
            kept = mod.add_global(i32, "kept")
            kept_metadata = kept.as_metadata()
            deleted = [mod.add_global(i32, f"g{i}") for i in range(3)]
            fn = mod.add_function("f", ctx.types.function(i32, [i32]))
            resolver = mod.add_function("resolver", ctx.types.function(ptr, []))
            ifunc = mod.add_global_ifunc("i", fn.function_type, 0, resolver)
            param = fn.get_param(0)
            alias_fn, alias_ifunc = mod.get_function("f"), mod.get_named_global_ifunc("i")
            assert alias_fn is not None and alias_ifunc is not None

            for g in deleted:
                other = mod.get_global(g.name)
                assert other is not None
                other.delete_global()
                expect_memory_error(lambda: g.name, "erased")
                assert kept.name == "kept"

            alias_ifunc.erase_from_parent_ifunc()
            expect_memory_error(lambda: ifunc.name, "erased")
            alias_fn.erase()
            expect_memory_error(lambda: fn.name, "erased")
            expect_memory_error(lambda: param.name, "erased")

            # Everything else is unaffected, including globals added later on.
            added = mod.add_global(i32, "added")
            mod.add_global(i32, "temporary").delete_global()
            assert [added.name, kept.name] == ["added", "kept"]
            assert resolver.name == "resolver"
            str(kept_metadata)


def test_declarations_replaced_by_linking_raise_memory_error():
    with llvm.create_context() as ctx:
        with ctx.parse_ir(
            "@g = external global i32\n@kept = global i32 1\ndeclare void @f()"
        ) as mod:
            g, kept, fn = (
                mod.get_global("g"),
                mod.get_global("kept"),
                mod.get_function("f"),
            )
            assert g is not None and kept is not None and fn is not None
            with ctx.parse_ir(
                "@g = global i32 2\ndefine void @f() {\n  ret void\n}"
            ) as src:
                mod.link_module(src)
            expect_memory_error(lambda: g.name, "erased")
            expect_memory_error(lambda: fn.name, "erased")
            assert kept.name == "kept"
            linked = mod.get_function("f")
            assert linked is not None and not linked.is_declaration


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
