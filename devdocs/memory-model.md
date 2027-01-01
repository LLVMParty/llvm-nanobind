# LLVM Python Bindings: Lifetime Management Strategy

## The Problem

LLVM has a strict parent-owns-children model:

```
Module
  └── Function
        └── BasicBlock
              └── Instruction
```

When a parent is destroyed, all children become invalid. In C++, accessing a child after its parent is destroyed causes a segfault. We need to detect this in Python and raise an exception instead.

Additionally, objects can be:
- **Detached**: Removed from parent but still alive (caller owns it) - *Future Design*
- **Erased**: Removed from parent and deleted - *Future Design*

Python's garbage collector provides no ordering guarantees, so we can't rely on destructor order.

---

## Solution: Validity Tokens

Every wrapper holds a `shared_ptr<ValidityToken>` pointing to its parent's token. When a parent is destroyed, it invalidates its token, and all children detect this on their next access.

```cpp
struct ValidityToken {
    std::atomic<bool> valid{true};
    void invalidate() { valid = false; }
    bool is_valid() const { return valid.load(); }
};
```

---

## Exception Hierarchy

The bindings use a three-tier exception hierarchy to distinguish between different error severities:

### LLVMError (Recoverable Runtime Errors)
**Base:** `Exception`

Recoverable errors that can be caught and handled. These are external failures that can happen even with correct code:
- I/O errors when reading files
- Bitcode/IR parsing failures
- Binary creation errors

```python
try:
    mod = ctx.parse_bitcode_from_file("missing.bc")
except llvm.LLVMError as e:
    print(f"I/O error: {e}")  # Can continue execution
```

### LLVMAssertionError (Programming Mistakes - Non-Lifetime)
**Base:** Python's `AssertionError`

Programming errors unrelated to object lifetimes. These indicate bugs in your code but are recoverable:
- Type mismatches: "Type is not an integer type"
- Invalid indices: "Parameter index out of range"
- Invalid operations: "Value is not inline assembly"

```python
try:
    width = some_type.int_width  # But some_type is float!
except llvm.LLVMAssertionError as e:
    print(f"Logic error: {e}")  # Can continue but should fix code
```

### LLVMMemoryError (Lifetime/Memory Violations)
**Base:** Python's `SystemExit`

**NOT CATCHABLE WITH `except Exception`** - these indicate lifetime or memory safety violations.

All lifetime-related errors:
- Context destroyed: "Value used after context was destroyed"
- Module/Builder disposed: "Module has been disposed"
- Context manager misuse: "Module manager already entered"

```python
with llvm.create_context() as ctx:
    val = ctx.types.i32.constant(42)

# Context is destroyed
val.is_constant  # raises LLVMMemoryError - PROGRAM TERMINATES
```

Since `LLVMMemoryError` derives from `SystemExit`, catching it requires explicit handling:

```python
try:
    val.is_constant
except llvm.LLVMMemoryError:
    print("This will execute")
except Exception:
    print("This will NOT execute - SystemExit is not an Exception")
```

This design prevents accidental continuation after memory safety violations.

### LLVMFatalError (LLVM Would Have Aborted)
**Base:** `LLVMError`

LLVM reports conditions it cannot recover from with `report_fatal_error()`,
which prints `LLVM ERROR: ...` and aborts the process. The bindings install a
fatal error handler that raises `LLVMFatalError` instead while passes
(`Module.optimize()`, `Module.run_passes()`, `Function.optimize()`) or code
generation (`emit_*`) are running:

- `instcombine` in a pipeline string did not reach a fixpoint. Pipeline strings
  verify this by default, the `default<O2>` pipelines do not. Use
  `instcombine<no-verify-fixpoint>` or the function attribute
  `fn.attributes.add_string("instcombine-no-verify-fixpoint")` to disable it.
- The `verify` pass found a broken module.
- The target cannot lower a construct.

```python
try:
    mod.optimize("function(instcombine)")
except llvm.LLVMFatalError as e:
    print(f"LLVM gave up: {e}")  # The process keeps running
```

It is an ordinary, catchable error because no memory is corrupted, and the
module stays usable: it can be inspected, repaired and optimized again. There
are limits to keep in mind:

