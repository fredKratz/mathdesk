/-
Reads compiled claims and prints one JSON object. Run as
  lean --run ClaimGraph.lean settings=Name,Name shared=Module [only=Module,Module] Module=Headline,Headline ...
`shared` lists modules that hold several claims. A headline may be a short name if only one theorem ends in it.
`only` lists the modules that changed since the last read. Constants of other modules are then left out, and a
headline of another module is only compared with theorems from the changed ones.
Loads files with `importModules`, which does not run any code from the claims.

For every constant in the listed modules: its dependencies, and a fingerprint of its content that
ignores names, so a proof copied under another namespace has the same fingerprint.
For every headline: its hypotheses, and which theorems from the listed modules would prove them. From the
headline's own module, only complete proofs count.
-/
import Lean
open Lean Meta

structure Ctx where
  env : Environment
  /-- The listed modules by index. Asking the environment for module names is slow. -/
  mods : Std.HashMap Nat Name

def Ctx.modOf (c : Ctx) (n : Name) : Option Name := do
  c.mods[(← c.env.getModuleIdxFor? n).toNat]?

/-! ### Fingerprints -/

structure FpState where
  consts : Std.HashMap Name UInt64 := {}
  busy : NameSet := {}

abbrev FpM := ReaderT Ctx (StateM FpState)

mutual
partial def fpConst (n : Name) : FpM UInt64 := do
  let c ← read
  if (c.modOf n).isNone then return hash n
  if let some h := (← get).consts[n]? then return h
  if (← get).busy.contains n then return 7
  modify fun s => { s with busy := s.busy.insert n }
  let some info := c.env.find? n | return hash n
  let mut h ← fpExpr info.type
  match info with
  | .inductInfo v =>
    h := mixHash 11 h
    for k in v.ctors do
      if let some ki := c.env.find? k then h := mixHash h (← fpExpr ki.type)
  | .ctorInfo v => h := mixHash (mixHash 13 (hash v.cidx)) (mixHash h (← fpConst v.induct))
  | .recInfo v => h := mixHash 17 (mixHash h (← fpConst v.getMajorInduct))
  | .thmInfo v => h := mixHash 19 (mixHash h (← fpExpr v.value))
  | .axiomInfo _ => h := mixHash 23 (mixHash h (hash n))
  | _ => if let some v := info.value? (allowOpaque := true) then h := mixHash 29 (mixHash h (← fpExpr v))
  modify fun s => { consts := s.consts.insert n h, busy := s.busy.erase n }
  return h

partial def fpExpr (e : Expr) : FpM UInt64 := do
  return (← (go e).run {}).1
where
  go (e : Expr) : StateT (Std.HashMap Expr UInt64) FpM UInt64 := do
    match e with
    | .bvar i => return mixHash 31 (hash i)
    | .sort _ => return 37
    | .lit l => return mixHash 41 (hash l)
    | .const n _ => return ← fpConst n
    | .mdata _ b => return ← go b
    | _ => pure ()
    if let some h := (← get)[e]? then return h
    let h ← match e with
      | .app f a => pure (mixHash 43 (mixHash (← go f) (← go a)))
      | .lam _ t b _ => pure (mixHash 47 (mixHash (← go t) (← go b)))
      | .forallE _ t b _ => pure (mixHash 53 (mixHash (← go t) (← go b)))
      | .letE _ t v b _ => pure (mixHash 59 (mixHash (← go t) (mixHash (← go v) (← go b))))
      | .proj s i b => pure (mixHash 61 (mixHash (← fpConst s) (mixHash (hash i) (← go b))))
      | _ => pure 67
    modify (·.insert e h)
    return h
end

/-! ### Hypotheses -/

structure Hyp where
  var : Expr
  name : Name
  type : Expr
  bundled : Bool

/-- Does this type carry proofs: a structure from the claims with a field that is a proposition? -/
partial def carriesProofs (c : Ctx) (t : Expr) : MetaM Bool := do
  let some s := (← whnfR t).getAppFn.constName? | return false
  if (c.modOf s).isNone || !isStructure c.env s then return false
  let some (.inductInfo iv) := c.env.find? s | return false
  let some k := iv.ctors.head? | return false
  let some ki := c.env.find? k | return false
  forallTelescope ki.type fun xs _ => do
    for x in xs.extract iv.numParams xs.size do
      let ty ← inferType x
      if ← isProp ty then return true
      if ← carriesProofs c ty then return true
    return false

def hypsOf (c : Ctx) (xs : Array Expr) : MetaM (Array Hyp) := do
  let mut out := #[]
  for x in xs do
    let d ← x.fvarId!.getDecl
    if ← isProp d.type then out := out.push ⟨x, d.userName, d.type, false⟩
    else if ← carriesProofs c d.type then out := out.push ⟨x, d.userName, d.type, true⟩
  return out

