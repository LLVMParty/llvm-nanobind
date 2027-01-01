"""
Regression for erasing IR that is still referenced, and for wrappers of erased
IR.

ROOT CAUSE (dangling operands):
LLVM only asserts that a deleted value has no users, and release builds compile
assertions out. Erasing a function, basic block or instruction that was still
in use left every user with an operand pointing at freed memory. The IR then
printed as `<badref>`, and deleting such a user later wrote into freed memory.
PHI nodes refer to their incoming blocks without registering as users, so
erasing a block could leave PHI nodes of its successors dangling as well.

ROOT CAUSE (dangling wrappers):
`erase_from_parent()` and friends only invalidated the wrapper they were called
on. Every other wrapper for the same instruction or block, and wrappers for
everything inside an erased block or function, kept pointing at freed memory.

EXPECTED BEHAVIOUR:
- Erasing IR that still has users raises LLVMAssertionError, names a user and
  leaves the IR untouched. Users inside the erased function or block, and
  constants that nothing uses, do not count.
- Any wrapper for erased IR raises LLVMMemoryError. That includes `Use` objects
  of an erased user and a builder whose insertion point was erased.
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


def blocks_of(fn):
    return {bb.name: bb for bb in fn.basic_blocks}


def instructions_of(bb):
    return {inst.name: inst for inst in bb.instructions if inst.name}


CALLER = """
define i32 @callee(i32 %x) {
entry:
  %y = add i32 %x, 1
  ret i32 %y
}

define i32 @caller(i32 %x) {
entry:
  %r = call i32 @callee(i32 %x)
  ret i32 %r
}
"""

DIAMOND = """
define i32 @f(i1 %c, i32 %x) {
entry:
  %a = add i32 %x, 1
  br i1 %c, label %then, label %else
then:
  %t = mul i32 %a, 2
  br label %merge
else:
  %e = mul i32 %a, 3
  br label %merge
merge:
  %p = phi i32 [ %t, %then ], [ %e, %else ]
  ret i32 %p
}
"""


# =============================================================================
# Function.erase()
# =============================================================================


def test_erase_function_with_call_in_other_function_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(CALLER) as mod:
        callee = mod.get_function("callee")
        assert callee is not None
        before = mod.to_string()

        expect_assertion_error(lambda: callee.erase(), "still has users")
        expect_assertion_error(lambda: callee.erase(), "call i32 @callee")

        assert mod.to_string() == before
        assert callee.name == "callee"
        assert mod.verify(), mod.verification_error


def test_erase_function_used_by_global_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
@table = global [1 x ptr] [ptr @f]
@alias = alias void (), ptr @g

define void @f() {
  ret void
}

define void @g() {
  ret void
}
"""
    ) as mod:
        f, g = mod.get_function("f"), mod.get_function("g")
        assert f is not None and g is not None
        before = mod.to_string()

        expect_assertion_error(lambda: f.erase(), "@table")
        expect_assertion_error(lambda: g.erase(), "@alias")
        assert mod.to_string() == before
        assert mod.verify(), mod.verification_error


def test_erase_function_ignores_its_own_uses_and_dead_constants():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
define i32 @recursive(i32 %x) {
entry:
  %self = ptrtoint ptr @recursive to i64
  %r = call i32 @recursive(i32 %x)
  ret i32 %r
}

define void @other() {
  ret void
}
"""
    ) as mod:
        i64 = ctx.types.i64
        fn, other = mod.get_function("recursive"), mod.get_function("other")
        assert fn is not None and other is not None
        # A constant expression that nothing uses.
        with other.entry_block.terminator.create_builder() as b:
            dead = b.ptrtoint(fn, i64)
        assert dead.is_constant and fn.has_uses

        fn.erase()

        assert mod.get_function("recursive") is None
        expect_memory_error(lambda: fn.name, "null")
        expect_memory_error(lambda: str(dead), "global")
        text = mod.to_string()
        assert "recursive" not in text and "<badref>" not in text
        assert mod.verify(), mod.verification_error


def test_erase_function_expires_wrappers_of_its_body():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        phi = blocks["merge"].first_instruction
        term = blocks["entry"].terminator
        label = term.get_operand(1)
        param = fn.get_param(0)

        fn.erase()

        expect_memory_error(lambda: blocks["merge"].name, "erased")
        expect_memory_error(lambda: phi.name, "erased")
        expect_memory_error(lambda: term.num_operands, "erased")
        expect_memory_error(lambda: label.name, "erased")
        expect_memory_error(lambda: param.name, "erased")
        assert mod.verify(), mod.verification_error


def test_erase_function_with_address_taken_block():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
@table = global ptr blockaddress(@f, %target)

define void @f(ptr %p) {
entry:
  indirectbr ptr %p, [label %target]
target:
  ret void
}
"""
    ) as mod:
        fn, table = mod.get_function("f"), mod.get_global("table")
        assert fn is not None and table is not None
        address = table.initializer

        # LLVM replaces block addresses of deleted blocks by itself.
        fn.erase()

        expect_memory_error(lambda: str(address), "global")
        assert "blockaddress" not in mod.to_string()
        assert mod.verify(), mod.verification_error


