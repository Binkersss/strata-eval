(* Stock OCaml: no far memory; [far] is ignored (bench.ml refuses --far). *)

let supported = false

let make ~far:_ n x = Array.make n x
let create_float ~far:_ n = Array.create_float n

let is_far_value _ = false