/-- A plain condition such as `n ≤ 9`, as opposed to a statement about all or some objects. -/
def isSimple (c : Ctx) (t : Expr) : MetaM Bool := do
  if t.isForall then return false
  let some k := t.getAppFn.constName? | return true
  if k == ``Exists then return false
  if (c.modOf k).isNone then return true
  let some (.defnInfo d) := c.env.find? k | return false
  lambdaTelescope d.value fun _ b => return !(b.isForall || b.isAppOf ``Exists)

def forallArity : Expr → Nat
  | .forallE _ _ b _ => forallArity b + 1
  | .mdata _ b => forallArity b
  | _ => 0

/-- The constant at the head of a statement's conclusion. -/
partial def conclHead : Expr → Option Name
  | .forallE _ _ b _ => conclHead b
  | .mdata _ b => conclHead b
  | e => e.getAppFn.constName?

def str (e : Expr) : MetaM String := do
  let s := (← ppExpr e).pretty 100
  return " ".intercalate (s.splitOn "\n" |>.map (·.trimAscii.toString))

/-- Would `thm` prove `goal`? Returns what it still needs that the context does not supply. -/
def tryThm (thm : ConstantVal) (goal : Expr) (self : Expr) (ctx : Array Expr) : MetaM (Option (Array String)) := do
  let k := forallArity thm.type
  let g := forallArity goal
  if k < g then return none
  let saved ← saveState
  try
    let us ← mkFreshLevelMVars thm.levelParams.length
    let ty := thm.type.instantiateLevelParams thm.levelParams us
    let (ms, _, concl) ← forallMetaBoundedTelescope ty (k - g)
    unless ← isDefEq concl goal do restoreState saved; return none
    let mut left := #[]
    for m in ms do
      let m ← instantiateMVars m
      unless m.isMVar do continue
      let t ← instantiateMVars (← inferType m)
      let mut ok := false
      for x in ctx do
        if x == self then continue
        if ← isDefEq (← inferType x) t then
          if ← isDefEq m x then ok := true; break
      unless ok do
        if ← isDefEq t goal then restoreState saved; return none
        left := left.push (← str t)
    restoreState saved
    return some left
  catch _ => restoreState saved; return none

