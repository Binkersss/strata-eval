(* far_trace [--series FILE] -- PROG ARGS...

   Runs PROG with runtime_events enabled, follows its ring from this process
   while it runs, and prints, as [key=value] lines on stdout:

   - per runtime phase (span): trace.<phase>.{count,total_s,max_s,p50_s,p99_s}
   - per runtime counter: trace.<counter>.{count,sum,max,last,zeros}
     (far_migrated_words is emitted once per compaction, so its [zeros] are
     compactions that moved nothing into far memory)
   - per-NUMA-node resident pages of PROG, at their peak, from
     /proc/PID/numa_maps: numa.N<k>_peak_pages
   - trace.lost_events, if the ring overflowed (then enlarge it with
     OCAMLRUNPARAM=e=..., at most 20), and trace.read_errors

   PROG's own stdout is passed through unchanged, so a benchmark's
   [key=value] lines and these can be collected together.

   With --series, every heap-size and far counter event is also written to
   FILE as CSV (time_s,domain,counter,value), for occupancy-over-time and
   per-cycle migration plots.

   Only the names from Runtime_events are used, so this builds with a stock
   OCaml as well (for the marking-overhead baseline). *)

open Runtime_events

let series_file = ref None
let prog = ref []

(* Spans: per-domain stack of begin timestamps per phase. *)
let open_spans : (int * string, int64 list) Hashtbl.t = Hashtbl.create 64
let durations : (string, float list) Hashtbl.t = Hashtbl.create 64
let counters : (string, int * int * int * int * int) Hashtbl.t = Hashtbl.create 64
let lost = ref 0
(* The runtime creates its ring file with open + ftruncate (zero-filled),
   then mmaps it and writes the metadata header; create_cursor copies that
   header once. Attaching inside that window caches a zero header, and every
   read_poll then fails with "corrupt stream". So [attach] waits for a
   complete header, and a read error before any event was consumed re-attaches
   ([reattaches]; nothing can have been read twice). A read error after
   events were consumed still stops polling: the program runs to the end and
   trace.read_errors=1 flags its trace as incomplete. *)
let read_errors = ref 0
let reattaches = ref 0
let events_read = ref 0
let t_start = ref None
let series = ref None

let ns ts = Timestamp.to_int64 ts

let runtime_begin dom ts phase =
  let k = (dom, runtime_phase_name phase) in
  let st = Option.value ~default:[] (Hashtbl.find_opt open_spans k) in
  Hashtbl.replace open_spans k (ns ts :: st)

let runtime_end dom ts phase =
  let name = runtime_phase_name phase in
  let k = (dom, name) in
  match Hashtbl.find_opt open_spans k with
  | Some (t0 :: rest) ->
      Hashtbl.replace open_spans k rest;
      let d = Int64.to_float (Int64.sub (ns ts) t0) /. 1e9 in
      let l = Option.value ~default:[] (Hashtbl.find_opt durations name) in
      Hashtbl.replace durations name (d :: l)
  | _ -> () (* began before we attached *)

let is_series_counter name =
  let has p = String.length name >= String.length p
              && String.sub name 0 (String.length p) = p in
  has "major_heap" || has "far_"

let runtime_counter dom ts c v =
  let name = runtime_counter_name c in
  let n, s, m, _, z =
    Option.value ~default:(0, 0, 0, 0, 0) (Hashtbl.find_opt counters name) in
  Hashtbl.replace counters name
    (n + 1, s + v, max m v, v, if v = 0 then z + 1 else z);
  match !series with
  | Some oc when is_series_counter name ->
      let t = ns ts in
      let t0 = match !t_start with
        | Some t0 -> t0 | None -> t_start := Some t; t in
      Printf.fprintf oc "%.6f,%d,%s,%d\n"
        (Int64.to_float (Int64.sub t t0) /. 1e9) dom name v
  | _ -> ()

let lost_events _dom n = lost := !lost + n

(* numa_maps lines carry "N<k>=<pages>" per node; sum them per node. *)
let numa_peak : (string, int) Hashtbl.t = Hashtbl.create 4

let sample_numa pid =
  match In_channel.with_open_text
          (Printf.sprintf "/proc/%d/numa_maps" pid) In_channel.input_all with
  | exception Sys_error _ -> ()
  | s ->
      let now = Hashtbl.create 4 in
      String.split_on_char '\n' s |> List.iter (fun line ->
          String.split_on_char ' ' line |> List.iter (fun w ->
              match String.index_opt w '=' with
              | Some i when String.length w > 1 && w.[0] = 'N'
                            && i > 1 ->
                  let node = String.sub w 0 i in
                  (match int_of_string_opt
                           (String.sub w (i + 1) (String.length w - i - 1))
                   with
                   | Some p ->
                       Hashtbl.replace now node
                         (p + Option.value ~default:0
                                (Hashtbl.find_opt now node))
                   | None -> ())
              | _ -> ()));
      Hashtbl.iter (fun node p ->
          let old = Option.value ~default:0 (Hashtbl.find_opt numa_peak node) in
          if p > old then Hashtbl.replace numa_peak node p) now

let percentile sorted q =
  let n = Array.length sorted in
  sorted.(min (n - 1) (int_of_float (q *. float_of_int n)))

