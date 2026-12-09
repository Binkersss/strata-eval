(* Far-memory microbenchmarks.

   bench NAME [--far] [--size N] [--iters N] [--rate R] [--ballast MB]
              [--compact] [--direct] [--access N] [--seed S]

   Every benchmark runs the same code with or without [--far]; only the
   placement of its main array changes. Output is one [key=value] per line
   on stdout. [kernel_s] times the measured part only (setup excluded);
   the harness also records whole-process time.

   stream       sequential sum over a float array (bandwidth)
   gather       independent random reads of a float array (random bandwidth)
   chase_int    dependent random reads through an int permutation (latency)
   chase_boxed  pointer chase through boxed nodes stored in the array;
                build_s includes promoting them into far memory
   boxed_store  stores fresh young values into the array with probability
                --rate (promotion into far memory, remembered set)
   old_into_far links old near structures from the array, then allocates
                until major cycles end (marking-triggered migration), or
                calls Gc.compact with --compact. With --direct (the
                no-migration oracle), each cell is stored into the far array
                while still young, so the minor GC promotes it straight into
                far memory: same final placement, no migration. Then
                --access traversals of all the lists time steady-state reads
                (access_s).
   frag         allocates and drops arrays of mixed sizes, then compacts
                (far defragmentation) *)

let name = ref ""
let far = ref false
let size = ref 0
let iters = ref 0
let rate = ref 0.1
let ballast_mb = ref 0
let compact = ref false
let direct = ref false
let access = ref 5
let seed = ref 42

let out k v = Printf.printf "%s=%s\n" k v
let outf k v = out k (Printf.sprintf "%.9g" v)
let outi k v = out k (string_of_int v)

let time f =
  let t0 = Unix.gettimeofday () in
  let r = f () in
  (r, Unix.gettimeofday () -. t0)

(* Defaults per benchmark: (size, iters). *)
let defaults = function
  | "stream" -> (1 lsl 27, 10)       (* 1 GiB of floats *)
  | "gather" -> (1 lsl 27, 1)
  | "chase_int" -> (1 lsl 25, 1)     (* 256 MiB of ints *)
  | "chase_boxed" -> (1 lsl 22, 4)
  | "boxed_store" -> (1 lsl 20, 100)
  | "old_into_far" -> (1 lsl 18, 20)
  | "frag" -> (1 lsl 16, 10)
  | n -> failwith ("unknown benchmark " ^ n)

(* LCG modulo 2^63 (OCaml ints wrap there): multiplier = 5 mod 8 and an odd
   increment give the full period. Its low bits are weak, so only the high
   bits are used (see [hi]). *)
let lcg x = x * 3935559000370003845 + 2691343689449507681
let hi x = (x lsr 32) land ((1 lsl 30) - 1)  (* 30 good bits *)

let floor_pow2 n =
  let rec go p = if 2 * p > n then p else go (2 * p) in
  go 1