- The module may have been partially transformed. Wrappers for instructions,
  basic blocks and constants referring to globals expire as after any other
  pass run (see Pass Epochs), so nothing from before the error is used by
  accident. Look the IR up again and call `verify()` before relying on it.
- LLVM is built without exception support, so the interrupted call does not run
  its destructors: the memory it held (pass managers, analyses) is leaked, and
  `emit_to_file()` leaves an incomplete output file behind. A process that
  expects many fatal errors should avoid triggering them (e.g.
  `instcombine<no-verify-fixpoint>`) instead of catching them in a loop.
- Fatal errors outside these calls (for example on threads owned by LLVM) still
  abort the process.
- The implementation throws a C++ exception through LLVM-C frames. MSVC's
  `/EHsc` assumes `extern "C"` functions never throw, so the module is built
  with `/EHc-` (see `cmake.toml`). Without it the exception terminates the
  process.

### LLVMParseError (Parsing Failures with Diagnostics)
**Base:** `LLVMError`

Special exception for bitcode/IR parsing that carries diagnostic information:

```python
try:
    mod = ctx.parse_bitcode_from_bytes(bad_bitcode)
except llvm.LLVMParseError as e:
    print(f"Parse error: {e}")
    for diag in ctx.diagnostics:
        print(f"  {diag.severity}: {diag.message}")
```

---

## Current Implementation: Flat Token Model

### Token Structure

All wrapper objects track only the **Context token**. When the context is destroyed, all objects (modules, functions, basic blocks, values, types, builders) become invalid.

```
Context Token (invalidated on context destruction)
    │
    ├── Module (checks context token)
    ├── Function (checks context token)
    ├── BasicBlock (checks context token)
    ├── Value/Instruction (checks context token)
    ├── Type (checks context token)
    └── Builder (checks context token)
```

### Implementation Details

Current `check_valid()` implementation:

```cpp
void check_valid() const {
  if (!m_ref)
    throw LLVMMemoryError("Value is null");
  if (!m_context_token || !m_context_token->is_valid())
    throw LLVMMemoryError("Value used after context was destroyed");
}
```

### What Works Today

- ✅ Context managers for Context, Module, Builder
- ✅ `LLVMMemoryError` when accessing objects after context destruction
- ✅ Module safely handles being garbage collected after context (warning + leak, no crash)
- ✅ `func.erase()` to delete a function
- ✅ Erasing instructions, basic blocks, functions and globals that are still
  in use raises `LLVMAssertionError` instead of leaving dangling operands
- ✅ `LLVMMemoryError` for every wrapper of explicitly erased IR (see Erase
  Epochs)
- ✅ ModuleManager/BuilderManager check context validity before use
- ✅ `LLVMAssertionError` for type mismatches and invalid parameters

### What's Not Implemented

- ❌ Hierarchical token checking (module → function → block → instruction)
- ❌ `detach()` / `insert_into()` for instructions or basic blocks
- ❌ Granular error messages per ancestor level
- ❌ Module-level token invalidation (only context-level works)

---

## Python API Patterns

### Context and Module Lifecycle

```python
import llvm

# Pattern 1: Context manager (recommended)
with llvm.create_context() as ctx:
    with ctx.create_module("example") as mod:
        func = mod.add_function("foo", func_type)
        # mod is valid here
    # mod is now disposed
    
    # This raises: LLVMError: Module has been disposed
    print(mod.name)
# ctx is now disposed

# Pattern 2: Explicit .dispose() method
with llvm.create_context() as ctx:
    mod_manager = ctx.create_module("example")
    mod_manager.dispose()

    # This raises: LLVMError: Module has already been disposed
    mod_manager.dispose()

# Pattern 3: Forget to dispose
with llvm.create_context() as ctx:
    mod_manager = ctx.create_module("example")
# This raises: LLVMError: Module has never been entered

# Pattern 4: Double dispose
with llvm.create_context() as ctx:
    mod_manager = ctx.create_module("example")
    with mod_manager as mod:
        print(mod.name)
    # This raises: LLVMError: Module has already been disposed
    mod_manager.dispose()
```

### Holding Invalid References

