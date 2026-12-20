import Lean
/-!
`lean --run kg.lean FILE OLEAN [name=value ...]`

Compiles FILE like `lean -o OLEAN FILE` does, with the current directory as the package root, but writes the
object file even when the module has errors.  Lean's own error recovery has then replaced each failed proof
by `sorry`, so the modules that import this one can still be compiled and show their own errors.

Used only by `build.py --keep-going` for a module that the normal compiler rejected.  The object is marked bad
in its stamp record and never counts as a valid object.

Exit code: 0 no errors, 1 errors and an object written, 2 no object (for example a broken import).
-/
open Lean Elab

def kgRun (args : List String) : IO UInt32 := do
  let fileName :: olean :: optArgs := args
    | IO.eprintln "usage: lean --run kg.lean FILE OLEAN [name=value ...]"; return 2
  let mut given : Options := {}
  for a in optArgs do
    match a.splitOn "=" with
    | [k, v] => given := given.set k.toName v
    | _ => IO.eprintln s!"bad option {a}"; return 2
  -- the frontend that compiled this script has switched the flag off again; importing needs it
  unsafe enableInitializersExecution
  let input ← IO.FS.readFile fileName
  let mainModuleName ← moduleNameOfFileName fileName none
  let inputCtx := Parser.mkInputContext input fileName
  let opts := Lean.internal.cmdlineSnapshots.setIfNotSet given true
  let opts := Elab.async.setIfNotSet opts true
  let ctx := { inputCtx with }
  let setup stx := do
    return .ok {
      imports := stx.imports
      isModule := stx.isModule
      mainModuleName, opts, trustLevel := 0, plugins := #[]
    }
  let snap ← Language.Lean.process setup none ctx
  let snaps := Language.toSnapshotTree snap
  let hasErrors ← snaps.runAndReport opts false {}
  let some cmdState := Language.Lean.waitForFinalCmdState? snap
    | return 2
  let env := cmdState.env
  let finalOpts := cmdState.scopes[0]!.opts
  writeModule (writeIR := !Compiler.compiler.postponeCompile.get finalOpts) env olean
  return (if hasErrors then 1 else 0)

def main (args : List String) : IO UInt32 := kgRun args