(* Sattolo's algorithm: a random permutation that is a single cycle. *)
let sattolo n =
  let p = Array.init n Fun.id in
  let st = Random.State.make [| !seed |] in
  for i = n - 1 downto 1 do
    let j = Random.State.int st i in
    let t = p.(i) in
    p.(i) <- p.(j);
    p.(j) <- t
  done;
  p

let stream ~far ~size ~iters =
  let a = Far_compat.create_float ~far size in
  for i = 0 to size - 1 do a.(i) <- float_of_int i done;
  let s, t =
    time (fun () ->
        let s = ref 0. in
        for _ = 1 to iters do
          for i = 0 to size - 1 do s := !s +. Array.unsafe_get a i done
        done;
        !s)
  in
  outf "checksum" s;
  outf "kernel_s" t;
  outf "gb_per_s" (float_of_int (8 * size * iters) /. t /. 1e9)

let gather ~far ~size ~iters =
  let n = floor_pow2 size in
  let mask = n - 1 in
  let a = Far_compat.create_float ~far n in
  for i = 0 to n - 1 do a.(i) <- float_of_int i done;
  let accesses = n * iters in
  let s, t =
    time (fun () ->
        let s = ref 0. and x = ref !seed in
        for _ = 1 to accesses do
          x := lcg !x;
          s := !s +. Array.unsafe_get a (hi !x land mask)
        done;
        !s)
  in
  outi "pow2_size" n;
  outf "checksum" s;
  outf "kernel_s" t;
  outf "ns_per_access" (t *. 1e9 /. float_of_int accesses)

let chase_int ~far ~size ~iters =
  let p = sattolo size in
  let a = Far_compat.make ~far size 0 in
  Array.blit p 0 a 0 size;
  let steps = size * iters in
  let i, t =
    time (fun () ->
        let i = ref 0 in
        for _ = 1 to steps do i := Array.unsafe_get a !i done;
        !i)
  in
  outi "checksum" i;
  outf "kernel_s" t;
  outf "ns_per_access" (t *. 1e9 /. float_of_int steps)

type node = { mutable next : node; v : int }

let chase_boxed ~far ~size ~iters =
  let p = sattolo size in
  let rec dummy = { next = dummy; v = 0 } in
  let (slots, ()), build_s =
    time (fun () ->
        let slots = Far_compat.make ~far size dummy in
        (* Young nodes stored in a far array move to far memory at the next
           minor collection. *)
        for i = 0 to size - 1 do slots.(i) <- { next = dummy; v = i } done;
        for i = 0 to size - 1 do slots.(i).next <- slots.(p.(i)) done;
        Gc.full_major ();
        (slots, ()))
  in
  if far then out "node_far" (string_of_bool (Far_compat.is_far_value slots.(0)));
  let steps = size * iters in
  let s, t =
    time (fun () ->
        let n = ref slots.(0) and s = ref 0 in
        for _ = 1 to steps do
          n := !n.next;
          s := !s + !n.v
        done;
        !s)
  in
  outi "checksum" s;
  outf "build_s" build_s;
  outf "kernel_s" t;
  outf "ns_per_access" (t *. 1e9 /. float_of_int steps)

type cell = { a : int; b : int }

let boxed_store ~far ~size ~iters ~rate =
  let empty = { a = 0; b = 0 } in
  let slots = Far_compat.make ~far size empty in
  let ops = size * iters in
  (* Store when the LCG's top bits fall below [rate]. *)
  let threshold = int_of_float (rate *. float_of_int (1 lsl 30)) in
  let stored = ref 0 in
  let (), t =
    time (fun () ->
        let x = ref !seed in
        for k = 1 to ops do
          let c = Sys.opaque_identity { a = k; b = k + 1 } in
          x := lcg !x;
          if hi !x < threshold then begin
            x := lcg !x;
            slots.(hi !x mod size) <- c;
            incr stored
          end
        done)
  in
  if far then
    out "cell_far" (string_of_bool (Far_compat.is_far_value slots.(0)));
  outi "ops" ops;
  outi "stored" !stored;
  outf "kernel_s" t;
  outf "mops_per_s" (float_of_int ops /. t /. 1e6)

let ballast () =
  (* Live near data unrelated to far memory: makes the heap (and so the
     compaction's forwarding pass) bigger without changing what migrates. *)
  let words = !ballast_mb * 1024 * 1024 / 8 in
  Sys.opaque_identity (List.init (words / 3) (fun i -> i))

let old_into_far ~far ~size ~iters =
  let keep = ballast () in
  let slots = Far_compat.make ~far iters [] in
  (* Both variants build each list the same way, through an array slot, so
     they pay the same write barrier per cell. The migrating variant builds
     in a near slot and links the (then old, near) list from the far array
     afterwards; the direct variant builds in the far slot itself. *)
  let tmp = Array.make 1 [] in
  let build_s = ref 0. and gc_s = ref 0. in
  let (), t =
    time (fun () ->
        for r = 0 to iters - 1 do
          let (), b =
            time (fun () ->
                if !direct then
                  for i = size - 1 downto 0 do
                    slots.(r) <- ref i :: slots.(r)
                  done
                else begin
                  tmp.(0) <- [];
                  for i = size - 1 downto 0 do
                    tmp.(0) <- ref i :: tmp.(0)
                  done
                end)
          in
          build_s := !build_s +. b;
          let (), g =
            time (fun () ->
                Gc.major ();               (* the list is now old *)
                if not !direct then begin
                  slots.(r) <- tmp.(0);     (* ... and near: link it *)
                  tmp.(0) <- []
                end;
                if !compact then Gc.compact ()
                else begin
                  (* End two major cycles without forcing a compaction: the
                     first that marks [slots] finds the pointer, and its end
                     runs the marking-triggered migration, as a natural
                     cycle end would. (Short-lived churn alone barely drives
                     the major GC.) *)
                  Gc.major ();
                  Gc.major ()
                end)
          in
          gc_s := !gc_s +. g
        done)
  in
  let compactions = (Gc.quick_stat ()).compactions in
  (* Steady state: read every cell of every list, [--access] times. *)
  let s, a =
    time (fun () ->
        let s = ref 0 in
        for _ = 1 to !access do
          Array.iter (List.iter (fun c -> s := !s + !c)) slots
        done;
        !s)
  in
  if far then begin
    let last l = List.nth l (List.length l - 1) in
    out "list_far" (string_of_bool (Far_compat.is_far_value slots.(iters - 1)));
    out "cell_far"
      (string_of_bool (Far_compat.is_far_value (last slots.(iters - 1))));
    out "first_list_far" (string_of_bool (Far_compat.is_far_value slots.(0)))
  end;
  out "direct" (string_of_bool !direct);
  outi "access_traversals" !access;
  (* Words reachable from far: a cons (3 words) and a ref (2) per cell. *)
  outi "far_reachable_words" (size * iters * 5);
  outi "ballast_words" (List.length keep * 3);
  outi "kernel_compactions" compactions;
  outi "checksum" s;
  outf "build_s" !build_s;
  outf "gc_s" !gc_s;
  outf "access_s" a;
  outf "kernel_s" t

let frag ~far ~size ~iters =
  let st = Random.State.make [| !seed |] in
  let live = Array.make size [||] in
  let compact_s = ref 0. in
  let (), t =
    time (fun () ->
        for _ = 1 to iters do
          for i = 0 to size - 1 do
            if Array.length live.(i) = 0 then begin
              (* 70% pool-sized (< 256 words), 30% large *)
              let len =
                if Random.State.float st 1. < 0.7
                then 1 + Random.State.int st 200
                else 300 + Random.State.int st 20000
              in
              live.(i) <- Far_compat.make ~far len i
            end
          done;
          for i = 0 to size - 1 do
            if Random.State.bool st then live.(i) <- [||]
          done;
          Gc.full_major ();
          let (), c = time Gc.compact in
          compact_s := !compact_s +. c
        done)
  in
  outf "compact_s" !compact_s;
  outf "kernel_s" t

let () =
  Arg.parse
    [ "--far", Arg.Set far, " place the main array in far memory";
      "--size", Arg.Set_int size, "N elements (default per benchmark)";
      "--iters", Arg.Set_int iters, "N iterations/rounds";
      "--rate", Arg.Set_float rate, "R store probability (boxed_store)";
      "--ballast", Arg.Set_int ballast_mb, "MB live near data (old_into_far)";
      "--compact", Arg.Set compact, " use Gc.compact (old_into_far)";
      "--direct", Arg.Set direct,
      " build straight into far memory, no migration (old_into_far)";
      "--access", Arg.Set_int access,
      "N steady-state traversals after the build (old_into_far)";
      "--seed", Arg.Set_int seed, "S random seed" ]
    (fun s -> name := s)
    "bench NAME [options]";
  if !far && not Far_compat.supported then
    failwith "--far needs the STRATA compiler";
  let ds, di = defaults !name in
  if !size = 0 then size := ds;
  if !iters = 0 then iters := di;
  let far = !far and size = !size and iters = !iters in
  out "bench" !name;
  out "far" (string_of_bool far);
  outi "size" size;
  outi "iters" iters;
  let (), total =
    time (fun () ->
        match !name with
        | "stream" -> stream ~far ~size ~iters
        | "gather" -> gather ~far ~size ~iters
        | "chase_int" -> chase_int ~far ~size ~iters
        | "chase_boxed" -> chase_boxed ~far ~size ~iters
        | "boxed_store" -> boxed_store ~far ~size ~iters ~rate:!rate
        | "old_into_far" -> old_into_far ~far ~size ~iters
        | "frag" -> frag ~far ~size ~iters
        | _ -> assert false)
  in
  outf "bench_s" total;
  let s = Gc.quick_stat () in
  outi "gc_minor_collections" s.minor_collections;
  outi "gc_major_collections" s.major_collections;
  outi "gc_compactions" s.compactions;
  outf "gc_promoted_words" s.promoted_words;
  outi "gc_top_heap_words" s.top_heap_words