```python
with llvm.create_context() as ctx:
    with ctx.create_module("example") as mod:
        func = mod.add_function("foo", func_type)
        entry = func.append_basic_block("entry")
        
        with entry.create_builder() as builder:
            inst = builder.add(a, b, name="sum")
        
        # Save references
        saved_func = func
        saved_block = entry
        saved_inst = inst

# Everything is disposed now. Accessing raises exceptions:

saved_inst.name      # LLVMMemoryError: Value used after context was destroyed
saved_block.name     # LLVMMemoryError: BasicBlock used after context was destroyed  
saved_func.name      # LLVMMemoryError: Function used after context was destroyed
```

### Module Cloning

```python
with llvm.create_context() as ctx:
    with ctx.create_module("original") as mod:
        func = mod.add_function("foo", func_type)
        # ... build module ...
        
        # Clone returns a module manager (same as ctx.create_module)
        clone_manager = mod.clone()
    
    # Original module is disposed, but clone is still valid
    
    # Use cloned module with context manager
    with clone_manager as cloned:
        cloned.name  # "original"
        # ... modify clone ...
    # clone is disposed here
    # NOTE: without the `with` and `clone_manager.dispose()` we raise an exception
```

### Builder Lifetime

Builders have independent lifetime from the blocks they operate on:

```python
with llvm.create_context() as ctx:
    with ctx.create_module("example") as mod:
        func = mod.add_function("foo", func_type)
        entry = func.append_basic_block("entry")
        
        # Builder can outlive or be shorter-lived than blocks
        with entry.create_builder() as builder:
            inst = builder.add(a, b)
        # Builder disposed, but entry and inst still valid
        
        inst.name  # Works fine
        
        # Can create new builder later, positioned before an instruction
        with inst.create_builder() as builder2:
            # Insert more instructions before inst
            ...
```

### Type Mismatches Raise AssertionError

```python
import llvm

with llvm.create_context() as ctx:
    int_ty = ctx.types.i32
    float_ty = ctx.types.f32
    
    # Correct usage
    width = int_ty.int_width  # Works: 32
    
    # Programming mistake
    try:
        width = float_ty.int_width  # Float is not an integer type!
    except llvm.LLVMAssertionError as e:
        print(f"Logic error: {e}")  # "Type is not an integer type"
    
    # Invalid index
    try:
        param = func.get_param(100)  # Index out of range
    except llvm.LLVMAssertionError as e:
        print(f"Logic error: {e}")  # "Parameter index out of range"
```

---

## Pass Epochs: IR Erased by Optimization

LLVM passes free IR without telling the bindings, and a freed address can be
reused by a new object. A stored `LLVMValueRef` therefore cannot be validated by
looking for the same pointer afterwards. Instead, each `ValidityToken` carries a
`pass_epoch`, which advances on the module and its context whenever passes run:

- `Module.optimize()`, `Module.run_passes()`, `Function.optimize()`
- `emit_object()`, `emit_assembly()`, `emit_to_file()`,
  `emit_to_memory_buffer()` (codegen runs IR passes on the module in place)

The epoch advances even if the call fails, since the IR may already be modified.

| Wrapper | After passes ran |
|---------|------------------|
| Instruction, BasicBlock, Use, DbgRecord | Raises `LLVMMemoryError`; look it up again |
| Callsite attributes, metadata view of an instruction, `LocalAsMetadata` | Raises `LLVMMemoryError` |
| OperandBundle with a non-constant or global argument | Raises `LLVMMemoryError` |
| Builder | Raises `LLVMMemoryError` until it is repositioned |
| Constant referring to a global (constant expression, array/struct, block address) | Raises `LLVMMemoryError`; create it again. Also expires when `delete_global()` removes dead constant users |
| `as_metadata()` of any of the above, or of a global or argument | Raises `LLVMMemoryError` |
| Function, global variable, alias, ifunc, argument | Usable if still in the module, otherwise raises `LLVMMemoryError` |
| Types, other constants (integers, nulls, strings, ...), attributes, other metadata | Not tracked |

```python
slot = ...                       # an alloca
mod.optimize("default<O2>")
slot.name                        # LLVMMemoryError, even if the alloca survived
fn.entry_block.first_instruction # OK: looked up after the pass
```

