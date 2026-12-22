"""
Regression for hard crashes on detached basic blocks and instructions.

Historical failure:
- LLVM-C dereferences the parent of a block or instruction without checking that
  there is one. Building an `alloca` in a block from `ctx.create_basic_block()`,
  or erasing such a block, was an access violation.

Current contract:
- Operations that need a parent raise LLVMAssertionError before calling LLVM-C.
- Looking up the previous or next sibling of detached IR returns None. The next
  sibling used to crash on macOS only.
- Everything keeps working once the block is attached to a function.
"""

import llvm


def expect_assertion(action, expected: str):
    try:
        action()
    except llvm.LLVMAssertionError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError(f"expected LLVMAssertionError containing {expected!r}")


def memory_operations(ctx, ir, value, ptr):
    i64 = ctx.types.i64
    order = llvm.AtomicOrdering.SequentiallyConsistent
    add = llvm.AtomicRMWBinOp.Add
    return [
        lambda: ir.alloca(i64, "slot"),
        lambda: ir.alloca(i64, i64.constant(4), "slots"),
        lambda: ir.load(i64, ptr),
        lambda: ir.store(value, ptr),
        lambda: ir.atomic_rmw(add, ptr, value, order, False),
        lambda: ir.atomic_rmw_sync_scope(add, ptr, value, order, 0),
        lambda: ir.atomic_cmpxchg(ptr, value, value, order, order, False),
        lambda: ir.atomic_cmpxchg_sync_scope(ptr, value, value, order, order, 0),
    ]


def add_function(ctx, mod):
    i64 = ctx.types.i64
    return mod.add_function("f", ctx.types.function(i64, [i64, ctx.types.ptr]))


def test_memory_instructions_need_an_attached_block():
    with llvm.create_context() as ctx:
        with ctx.create_module("detached_builder") as mod:
            fn = add_function(ctx, mod)
            value, ptr = fn.get_param(0), fn.get_param(1)
            block = ctx.create_basic_block("entry")
            with ctx.create_builder(block) as ir:
                operations = memory_operations(ctx, ir, value, ptr)
                for operation in operations:
                    expect_assertion(operation, "attached to a function")

                # Instructions that do not need a data layout still work.
                total = ir.add(value, value, "total")

                # No position at all.
                ir.clear_insertion_position()
                for operation in operations:
                    expect_assertion(operation, "attached to a function")

                fn.append_existing_basic_block(block)
                ir.position_at_end(block)
                for operation in operations:
                    operation()
                ir.ret(total)
            mod.verify_or_raise()


def test_detached_block_operations():
    with llvm.create_context() as ctx:
        with ctx.create_module("detached_block") as mod:
            fn = add_function(ctx, mod)
            attached = fn.append_basic_block("attached")
            detached = ctx.create_basic_block("detached")
            with ctx.create_builder(detached) as ir:
                inst = ir.add(fn.get_param(0), fn.get_param(0))
                ir.ret(inst)

            for action in (
                detached.erase_from_parent,
                detached.remove_from_parent,
                lambda: detached.move_before(attached),
                lambda: detached.move_after(attached),
                lambda: attached.move_before(detached),
                lambda: attached.move_after(detached),
                lambda: detached.split_basic_block(inst),
                lambda: detached.split_basic_block_before(inst),
            ):
                expect_assertion(action, "attached to a function")
            assert detached.prev_block is None
            assert detached.next_block is None

            # The rejected calls left both blocks intact.
            fn.append_existing_basic_block(detached)
            detached.move_before(attached)
            attached.erase_from_parent()
            mod.verify_or_raise()


def test_detached_instruction_operations():
    with llvm.create_context() as ctx:
        with ctx.create_module("detached_instruction") as mod:
            fn = add_function(ctx, mod)
            with fn.append_basic_block("entry").create_builder() as ir:
                total = ir.add(fn.get_param(0), fn.get_param(0))
                ir.ret(total)
            clone = total.instruction_clone()

            expect_assertion(clone.erase_from_parent, "in a basic block")
            expect_assertion(clone.remove_from_parent, "in a basic block")
            assert clone.prev_instruction is None
            assert clone.next_instruction is None
            clone.delete_instruction()
            mod.verify_or_raise()


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