let report () =
  let keys h = Hashtbl.fold (fun k _ acc -> k :: acc) h [] |> List.sort compare in
  List.iter (fun name ->
      let ds = Array.of_list (Hashtbl.find durations name) in
      Array.sort compare ds;
      let total = Array.fold_left ( +. ) 0. ds in
      let p k v = Printf.printf "trace.%s.%s=%.9g\n" name k v in
      Printf.printf "trace.%s.count=%d\n" name (Array.length ds);
      p "total_s" total;
      p "max_s" ds.(Array.length ds - 1);
      p "p50_s" (percentile ds 0.5);
      p "p99_s" (percentile ds 0.99))
    (keys durations);
  List.iter (fun name ->
      let n, s, m, l, z = Hashtbl.find counters name in
      Printf.printf "trace.%s.count=%d\ntrace.%s.sum=%d\n\
                     trace.%s.max=%d\ntrace.%s.last=%d\ntrace.%s.zeros=%d\n"
        name n name s name m name l name z)
    (keys counters);
  List.iter (fun node ->
      Printf.printf "numa.%s_peak_pages=%d\n" node (Hashtbl.find numa_peak node))
    (keys numa_peak);
  Printf.printf "trace.lost_events=%d\n" !lost;
  Printf.printf "trace.read_errors=%d\n" !read_errors;
  Printf.printf "trace.reattaches=%d\n" !reattaches

let () =
  let rest = ref false in
  Arg.parse
    [ "--series", Arg.String (fun f -> series_file := Some f),
      "FILE write heap-size counters over time as CSV";
      "--", Arg.Rest (fun a -> rest := true; prog := a :: !prog),
      " PROG ARGS..." ]
    (fun a -> prog := a :: !prog)
    "far_trace [--series FILE] -- PROG ARGS...";
  ignore !rest;
  let argv = Array.of_list (List.rev !prog) in
  if Array.length argv = 0 then (prerr_endline "far_trace: no program"; exit 2);
  let dir = Filename.temp_dir "far_trace" "" in
  let env =
    Array.append
      [| "OCAML_RUNTIME_EVENTS_START=1";
         "OCAML_RUNTIME_EVENTS_DIR=" ^ dir;
         "OCAML_RUNTIME_EVENTS_PRESERVE=1" |]
      (Unix.environment ())
  in
  series := Option.map open_out !series_file;
  Option.iter (fun oc -> output_string oc "time_s,domain,counter,value\n")
    !series;
  flush stdout;
  let pid = Unix.create_process_env argv.(0) argv env
              Unix.stdin Unix.stdout Unix.stderr in
  let callbacks =
    Callbacks.create ~runtime_begin ~runtime_end ~runtime_counter
      ~lost_events () in
  (* [exited] is set once PROG has been reaped; its ring stays on disk
     (PRESERVE), so it can still be attached to and drained afterwards. *)
  let exited = ref None in
  let poll_exit () =
    if !exited = None then
      match Unix.waitpid [ Unix.WNOHANG ] pid with
      | 0, _ -> ()
      | _, st -> exited := Some st
  in
  let ring_file = Filename.concat dir (string_of_int pid ^ ".events") in
  (* The ring's metadata header (struct runtime_events_metadata_header: eight
     uint64s) is complete once version, ring_size_elements and
     custom_events_offset (written last) are all set. *)
  let header_complete () =
    match In_channel.with_open_bin ring_file (fun ic ->
        In_channel.really_input_string ic 64) with
    | Some h ->
        let field i = Bytes.get_int64_le (Bytes.unsafe_of_string h) (8 * i) in
        field 0 <> 0L && field 4 <> 0L && field 7 <> 0L
    | None | exception Sys_error _ -> false
  in
  let rec attach () =
    let try_again () =
      if !exited <> None then None
      else (poll_exit (); Unix.sleepf 0.001; attach ())
    in
    if not (header_complete ()) then try_again ()
    else match create_cursor (Some (dir, pid)) with
      | c -> Some c
      | exception Failure _ -> try_again ()
  in
  (match attach () with
   | None ->
       prerr_endline "far_trace: could not attach to the program's events"
   | Some c ->
       let cursor = ref c in
       let rec poll () =
         if !read_errors = 0 then
           match read_poll !cursor callbacks None with
           | n -> events_read := !events_read + n
           | exception Failure msg when !events_read = 0 && !reattaches < 100 ->
               (* Nothing consumed yet: attach afresh. *)
               ignore msg;
               incr reattaches;
               free_cursor !cursor;
               (match attach () with
                | Some c -> cursor := c; poll ()
                | None -> incr read_errors)
           | exception Failure msg ->
               incr read_errors;
               prerr_endline ("far_trace: " ^ msg ^ "; trace incomplete")
       in
       let last_numa = ref 0. in
       while !exited = None do
         poll ();
         let now = Unix.gettimeofday () in
         if now -. !last_numa > 0.05 then (sample_numa pid; last_numa := now);
         poll_exit ();
         if !exited = None then Unix.sleepf 0.001
       done;
       poll ();
       free_cursor !cursor);
  let status = match !exited with
    | Some st -> st
    | None -> snd (Unix.waitpid [] pid) in
  Array.iter (fun f -> try Sys.remove (Filename.concat dir f) with _ -> ())
    (try Sys.readdir dir with Sys_error _ -> [||]);
  (try Sys.rmdir dir with Sys_error _ -> ());
  Option.iter close_out !series;
  report ();
  match status with
  | Unix.WEXITED c -> exit c
  | _ -> exit 128