Details worth knowing:

- Expiry is per module: `fn.optimize()` also expires instructions in other
  functions of the same module, but not in other modules.
- IR created while detached (e.g. in a `ctx.create_basic_block()` block) has no
  module token, so it follows the context epoch and expires when passes run on
  any module in the context.
- Functions, globals and arguments follow a separate `global_epoch`, which also
  advances when a global is deleted explicitly or when a module is linked in.
  They are looked up once per epoch in a set of live globals that is shared by
  the whole module, without dereferencing the old pointer, so ordinary access
  does not walk the module. If one was erased and LLVM reused the address
  for another function or global, the wrapper refers to the new one. That is
  memory-safe, but may be surprising.

- Constants such as `ptrtoint (ptr @g to i64)` expire even if `@g` survives,
  because passes free constants that have no users left.
- Such constants follow a separate `constant_epoch`, which also advances when
  `delete_global()` deletes a global whose only remaining users are dead
  constants. LLVM destroys or rewrites those constants, and a wrapper cannot
  tell which global it refers to without dereferencing it, so all wrappers for
  constants referring to a global in that module expire.

---

## Erase Epochs: IR Erased Through the Bindings

### Erasing IR that is still in use

LLVM only asserts that an erased value has no users, and release builds have no
assertions: the users keep an operand that points at freed memory. The bindings
check first and raise `LLVMAssertionError` without changing the IR:

| Call | Refused while |
|------|---------------|
| `inst.erase_from_parent()`, `inst.delete_instruction()` | Another instruction uses it |
| `bb.erase_from_parent()` | Another block branches to it, a PHI node of another block has an incoming value for it, or one of its instructions is used outside of it |
| `fn.erase()`, `ifunc.erase_from_parent_ifunc()`, `gv.delete_global()` | Anything outside of it uses it, ignoring dead constants (`is_constant_used`) |

The error names one of the users. PHI nodes need their own check because LLVM
does not register them as users of their incoming blocks.

Things that are erased along with the value do not count: an instruction that
uses itself, uses inside the erased block or function, and constants that
nothing uses. LLVM-C cannot destroy a constant, so dead constant users are
detached by replacing the global with poison first.

### Wrappers for erased IR

An erase used to invalidate only the wrapper it was called on. Other wrappers
for the same instruction or block, and wrappers for everything inside an erased
block or function, kept the freed address. Pass epochs do not help here: an
erase must not expire the wrappers of unrelated IR.

Instead, the context token keeps a map from every erased instruction or basic
block address to the `erase_epoch` that started with it, and the wrappers
(`Value`, `BasicBlock`, `Use`, `Builder`) hold an `EraseEpoch`: the epoch in
which they were created or last checked.

- Same epoch as the context: nothing was erased since, no lookup.
- Otherwise the address is looked up. If it was erased after the wrapper's
  epoch, the wrapper raises `LLVMMemoryError`; if not, the wrapper moves to the
  current epoch.
- LLVM reuses freed addresses. A wrapper for a new instruction at an erased
  address was created in a later epoch than the erase, so it is not affected.

```python
same = bb.first_instruction
inst.erase_from_parent()      # inst is bb.first_instruction
inst.name                     # LLVMMemoryError: Value is null
same.name                     # LLVMMemoryError: Instruction used after it was erased
```

What records an erase: `erase_from_parent()` and `delete_instruction()` on
instructions, `BasicBlock.erase_from_parent()` (block and instructions),
`Function.erase()` (all blocks and instructions; the function and its
arguments are covered by `global_epoch`), and the PHI nodes replaced by
`replace_incoming()` and `split_basic_block()`.

Also covered:

- `Use` objects belong to their user, so they expire when the user is erased.
- A builder remembers the instruction and block of its insertion point and
  raises until it is positioned again if either is erased.
- Erasing a block whose address is taken makes LLVM replace its
  `blockaddress` constants, which advances `constant_epoch`.

Not covered: debug records (`DbgRecord`) of an erased instruction, and `Use`
objects of a PHI node that grew with `add_incoming()`.

---

