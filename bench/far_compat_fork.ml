(* Far-memory API of the STRATA fork. *)

let supported = true

let make ~far n x = Array.make ~far n x
let create_float ~far n = Array.create_float ~far n

external is_far_value_ : Obj.t -> bool = "caml_is_far_value"
let is_far_value x = is_far_value_ (Obj.repr x)