def test_erase_ifunc_with_users_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
@ifn = ifunc void (), ptr @resolver
@unused = ifunc void (), ptr @resolver

define ptr @resolver() {
  ret ptr null
}

define void @caller() {
  call void @ifn()
  ret void
}
"""
    ) as mod:
        ifn = mod.get_named_global_ifunc("ifn")
        unused = mod.get_named_global_ifunc("unused")
        assert ifn is not None and unused is not None
        before = mod.to_string()

        expect_assertion_error(lambda: ifn.erase_from_parent_ifunc(), "still has users")
        expect_assertion_error(lambda: ifn.erase_from_parent_ifunc(), "call void @ifn")
        assert mod.to_string() == before

        unused.erase_from_parent_ifunc()
        assert "@unused" not in mod.to_string()
        assert mod.verify(), mod.verification_error


# =============================================================================
# Instruction erase
# =============================================================================


def test_erase_instruction_with_users_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        a = instructions_of(blocks_of(fn)["entry"])["a"]
        before = mod.to_string()

        expect_assertion_error(lambda: a.erase_from_parent(), "still has users")
        expect_assertion_error(lambda: a.delete_instruction(), "still has users")
        expect_assertion_error(lambda: a.erase_from_parent(), "mul i32 %a")
        assert mod.to_string() == before
        assert a.name == "a"

        a.replace_all_uses_with(a.type.poison())
        a.erase_from_parent()
        text = mod.to_string()
        assert "%a" not in text and "<badref>" not in text
        assert mod.verify(), mod.verification_error


def test_erase_instruction_that_only_uses_itself():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
define void @f() {
entry:
  br label %loop
loop:
  %p = phi i32 [ 0, %entry ], [ %p, %loop ]
  %q = phi i32 [ 0, %entry ], [ %q, %loop ]
  br label %loop
}
"""
    ) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        phis = instructions_of(blocks_of(fn)["loop"])

        phis["p"].erase_from_parent()
        phis["q"].delete_instruction()

        assert "phi" not in mod.to_string()
        assert mod.verify(), mod.verification_error


def test_other_wrappers_of_erased_instruction_raise():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        i32 = ctx.types.i32
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        t = instructions_of(blocks["then"])["t"]
        same = instructions_of(blocks["then"])["t"]
        via_operand = blocks["merge"].first_instruction.get_incoming_value(0)
        untouched = instructions_of(blocks["else"])["e"]
        assert t == same == via_operand

        t.replace_all_uses_with(i32.constant(0))
        t.erase_from_parent()

        expect_memory_error(lambda: t.name, "null")
        expect_memory_error(lambda: same.name, "erased")
        expect_memory_error(lambda: via_operand.type, "erased")
        expect_memory_error(lambda: same.erase_from_parent(), "erased")
        # Everything else still works, including instructions created later,
        # which LLVM may place at the address of the erased one.
        assert untouched.name == "e"
        with blocks["then"].terminator.create_builder() as b:
            created = [b.add(i32.constant(i), fn.get_param(1), f"n{i}") for i in range(8)]
        assert [inst.name for inst in created] == [f"n{i}" for i in range(8)]
        assert mod.verify(), mod.verification_error


def test_other_wrappers_of_replaced_phi_raise():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        phi = blocks["merge"].first_instruction
        same = blocks["merge"].first_instruction
        via_operand = blocks["merge"].terminator.get_operand(0)

        new_phi = phi.replace_incoming(list(reversed(phi.incoming)))

        expect_memory_error(lambda: phi.name, "null")
        expect_memory_error(lambda: same.num_incoming, "erased")
        expect_memory_error(lambda: via_operand.name, "erased")
        assert new_phi.name == "p"
        assert blocks["merge"].first_instruction == new_phi
        assert mod.verify(), mod.verification_error


def test_phi_rebuilt_by_split_basic_block_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        phi = blocks["merge"].first_instruction
        t = instructions_of(blocks["then"])["t"]

        # Splitting `then` rebuilds the PHI node that refers to it.
        tail = blocks["then"].split_basic_block(blocks["then"].terminator, "tail")

        expect_memory_error(lambda: phi.num_incoming, "erased")
        assert t.name == "t"
        new_phi = blocks["merge"].first_instruction
        assert new_phi.get_incoming_block(0) == tail
        assert mod.verify(), mod.verification_error


def test_use_of_erased_user_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        a = instructions_of(blocks["entry"])["a"]
        t = instructions_of(blocks["then"])["t"]
        uses = {str(use.user).strip(): use for use in a.uses}
        use_by_t = uses["%t = mul i32 %a, 2"]
        use_by_e = uses["%e = mul i32 %a, 3"]

        t.replace_all_uses_with(t.type.poison())
        t.erase_from_parent()

        # The operands of an instruction are freed together with it.
        expect_memory_error(lambda: use_by_t.user, "erased")
        expect_memory_error(lambda: use_by_t.used_value, "erased")
        assert use_by_e.used_value == a