## Detached Blocks and Instructions

LLVM-C dereferences the parent of a block or instruction without checking that
there is one. The bindings check first:

- Raise `LLVMAssertionError`: `BasicBlock.erase_from_parent()`,
  `remove_from_parent()`, `move_before()`, `move_after()` (both blocks),
  `split_basic_block()` and `split_basic_block_before()` without a parent
  function; `Value.erase_from_parent()` and `remove_from_parent()` without a
  parent block (use `delete_instruction()` for detached instructions).
- Return `None`: `BasicBlock.prev_block` and `Value.prev_instruction`.
- `Builder.alloca()`, `load()`, `store()`, `atomic_rmw*()` and
  `atomic_cmpxchg*()` need the module's data layout, so they raise
  `LLVMAssertionError` unless the builder is positioned in a block that is
  attached to a function. Other instructions can be built in a detached block.

---

## Future Design: Hierarchical Token Model

> **Note:** The following describes the aspirational design for finer-grained lifetime tracking. It is not yet implemented but represents the target architecture.

### Token Hierarchy

```
Context Token ──────────────────────────────────┐
    │                                           │
Module Token ───────────────────────┐           │
    │                               │           │
    ├── Function (shares module token) ─┼───────┤
    │       │                           │       │
    │       └── BasicBlock ─────────────┼───────┤
    │               │                   │       │
    │               └── Instruction ────┘       │
    │                                           │
Builder Token ──────────────────────────────────┘
```

Each object would check **all ancestor tokens** before any operation:

```cpp
void LLVMInstruction::check_valid() const {
    if (!m_ref)
        throw LLVMMemoryError("Instruction has been erased");
    if (m_detached)
        return;  // Detached instructions have no parent to check
    if (!m_block_token || !m_block_token->is_valid())
        throw LLVMError("Instruction's basic block has been erased");
    if (!m_func_token || !m_func_token->is_valid())
        throw LLVMError("Instruction's function has been erased");
    if (!m_module_token || !m_module_token->is_valid())
        throw LLVMError("Instruction's module has been disposed");
    if (!m_context_token || !m_context_token->is_valid())
        throw LLVMMemoryError("Instruction's context has been disposed");
}
```

### Object States

| State | Description | Owned By | On Destruction |
|-------|-------------|----------|----------------|
| Attached | Normal state, has parent | Parent | Nothing (parent will clean up) |
| Detached | After `.detach()`, no parent | Python wrapper | `LLVMDeleteX()` called |
| Erased | After `.erase()` | None (`m_ref=nullptr`) | Nothing |

### Parent Erasure Invalidates Children

```python
with llvm.create_context() as ctx:
    with ctx.create_module("example") as mod:
        func = mod.add_function("foo", func_type)
        bb1 = func.append_basic_block("bb1")
        bb2 = func.append_basic_block("bb2")
        
        with bb1.create_builder() as builder:
            inst1 = builder.add(a, b, name="sum")
            inst2 = builder.mul(inst1, c, name="prod")
        
        # Erase the basic block - all its instructions become invalid
        bb1.erase()
        
        inst1.name  # LLVMError: Instruction's basic block has been erased
        inst2.name  # LLVMError: Instruction's basic block has been erased
        
        # Erase the function - all its blocks become invalid
        func.erase()
        
        bb2.name    # LLVMError: BasicBlock's function has been erased
```

### Detach vs Erase

