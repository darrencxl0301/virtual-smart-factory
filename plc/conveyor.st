(* virtual-smart-factory P0 probe: conveyor control with E-stop priority, TON jam detection, latched fault *)
PROGRAM conveyor_ctrl
  VAR
    (* Field inputs, polled from the plant simulator via Modbus master (FC2 -> %IX100.x) *)
    start_pb   AT %IX100.0 : BOOL;
    stop_nc    AT %IX100.1 : BOOL;   (* normally-closed: TRUE = healthy *)
    estop_nc   AT %IX100.2 : BOOL;   (* normally-closed: TRUE = healthy *)
    reset_pb   AT %IX100.3 : BOOL;
    pe_entry   AT %IX100.4 : BOOL;   (* photo-eye at belt entry *)
    (* Field outputs, written to the plant simulator via Modbus master (FC15 <- %QX100.x) *)
    conv_run   AT %QX100.0 : BOOL;
    lamp_run   AT %QX100.1 : BOOL;
    lamp_fault AT %QX100.2 : BOOL;
    lamp_estop AT %QX100.3 : BOOL;
    (* Status words exposed back to the plant/bridge (FC16 <- %QW100) *)
    state_word AT %QW100   : INT;    (* 0=IDLE 1=RUN 2=FAULT 3=ESTOP *)
    scan_count AT %QW101   : INT;
  END_VAR
  VAR
    state       : INT := 0;
    jam_timer   : TON;
    start_edge  : R_TRIG;
    reset_edge  : R_TRIG;
    jam_detect  : BOOL;
  END_VAR

  start_edge(CLK := start_pb);
  reset_edge(CLK := reset_pb);

  (* Jam / stuck-sensor detection: photo-eye blocked continuously while belt is running *)
  jam_timer(IN := conv_run AND pe_entry, PT := T#500ms);
  jam_detect := jam_timer.Q;

  (* E-stop has absolute priority from ANY state and latches until explicit reset+restart *)
  IF NOT estop_nc THEN
    state := 3;
  ELSE
    CASE state OF
      0: (* IDLE *)
        IF start_edge.Q AND stop_nc THEN state := 1; END_IF;
      1: (* RUN *)
        IF NOT stop_nc THEN state := 0;
        ELSIF jam_detect THEN state := 2;
        END_IF;
      2: (* FAULT: latched until reset *)
        IF reset_edge.Q AND NOT jam_detect THEN state := 0; END_IF;
      3: (* ESTOP released: needs explicit reset, never auto-restarts *)
        IF reset_edge.Q THEN state := 0; END_IF;
    END_CASE;
  END_IF;

  conv_run   := (state = 1);
  lamp_run   := (state = 1);
  lamp_fault := (state = 2);
  lamp_estop := (state = 3);
  state_word := state;
  scan_count := scan_count + 1;
END_PROGRAM

CONFIGURATION Config0
  RESOURCE Res0 ON PLC
    TASK task0(INTERVAL := T#20ms, PRIORITY := 0);
    PROGRAM instance0 WITH task0 : conveyor_ctrl;
  END_RESOURCE
END_CONFIGURATION