def test_builder_with_erased_insertion_point_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        i32 = ctx.types.i32
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        t = instructions_of(blocks["then"])["t"]
        e = instructions_of(blocks["else"])["e"]

        # Replacing an instruction from a builder positioned at it is fine...
        with t.create_builder() as b:
            replacement = b.add(fn.get_param(1), i32.constant(5), "r")
            t.replace_all_uses_with(replacement)
            t.erase_from_parent()
            # ...but the builder has nowhere to insert anymore.
            expect_memory_error(
                lambda: b.add(replacement, replacement), "insertion point"
            )
            expect_memory_error(lambda: b.insert_block, "erased")
            b.position_before(blocks["then"].terminator)
            assert b.add(replacement, replacement, "again").name == "again"

        # A builder that is created before the erase and entered after it.
        pending = e.create_builder()
        e.replace_all_uses_with(e.type.poison())
        e.erase_from_parent()
        expect_memory_error(lambda: pending.__enter__(), "insertion point")
        assert mod.verify(), mod.verification_error


def test_builder_in_erased_block_raises():
    with llvm.create_context() as ctx, ctx.create_module("builder_block") as mod:
        i32 = ctx.types.i32
        fn = mod.add_function("f", ctx.types.function(i32, [i32]))
        entry = fn.append_basic_block("entry")
        scratch = fn.append_basic_block("scratch")
        with entry.create_builder() as b:
            b.ret(fn.get_param(0))
        with scratch.create_builder() as b:
            b.add(fn.get_param(0), i32.constant(1), "x")
            scratch.erase_from_parent()
            expect_memory_error(lambda: b.ret(fn.get_param(0)), "insertion point")
            b.position_before(entry.terminator)
            b.add(fn.get_param(0), i32.constant(2), "y")
        assert mod.verify(), mod.verification_error


# =============================================================================
# BasicBlock.erase_from_parent()
# =============================================================================


def test_erase_block_that_is_still_branched_to_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        before = mod.to_string()

        expect_assertion_error(
            lambda: blocks["merge"].erase_from_parent(), "still referenced"
        )
        assert mod.to_string() == before
        assert blocks["merge"].name == "merge"


def test_erase_block_referenced_by_successor_phi_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        phi = blocks["merge"].first_instruction

        # Fold the conditional branch: `else` becomes unreachable.
        blocks["entry"].terminator.erase_from_parent()
        with blocks["entry"].create_builder() as b:
            b.br(blocks["then"])
        before = mod.to_string()

        expect_assertion_error(
            lambda: blocks["else"].erase_from_parent(), "incoming value"
        )
        assert mod.to_string() == before

        # %e is still used by the PHI node until the edge is removed.
        phi = phi.replace_incoming(
            [(v, bb) for v, bb in phi.incoming if bb != blocks["else"]]
        )
        blocks["else"].erase_from_parent()

        text = mod.to_string()
        assert "else:" not in text and "<badref>" not in text
        assert phi.num_incoming == 1
        assert mod.verify(), mod.verification_error


def test_erase_block_whose_instructions_are_used_elsewhere_raises():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
define i32 @f(i32 %x) {
entry:
  br label %a
a:
  %v = add i32 %x, 1
  br label %b
b:
  ret i32 %v
}
"""
    ) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        blocks["entry"].terminator.erase_from_parent()
        with blocks["entry"].create_builder() as b:
            b.br(blocks["b"])
        before = mod.to_string()

        expect_assertion_error(lambda: blocks["a"].erase_from_parent(), "%v")
        assert mod.to_string() == before


def test_erase_block_expires_wrappers_of_its_contents():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
define void @f(i1 %c) {
entry:
  br i1 %c, label %dead, label %exit
dead:
  %x = add i32 1, 2
  %y = mul i32 %x, %x
  br label %dead
exit:
  ret void
}
"""
    ) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        blocks = blocks_of(fn)
        dead, same = blocks["dead"], blocks_of(fn)["dead"]
        insts = instructions_of(dead)
        as_value = dead.as_value()
        blocks["entry"].terminator.erase_from_parent()
        with blocks["entry"].create_builder() as b:
            b.br(blocks["exit"])

        # Uses inside the block (including its branch to itself) do not count.
        dead.erase_from_parent()

        expect_memory_error(lambda: dead.name, "null")
        expect_memory_error(lambda: same.name, "erased")
        expect_memory_error(lambda: as_value.name, "erased")
        expect_memory_error(lambda: insts["x"].name, "erased")
        expect_memory_error(lambda: insts["y"].num_operands, "erased")
        assert blocks["exit"].name == "exit"
        assert [bb.name for bb in fn.basic_blocks] == ["entry", "exit"]
        assert mod.verify(), mod.verification_error


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