```python
with llvm.create_context() as ctx:
    with ctx.create_module("example") as mod:
        func = mod.add_function("foo", func_type)
        entry = func.append_basic_block("entry")
        other = func.append_basic_block("other")
        
        with entry.create_builder() as builder:
            add = builder.add(a, b, name="sum")
            mul = builder.mul(add, c, name="prod")
            builder.ret(mul)
            
            # --- ERASE: Remove and delete ---
            mul.erase()  # Instruction is gone forever
            mul.name     # LLVMError: Instruction has been erased
            
            # --- DETACH: Remove but keep alive ---
            add.detach()  # Instruction is now "floating"
            add.is_detached  # True
            add.parent       # None
            add.name         # Still works! "sum"
            
            # Detached instruction can be reinserted
            builder.position_at_end(other)
            add.insert_into(builder)  # Now attached to 'other' block
            add.is_detached  # False
            add.parent       # <BasicBlock 'other'>
            
            # --- DETACH without reinsertion ---
            another = builder.sub(x, y, name="diff")
            another.detach()
            # If we don't reinsert, destructor will clean up:
            del another  # Calls LLVMDeleteInstruction internally

# Detaching a basic block
with llvm.create_context() as ctx:
    with ctx.create_module("example") as mod:
        func = mod.add_function("foo", func_type)
        bb = func.append_basic_block("movable")
        
        # Detach block from function
        bb.detach()
        bb.parent  # None
        bb.name    # Still works: "movable"
        
        # Reinsert into same or different function
        bb.insert_into(func)  # Back in the function
        
        # Or insert before/after another block
        bb.detach()
        bb.insert_before(other_block)
```

### Implementation Details (Future)

```cpp
struct LLVMInstruction : NoMoveCopy {
    LLVMValueRef m_ref = nullptr;
    
    // Token hierarchy - check all on access
    std::shared_ptr<ValidityToken> m_context_token;
    std::shared_ptr<ValidityToken> m_module_token;
    std::shared_ptr<ValidityToken> m_func_token;
    std::shared_ptr<ValidityToken> m_block_token;
    
    bool m_detached = false;
    
    void check_valid() const {
        if (!m_ref)
            throw LLVMMemoryError("Instruction has been erased");
        if (m_detached)
            return;  // No parent to validate
        if (!m_block_token || !m_block_token->is_valid())
            throw LLVMError("Instruction's basic block has been erased");
        if (!m_func_token || !m_func_token->is_valid())
            throw LLVMError("Instruction's function has been erased");
        if (!m_module_token || !m_module_token->is_valid())
            throw LLVMError("Instruction's module has been disposed");
        if (!m_context_token || !m_context_token->is_valid())
            throw LLVMMemoryError("Instruction's context has been disposed");
    }
    
    void erase() {
        check_valid();
        LLVMInstructionEraseFromParent(m_ref);
        m_ref = nullptr;
        clear_tokens();
    }
    
    void detach() {
        check_valid();
        if (m_detached)
            throw LLVMError("Instruction is already detached");
        LLVMInstructionRemoveFromParent(m_ref);
        m_detached = true;
        clear_tokens();  // No longer has parent
    }
    
    void insert_into(LLVMBuilder* builder) {
        if (!m_ref)
            throw LLVMMemoryError("Instruction has been erased");
        if (!m_detached)
            throw LLVMError("Instruction is not detached");
        builder->check_valid();
        
        LLVMInsertIntoBuilder(builder->m_ref, m_ref);
        m_detached = false;
        adopt_tokens_from(builder);  // Get new parent's tokens
    }
    
    ~LLVMInstruction() {
        // Only clean up if WE own it (detached state)
        if (m_detached && m_ref) {
            LLVMDeleteInstruction(m_ref);
        }
    }
};
```

### BasicBlock with Child Tracking

When a BasicBlock is erased, it must invalidate all Instruction wrappers:

```cpp
struct LLVMBasicBlock : NoMoveCopy {
    LLVMBasicBlockRef m_ref = nullptr;
    std::shared_ptr<ValidityToken> m_token;  // This block's token
    
    // Parent tokens
    std::shared_ptr<ValidityToken> m_context_token;
    std::shared_ptr<ValidityToken> m_module_token;
    std::shared_ptr<ValidityToken> m_func_token;
    
    bool m_detached = false;
    
    void erase() {
        check_valid();
        m_token->invalidate();  // Invalidates all child instructions
        LLVMDeleteBasicBlock(m_ref);
        m_ref = nullptr;
    }
    
    void detach() {
        check_valid();
        LLVMRemoveBasicBlockFromParent(m_ref);
        m_detached = true;
        // Keep m_token valid - children are still valid
        // Clear parent tokens
        m_func_token = nullptr;
        m_module_token = nullptr;
    }
    
    ~LLVMBasicBlock() {
        if (m_detached && m_ref) {
            m_token->invalidate();
            LLVMDeleteBasicBlock(m_ref);
        }
    }
};
```

