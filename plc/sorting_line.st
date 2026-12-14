(* virtual-smart-factory P1: three-way sorting line.

   Product tracking: when the entry photo-eye sees a leading edge, the identification sensor value (type bits)
   and the belt encoder (mm, 16-bit wrapping) are stored in a 16-slot queue. Each scan, the distance travelled
   since detection is computed from the encoder; when an item reaches its diverter, a fixed-width pulse extends
   that diverter's arm. Type A is never touched and runs off the end of the belt.

   Because tracking uses belt travel (not time), stopping the belt, faults and E-stop never desynchronise the
   queue. All located variables must match plc/tags.yaml (checked by tests/test_tags.py).

   Supervision (P3): a heartbeat counter from the plant detects a dead link, a stalled belt is detected from the
   encoder, a blocked photo-eye from a timer. A diverter pulse that is cut off by E-stop before the arm reached its
   limit switch is counted in missed_divert (the item is on the belt, past its diverter, and the operator is told).

   Kind codes: 0 = A, 1 = B, 2 = DEFECT. State codes: 0 IDLE, 1 RUN, 2 FAULT, 3 ESTOP.
   Fault codes: 0 none, 1 photo-eye blocked too long, 2 belt stalled, 3 plant link lost. *)
PROGRAM sorting_line
  VAR
    (* plant -> PLC *)
    start_pb    AT %IX100.0 : BOOL;
    stop_nc     AT %IX100.1 : BOOL;   (* NC contact: TRUE = healthy *)
    estop_nc    AT %IX100.2 : BOOL;   (* NC loop:    TRUE = healthy *)
    reset_pb    AT %IX100.3 : BOOL;
    pe_entry    AT %IX100.4 : BOOL;
    type_b      AT %IX100.5 : BOOL;
    type_defect AT %IX100.6 : BOOL;
    encoder     AT %IW100   : UINT;
    heartbeat   AT %IW101   : UINT;
    arm_b_ext   AT %IW102   : UINT;   (* extended limit switches: 1 = arm fully out *)
    arm_rej_ext AT %IW103   : UINT;
    (* PLC -> plant *)
    conv_run    AT %QX100.0 : BOOL;
    lamp_run    AT %QX100.1 : BOOL;
    lamp_fault  AT %QX100.2 : BOOL;
    lamp_estop  AT %QX100.3 : BOOL;
    divert_b    AT %QX100.4 : BOOL;
    divert_rej  AT %QX100.5 : BOOL;
    state_word  AT %QW100   : UINT;
    scan_count  AT %QW101   : UINT;
    total_in    AT %QW102   : UINT;
    cmd_b       AT %QW103   : UINT;
    cmd_rej     AT %QW104   : UINT;
    missed_divert AT %QW105 : UINT;
    fault_code  AT %QW106   : UINT;
  END_VAR
  VAR CONSTANT
    DIV_B_MM   : DINT := 1150;   (* belt travel from detection to diverter B (item centre) *)
    DIV_REJ_MM : DINT := 1650;   (* ... to the reject diverter *)
    EXIT_MM    : DINT := 2400;   (* item has left the belt: free its queue slot *)
    REACH_MM   : DINT := 40;     (* an arm can still catch an item this far past its diverter (extension takes time) *)
  END_VAR
  VAR
    state      : INT := 0;
    jam_timer  : TON;
    start_edge : R_TRIG;
    reset_edge : R_TRIG;
    pe_edge    : R_TRIG;
    pulse_b    : TP;
    pulse_rej  : TP;
    q_active   : ARRAY[0..15] OF BOOL;
    q_kind     : ARRAY[0..15] OF INT;
    q_start    : ARRAY[0..15] OF DINT;
    q_fired    : ARRAY[0..15] OF BOOL;
    i          : INT;
    slot       : INT;
    dist       : DINT;
    trig_b     : BOOL;
    trig_rej   : BOOL;
    jam_detect : BOOL;
    hb_prev    : UINT;
    hb_stale   : TON;
    comms_fault : BOOL;
    enc_prev   : UINT;
    stall_timer : TON;
    stall_detect : BOOL;
    pb_pend    : BOOL;               (* a B pulse was started and its arm has not reported "extended" yet *)
    pr_pend    : BOOL;
  END_VAR

  start_edge(CLK := start_pb);
  reset_edge(CLK := reset_pb);
  pe_edge(CLK := pe_entry);

  (* ---- state machine: E-stop preempts from any state and latches until an explicit reset ---- *)
  jam_timer(IN := conv_run AND pe_entry, PT := T#800ms);   (* beam blocked far longer than an item takes to pass *)
  jam_detect := jam_timer.Q;

  (* link watchdog: the plant bumps `heartbeat` every tick; if it stops changing the inputs we see are stale *)
  hb_stale(IN := (heartbeat = hb_prev), PT := T#500ms);
  hb_prev := heartbeat;
  comms_fault := hb_stale.Q;

  (* stall: the belt is commanded to run but the encoder does not move *)
  stall_timer(IN := conv_run AND (encoder = enc_prev), PT := T#1500ms);
  enc_prev := encoder;
  stall_detect := stall_timer.Q;

  IF NOT estop_nc THEN
    state := 3;
    fault_code := 0;
  ELSE
    CASE state OF
      0: IF start_edge.Q AND stop_nc AND NOT comms_fault THEN state := 1; END_IF;
      1: IF NOT stop_nc THEN
           state := 0;
         ELSIF comms_fault THEN
           state := 2;  fault_code := 3;
         ELSIF jam_detect THEN
           state := 2;  fault_code := 1;
         ELSIF stall_detect THEN
           state := 2;  fault_code := 2;
         END_IF;
      2: IF reset_edge.Q AND NOT comms_fault THEN state := 0; fault_code := 0; END_IF;
      3: IF reset_edge.Q THEN state := 0; END_IF;
    END_CASE;
  END_IF;

  (* ---- product tracking queue ---- *)
  slot := -1;
  FOR i := 0 TO 15 DO
    IF slot < 0 AND NOT q_active[i] THEN slot := i; END_IF;
  END_FOR;

  IF pe_edge.Q AND slot >= 0 THEN
    q_active[slot] := TRUE;
    q_fired[slot]  := FALSE;
    q_start[slot]  := UINT_TO_DINT(encoder);
    IF type_defect THEN
      q_kind[slot] := 2;
    ELSIF type_b THEN
      q_kind[slot] := 1;
    ELSE
      q_kind[slot] := 0;
    END_IF;
    total_in := total_in + 1;
  END_IF;

  trig_b   := FALSE;
  trig_rej := FALSE;
  FOR i := 0 TO 15 DO
    IF q_active[i] THEN
      dist := UINT_TO_DINT(encoder) - q_start[i];
      IF dist < 0 THEN dist := dist + 65536; END_IF;       (* encoder wrapped *)
      IF NOT q_fired[i] AND estop_nc AND state <> 3 THEN
        IF q_kind[i] = 1 AND dist >= DIV_B_MM THEN
          q_fired[i] := TRUE;
          IF dist > DIV_B_MM + REACH_MM THEN
            missed_divert := missed_divert + 1;            (* too late to push it: tell the operator *)
          ELSE
            trig_b := TRUE;  cmd_b := cmd_b + 1;
          END_IF;
        ELSIF q_kind[i] = 2 AND dist >= DIV_REJ_MM THEN
          q_fired[i] := TRUE;
          IF dist > DIV_REJ_MM + REACH_MM THEN
            missed_divert := missed_divert + 1;
          ELSE
            trig_rej := TRUE; cmd_rej := cmd_rej + 1;
          END_IF;
        END_IF;
      END_IF;
      IF dist > EXIT_MM THEN q_active[i] := FALSE; END_IF;
    END_IF;
  END_FOR;

  pulse_b(IN := trig_b, PT := T#150ms);
  pulse_rej(IN := trig_rej, PT := T#150ms);

  (* ---- did the arm really go out? A pulse cut by E-stop before the limit switch closed pushed nothing ---- *)
  IF trig_b THEN pb_pend := TRUE; END_IF;
  IF trig_rej THEN pr_pend := TRUE; END_IF;
  IF pb_pend AND arm_b_ext > 0 THEN pb_pend := FALSE; END_IF;
  IF pr_pend AND arm_rej_ext > 0 THEN pr_pend := FALSE; END_IF;
  IF pb_pend AND NOT pulse_b.Q THEN pb_pend := FALSE; END_IF;       (* pulse ran its full length: not an E-stop cut *)
  IF pr_pend AND NOT pulse_rej.Q THEN pr_pend := FALSE; END_IF;
  IF pb_pend AND NOT estop_nc THEN missed_divert := missed_divert + 1; pb_pend := FALSE; END_IF;
  IF pr_pend AND NOT estop_nc THEN missed_divert := missed_divert + 1; pr_pend := FALSE; END_IF;

  (* ---- outputs ---- *)
  conv_run   := (state = 1);
  lamp_run   := (state = 1);
  lamp_fault := (state = 2);
  lamp_estop := (state = 3);
  divert_b   := pulse_b.Q   AND estop_nc AND (state <> 3);
  divert_rej := pulse_rej.Q AND estop_nc AND (state <> 3);
  state_word := INT_TO_UINT(state);
  scan_count := scan_count + 1;
END_PROGRAM

CONFIGURATION Config0
  RESOURCE Res0 ON PLC
    TASK task0(INTERVAL := T#20ms, PRIORITY := 0);
    PROGRAM instance0 WITH task0 : sorting_line;
  END_RESOURCE
END_CONFIGURATION