def runMeta (env : Environment) (x : MetaM α) (beats : Nat := 0) : IO α := do
  let opts := ({} : Options).setBool `pp.fieldNotation false
  let core : Core.Context :=
    { fileName := "<claims>", fileMap := default, maxHeartbeats := beats, maxRecDepth := 10000, options := opts }
  let (a, _, _) ← x.toIO core { env }
  return a

def parseList (s : String) : List Name :=
  s.splitOn "," |>.filter (· ≠ "") |>.map String.toName

unsafe def main (args : List String) : IO UInt32 := do
  initSearchPath (← Lean.getBuildDir)
  let mut settings : NameSet := {}
  let mut shared : NameSet := {}
  let mut only : Option NameSet := none
  let mut claims : Array (Name × List Name) := #[]
  for a in args do
    match a.splitOn "=" with
    | ["settings", v] => for n in parseList v do settings := settings.insert n
    | ["shared", v] => for n in parseList v do shared := shared.insert n
    | ["only", v] => only := some ((parseList v).foldl (·.insert ·) {})
    | [m, v] => claims := claims.push (m.toName, parseList v)
    | _ => IO.eprintln s!"bad argument: {a}"; return 2
  let env ← importModules (claims.map fun (m, _) => { module := m }) {} (trustLevel := 0)
  let mods := claims.foldl (init := {}) fun s (m, _) =>
    match env.getModuleIdx? m with
    | some i => s.insert i.toNat m
    | none => s
  let c : Ctx := { env, mods }
  let changed (m : Name) := (only.map (·.contains m)).getD true
  -- which of the listed modules each one imports, directly or not
  let mut imports : List (String × Json) := []
  for (m, _) in claims do
    let mut seen : Std.HashSet Nat := {}
    let mut todo : Array Name := #[m]
    while !todo.isEmpty do
      let n := todo.back!
      todo := todo.pop
      let some i := env.getModuleIdx? n | continue
      if seen.contains i.toNat then continue
      seen := seen.insert i.toNat
      todo := todo ++ env.header.moduleData[i.toNat]!.imports.map (·.module)
    imports := (toString m, toJson (claims.filterMap fun (k, _) =>
      if k != m && ((env.getModuleIdx? k).map (seen.contains ·.toNat)).getD false then some (toString k) else none)) :: imports
  -- constants
  let mut mine : Array (Name × Name) := #[]
  for (m, _) in claims do
    let some i := env.getModuleIdx? m | IO.eprintln s!"module not loaded: {m}"; return 2
    for n in env.header.moduleData[i.toNat]!.constNames do mine := mine.push (n, m)
  let mut st : FpState := {}
  let mut decls : Array Json := #[]
  let mut thms : Array (ConstantVal × Name) := #[]
  for (n, m) in mine do
    let some info := env.find? n | continue
    let isThm := info matches .thmInfo _
    let auto := n.isInternalDetail
    if isThm && !auto then thms := thms.push (info.toConstantVal, m)
    unless changed m do continue
    let (fp, st') := (fpConst n |>.run c).run st
    st := st'
    let mut deps : NameSet := info.type.getUsedConstantsAsSet
    if let some v := info.value? (allowOpaque := true) then
      deps := v.getUsedConstantsAsSet.foldl (init := deps) (·.insert ·)
    let used := deps.toList.filter fun d => d != n && (c.modOf d).isSome
    decls := decls.push <| Json.mkObj [("name", toJson (toString n)), ("module", toJson (toString m)),
      ("theorem", toJson isThm), ("auto", toJson auto), ("fp", toJson (toString fp)),
      ("deps", toJson (used.map toString))]
  IO.eprintln s!"read {decls.size} declarations"
  -- headlines
  let mut hyps : Array Json := #[]
  let mut asks : Array Json := #[]
  let isSetting (t : Expr) := (t.getAppFn.constName?.map settings.contains).getD false
  for (m, hs) in claims do
    for asked in hs do
      let full := thms.filterMap fun (t, tm) => if tm == m && asked.isSuffixOf t.name then some t.name else none
      let h? := if full.contains asked then some asked else if full.size == 1 then full[0]? else none
      asks := asks.push <| Json.mkObj [("module", toJson (toString m)), ("asked", toJson (toString asked)),
        ("name", toJson ((h?.map toString).getD ""))]
      let some h := h? | continue
      let some (.thmInfo hi) := env.find? h | continue
      let found ← runMeta env <| forallTelescope hi.type fun xs _ => do
        let mut out := #[]
        let hyps ← hypsOf c xs
        -- What the settings talk about. A hypothesis about anything else describes the theorem's own inputs.
        let known := hyps.foldl (init := ({} : FVarIdSet)) fun s y =>
          if isSetting y.type then (collectFVars {} y.type).fvarIds.foldl (·.insert ·) s else s
        for y in hyps do
          let setting := isSetting y.type
          let input := (collectFVars {} y.type).fvarIds.any (!known.contains ·)
          let simple ← isSimple c y.type
          let mut by_ : Array Json := #[]
          -- Plain conditions are not searched: they limit the scope, and thousands of theorems end in `≤`.
          unless setting || y.bundled || simple || input do
            for (t, tm) in thms do
              unless changed m || changed tm do continue
              if t.name == h || conclHead t.type != conclHead y.type then continue
              let r ← withCurrHeartbeats <| withTheReader Core.Context ({ · with maxHeartbeats := 20000000 }) <|
                tryThm t y.type y.var xs
              if let some left := r then
                if tm == m && !shared.contains m && !left.isEmpty then continue
                if (← collectAxioms t.name).contains ``sorryAx then continue
                by_ := by_.push <| Json.mkObj [("theorem", toJson (toString t.name)),
                  ("module", toJson (toString tm)), ("remaining", toJson left)]
          out := out.push <| Json.mkObj [("headline", toJson (toString h)), ("module", toJson (toString m)),
            ("name", toJson (if y.name.hasMacroScopes then "(unnamed)" else toString y.name)), ("type", toJson (← str y.type)),
            ("simple", toJson simple), ("input", toJson input), ("setting", toJson setting), ("bundled", toJson y.bundled), ("by", Json.arr by_)]
        return out
      hyps := hyps ++ found
      IO.eprintln s!"checked {h}"
  -- theorems with a non-setting named hypothesis defined in the claims, whether or not they are headlines
  let mut cond : Array Json := #[]
  for (t, m) in thms do
    unless changed m do continue
    let names ← runMeta env <| forallTelescope t.type fun xs _ => do
      let mut out := #[]
      for y in ← hypsOf c xs do
        if isSetting y.type || y.bundled then continue
        unless ← isSimple c y.type do
          if let some k := y.type.getAppFn.constName? then
            if (c.modOf k).isSome then out := out.push (toString k)
      return out
    unless names.isEmpty do
      cond := cond.push <| Json.mkObj [("name", toJson (toString t.name)), ("module", toJson (toString m)), ("assumes", toJson names)]
  IO.println (Json.mkObj [("decls", Json.arr decls), ("hypotheses", Json.arr hyps), ("headlines", Json.arr asks), ("conditional_theorems", Json.arr cond),
    ("imports", Json.mkObj imports), ("others", toJson (env.header.moduleNames.filter (fun n => !claims.any (·.1 == n)) |>.map toString))]).compress
  return 0