---

## Context Borrowing and get_module_context()

### The Problem

When cloning modules (like in `echo.py`), code often needs to access the module's context to create types:

```python
with ctx.parse_bitcode_from_bytes(bitcode) as src:
    with ctx.create_module(src.name) as dst:
        # TypeCloner needs the destination module's context
        dst_ctx = llvm.get_module_context(dst)
        int_ty = dst_ctx.types.i32  # Create type in correct context
```

Previously, `get_module_context()` was broken - it always returned the global context instead of the module's actual context. This caused problems with context-specific features like custom syncscopes (e.g., `syncscope("agent")`).

### Solution: Borrowed Context Wrappers

`get_module_context()` now returns a **borrowed** (non-owning) context wrapper:

```cpp
// Constructor for non-owning (borrowed) reference to an existing context.
LLVMContextWrapper(LLVMContextRef ref, std::shared_ptr<ValidityToken> token)
    : m_ref(ref), m_token(std::move(token)), m_global(false), m_borrowed(true) {
  // Don't install diagnostic handler - the owning context wrapper has it
}
```

Key properties:
- **Non-owning**: Destructor doesn't dispose the context
- **Shares validity token**: Uses the same token as the owning wrapper, so it becomes invalid when the owning context is destroyed
- **Same context ref**: Points to the exact same LLVM context, so syncscope IDs and other context-specific features work correctly

### Diagnostic Registry

Diagnostics are stored in a global registry keyed by context ref, not in individual wrappers:

```cpp
struct DiagnosticRegistry {
  std::mutex mutex;
  std::unordered_map<LLVMContextRef, std::vector<Diagnostic>> diagnostics;
  // ...
};
```

This design ensures:
1. **Thread safety**: Protected by mutex
2. **Borrowed wrapper support**: Both owning and borrowed wrappers access the same diagnostics
3. **Automatic cleanup**: Diagnostics are removed when the owning context is destroyed

### Usage Example

```python
with llvm.create_context() as ctx:
    with ctx.parse_bitcode_from_bytes(bitcode) as src:
        # src is in ctx
        
        with ctx.create_module("dst") as dst:
            # dst is also in ctx
            
            # Get dst's context - returns borrowed wrapper pointing to ctx
            dst_ctx = llvm.get_module_context(dst)
            
            # Types created through dst_ctx are in the same context as src
            # So syncscope IDs from src are valid in dst
            sync_id = src_inst.atomic_sync_scope_id
            
            # This works because dst_ctx points to the same context as ctx
            builder.atomic_rmw_sync_scope(..., sync_id)
```

---

## Summary Table

### Current Behavior

| Operation | Effect on Self | Effect on Children | Errors Raised |
|-----------|---------------|-------------------|---------------|
| Context destroyed | Invalidated | All raise `LLVMMemoryError` | `LLVMMemoryError` |
| Module disposed | Disposed | Functions still accessible until context destroyed | `LLVMError` |
| `func.erase()` | Deleted (`m_ref = nullptr`) | Arguments, blocks and instructions raise | `LLVMAssertionError` if still used, then `LLVMMemoryError` |
| `bb.erase_from_parent()` | Deleted (`m_ref = nullptr`) | Instructions raise | `LLVMAssertionError` if still referenced, then `LLVMMemoryError` |
| `inst.erase_from_parent()` | Deleted (`m_ref = nullptr`) | Other wrappers for it raise | `LLVMAssertionError` if still used, then `LLVMMemoryError` |
| Exit `with` block | Disposed | All descendants invalidated | `LLVMError` |

### Future Behavior (Not Yet Implemented)

| Operation | Effect on Self | Effect on Children |
|-----------|---------------|-------------------|
| `module.dispose()` / `del module` | Invalidated | All functions/globals invalidated |
| `func.erase()` | Deleted | All blocks invalidated |
| `func.detach()` | Removed from module, still valid | Children still valid |
| `block.erase()` | Deleted | All instructions invalidated |
| `block.detach()` | Removed from function, still valid | Children still valid |
| `inst.erase()` | Deleted | N/A |
| `inst.detach()` | Removed from block, still valid | N/A |
