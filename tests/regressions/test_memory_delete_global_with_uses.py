"""
Regression for deleting a GlobalVariable that still has users
(see DEOBFUSCATION_ISSUES.md, issue 6).

ROOT CAUSE:
`Value.delete_global()` called LLVMDeleteGlobal without looking at the users of
the global. LLVM only asserts that a deleted value is unused, and release builds
compile assertions out, so every remaining user was left with an operand
pointing at freed memory:

- An instruction user printed as `load i8, ptr <badref>` and could crash in any
  later pass, verifier run or print.
- A constant expression such as `getelementptr (i8, ptr @RAM, i64 4096)` stays
  registered in the context after its last instruction user is gone. It kept
  `has_uses` True and was left dangling in the same way.

EXPECTED BEHAVIOUR:
- `delete_global()` raises LLVMAssertionError while the global has live users,
  and leaves the IR untouched.
- Dead constant users do not block deletion. They are detached first, which is
  what `GlobalValue::removeDeadConstantUsers()` does in the C++ API.
- `is_constant_used` (C++ `Constant::isConstantUsed()`) tells both cases apart,
  unlike `has_uses`.
- Wrappers for constants that referred to the deleted global raise
  LLVMMemoryError instead of reading freed memory.
"""

import llvm


def expect_assertion_error(action, expected: str):
    try:
        action()
    except llvm.LLVMAssertionError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError("expected LLVMAssertionError")


def expect_memory_error(action, expected: str):
    try:
        action()
    except llvm.LLVMMemoryError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError("expected LLVMMemoryError")


def build(ctx, mod):
    """@RAM with a single user: `load i8, ptr getelementptr (@RAM, 4096)`."""
    i8, i64 = ctx.types.i8, ctx.types.i64
    ram = mod.add_global(ctx.types.array(i8, 0), "RAM")
    fn = mod.add_function("f", ctx.types.function(i8, []))
    with fn.append_basic_block("entry").create_builder() as b:
        address = i8.gep_const(ram, [i64.constant(0x1000)], 0)
        load = b.load(i8, address, "v")
        b.ret(load)
    return ram, address, load


def test_delete_global_with_live_instruction_user_raises():
    with llvm.create_context() as ctx, ctx.create_module("live_user") as mod:
        i8 = ctx.types.i8
        g = mod.add_global(i8, "G")
        fn = mod.add_function("f", ctx.types.function(i8, []))
        with fn.append_basic_block("entry").create_builder() as b:
            b.ret(b.load(i8, g, "v"))
        before = mod.to_string()

        assert g.has_uses and g.is_constant_used
        expect_assertion_error(lambda: g.delete_global(), "still has users")
        expect_assertion_error(lambda: g.delete(), "still has users")

        # Nothing was deleted and the wrapper is still usable.
        assert mod.to_string() == before
        assert g.name == "G"
        assert "<badref>" not in mod.to_string()
        assert mod.verify(), mod.verification_error


def test_delete_global_with_live_constant_user_raises():
    with llvm.create_context() as ctx, ctx.create_module("live_constant") as mod:
        ram, address, load = build(ctx, mod)
        before = mod.to_string()

        # The constant expression is used by the load, so it is not dead.
        assert ram.is_constant_used
        expect_assertion_error(lambda: ram.delete_global(), "still has users")
        assert mod.to_string() == before

        # A global initializer is a live user as well.
        load.set_operand(0, ctx.types.ptr.null())
        table = mod.add_global(ctx.types.ptr, "table")
        table.initializer = ram
        assert ram.is_constant_used
        expect_assertion_error(lambda: ram.delete_global(), "still has users")
        assert mod.verify(), mod.verification_error


def test_dead_constant_users_do_not_block_deletion():
    with llvm.create_context() as ctx, ctx.create_module("dead_constant") as mod:
        i64 = ctx.types.i64
        ram, address, load = build(ctx, mod)
        # A dead constant that is only used by another dead constant.
        nested = ctx.types.ptr.array_const([address])

        load.set_operand(0, ctx.types.ptr.null())

        # The constant expressions still refer to @RAM, but nothing uses them.
        assert ram.has_uses
        assert not ram.is_constant_used

        ram.delete_global()

        assert mod.get_global("RAM") is None
        expect_memory_error(lambda: ram.name, "null")
        # The constants referred to freed memory, so their wrappers expired.
        expect_memory_error(lambda: str(address), "global")
        expect_memory_error(lambda: nested.has_uses, "global")
        text = mod.to_string()
        assert "@RAM" not in text and "<badref>" not in text
        assert mod.verify(), mod.verification_error

        # Other globals, and new constants referring to them, are unaffected.
        other = mod.add_global(ctx.types.i8, "other")
        fresh = ctx.types.i8.gep_const(other, [i64.constant(1)], 0)
        assert "@other" in str(fresh)
        assert not other.is_constant_used
        other.delete_global()


def test_is_constant_used():
    with llvm.create_context() as ctx, ctx.create_module("is_constant_used") as mod:
        i8, i32 = ctx.types.i8, ctx.types.i32
        unused = mod.add_global(i8, "unused")
        assert not unused.has_uses and not unused.is_constant_used

        fn = mod.add_function("f", ctx.types.function(i8, [i32]))
        with fn.append_basic_block("entry").create_builder() as b:
            load = b.load(i8, unused, "v")
            b.ret(load)
        assert unused.is_constant_used
        # Functions are constants too.
        assert not fn.is_constant_used

        expect_assertion_error(lambda: load.is_constant_used, "requires a constant")
        expect_assertion_error(
            lambda: fn.get_param(0).is_constant_used, "requires a constant"
        )


def test_unused_global_is_still_deleted():
    with llvm.create_context() as ctx, ctx.create_module("unused") as mod:
        g = mod.add_global(ctx.types.i32, "g")
        g.delete_global()
        assert mod.get_global("g") is None
        assert mod.verify(), mod.verification_error


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
